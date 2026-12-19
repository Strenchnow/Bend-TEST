#!/usr/bin/env python3
"""Render a Bend quadtree island map (stdout dump) into PNG images and stats."""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from PIL import Image

BIOME_NAMES: dict[int, str] = {
    0: "Deep Ocean",
    1: "Shallow Water",
    2: "Beach",
    3: "Plains & Forest",
    4: "Rocks & Mountains",
    5: "Snow",
}

# (base_rgb, low_height, high_height, brightness_span)
BIOME_PALETTE: dict[int, tuple[tuple[int, int, int], int, int, float]] = {
    0: ((18, 52, 102), 0, 279, 0.32),
    1: ((44, 128, 178), 280, 389, 0.25),
    2: ((226, 206, 152), 390, 444, 0.14),
    3: ((72, 146, 74), 445, 679, 0.26),
    4: ((122, 114, 108), 680, 819, 0.24),
    5: ((238, 244, 248), 820, 1023, 0.10),
}

METADATA_LINE_RE = re.compile(
    r"^\s*(?:-\s*)?(?:ITRS|TIME|INTERACTIONS|LEAK|MIPS|SIZE|TOTAL)\s*:",
    re.IGNORECASE,
)

TOKEN_RE = re.compile(
    r"""
    (?P<LAMBDA>[λ@])
    | (?P<IDENT>[A-Za-z_][A-Za-z0-9_/]*)
    | (?P<INT>[0-9]+)
    | (?P<LBRACE>\{)
    | (?P<RBRACE>\})
    | (?P<LPAREN>\()
    | (?P<RPAREN>\))
    | (?P<COLON>:)
    | (?P<COMMA>,)
    | (?P<WS>\s+)
    | (?P<UNKNOWN>.)
    """,
    re.VERBOSE,
)


def strip_bend_cli_noise(raw_text: str) -> str:
    """Remove Bend CLI headers/metrics lines (Result:, ITRS:, TIME:, etc.)."""
    cleaned_lines: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if METADATA_LINE_RE.match(stripped):
            continue
        if stripped.startswith("Result:"):
            rest = stripped[len("Result:") :].strip()
            if rest:
                cleaned_lines.append(rest)
            continue
        cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines)


def tokenize(text: str) -> Iterator[tuple[str, str]]:
    """Yield (kind, value) tokens from cleaned Bend output."""
    for match in TOKEN_RE.finditer(text):
        kind = match.lastgroup
        assert kind is not None
        if kind == "WS":
            continue
        val = match.group()
        if kind == "UNKNOWN":
            raise ValueError(f"Unexpected character {val!r} at offset {match.start()}")
        yield (kind, val)
    yield ("EOF", "")


class TokenStream:
    """Single-token lookahead stream."""

    def __init__(self, text: str) -> None:
        self._iter = tokenize(text)
        self._peeked: tuple[str, str] = next(self._iter)

    def peek(self) -> tuple[str, str]:
        return self._peeked

    def next(self) -> tuple[str, str]:
        tok = self._peeked
        if tok[0] != "EOF":
            self._peeked = next(self._iter)
        return tok

    def expect(self, kind: str, value: str | None = None) -> str:
        tok_kind, tok_val = self.next()
        if tok_kind != kind or (value is not None and tok_val != value):
            expected = f"{kind}({value})" if value is not None else kind
            raise ValueError(
                f"Expected {expected}, got {tok_kind}({tok_val!r})"
            )
        return tok_val


def _parse_field_dict(stream: TokenStream) -> dict[str, int]:
    """Parse `{ key: int, ... }` for leaf constructors (Pixel / Solid)."""
    stream.expect("LBRACE")
    fields: dict[str, int] = {}
    while stream.peek()[0] != "RBRACE":
        key = stream.expect("IDENT")
        stream.expect("COLON")
        val_str = stream.expect("INT")
        fields[key] = int(val_str)
        if stream.peek()[0] == "COMMA":
            stream.next()
    stream.expect("RBRACE")
    return fields


def _decode_leaf_fields(fields: dict[str, int]) -> tuple[int, int]:
    """Extract (height, biome) from Pixel/Solid fields."""
    if "height" in fields and "biome" in fields:
        h = fields["height"]
        b = fields["biome"]
    elif "val" in fields:
        packed = fields["val"]
        h = packed >> 3
        b = packed & 7
    else:
        raise ValueError(
            f"Leaf constructor must contain (height, biome) or val, got {fields}"
        )
    if not (0 <= h <= 1023):
        raise ValueError(f"Height out of range 0..1023: {h}")
    if b not in BIOME_NAMES:
        raise ValueError(f"Unknown biome ID: {b}")
    return (h, b)


def parse_quad_iterative(stream: TokenStream) -> Any:
    """
    Iteratively parse a Quad expression without deep Python recursion.

    Supports both:
      1. Named constructors:
         Quad/Split { nw: ..., ne: ..., sw: ..., se: ... }
         Quad/Pixel { height: H, biome: B }
         Quad/Solid { height: H, biome: B }
      2. Bend 1 num-Scott lambda readback:
         λa (a Quad/Split/tag <nw> <ne> <sw> <se>)
         λa (a Quad/Pixel/tag <height> <biome>)
         λa (a Quad/Solid/tag <height> <biome>)

    Internal representation:
      - Split node: ("S", nw, ne, sw, se)
      - Pixel node: ("P", height, biome)
      - Solid node: ("F", height, biome)
    """
    # Stack frames for pending Split nodes:
    #   ("brace", fields_dict, current_field_name)
    #   ("scott", children_list)
    stack: list[list[Any]] = []

    def consume_value(node: Any) -> Any:
        while True:
            if not stack:
                return node
            frame = stack[-1]
            kind = frame[0]
            if kind == "scott":
                children: list[Any] = frame[1]
                children.append(node)
                if len(children) < 4:
                    return None
                stream.expect("RPAREN")
                stack.pop()
                node = ("S", children[0], children[1], children[2], children[3])
                continue

            # Named brace Split frame
            fields_dict: dict[str, Any] = frame[1]
            key: str = frame[2]
            fields_dict[key] = node

            if stream.peek()[0] == "COMMA":
                stream.next()
            if stream.peek()[0] == "RBRACE":
                stream.next()
                stack.pop()
                for req in ("nw", "ne", "sw", "se"):
                    if req not in fields_dict:
                        raise ValueError(
                            f"Quad/Split missing required quadrant '{req}'"
                        )
                node = (
                    "S",
                    fields_dict["nw"],
                    fields_dict["ne"],
                    fields_dict["sw"],
                    fields_dict["se"],
                )
                continue
            next_key = stream.expect("IDENT")
            if next_key not in ("nw", "ne", "sw", "se"):
                raise ValueError(f"Unexpected Quad/Split field {next_key!r}")
            stream.expect("COLON")
            frame[2] = next_key
            return None

    while True:
        tok_kind, tok_val = stream.peek()
        if tok_kind == "LAMBDA":
            # Num-Scott lambda readback: λv (v Quad/<Ctor>/tag ...)
            stream.next()
            binder = stream.expect("IDENT")
            stream.expect("LPAREN")
            applied = stream.expect("IDENT")
            if applied != binder:
                raise ValueError(
                    f"Expected lambda binder {binder!r} in application, got {applied!r}"
                )
            tag = stream.expect("IDENT")
            if tag in ("Quad/Split/tag", "Split/tag"):
                stack.append(["scott", []])
                continue
            if tag in ("Quad/Pixel/tag", "Pixel/tag"):
                h = int(stream.expect("INT"))
                b = int(stream.expect("INT"))
                stream.expect("RPAREN")
                h, b = _decode_leaf_fields({"height": h, "biome": b})
                finished = consume_value(("P", h, b))
                if finished is not None:
                    return finished
                continue
            if tag in ("Quad/Solid/tag", "Solid/tag"):
                h = int(stream.expect("INT"))
                b = int(stream.expect("INT"))
                stream.expect("RPAREN")
                h, b = _decode_leaf_fields({"height": h, "biome": b})
                finished = consume_value(("F", h, b))
                if finished is not None:
                    return finished
                continue
            raise ValueError(f"Unknown num-Scott Quad tag {tag!r}")

        if tok_kind == "INT":
            # Support packed u24 leaf (height * 8 + biome) as fallback
            packed = int(stream.next()[1])
            h, b = _decode_leaf_fields({"val": packed})
            finished = consume_value(("P", h, b))
            if finished is not None:
                return finished
            continue

        if tok_kind != "IDENT":
            raise ValueError(
                f"Expected Quad constructor, got {tok_kind}({tok_val!r})"
            )

        ctor = stream.next()[1]
        if ctor in ("Quad/Split", "Split"):
            stream.expect("LBRACE")
            if stream.peek()[0] == "RBRACE":
                raise ValueError("Empty Quad/Split node")
            first_key = stream.expect("IDENT")
            if first_key not in ("nw", "ne", "sw", "se"):
                raise ValueError(f"Unexpected Quad/Split field {first_key!r}")
            stream.expect("COLON")
            stack.append(["brace", {}, first_key])
            continue

        if ctor in ("Quad/Pixel", "Pixel"):
            fields = _parse_field_dict(stream)
            h, b = _decode_leaf_fields(fields)
            finished = consume_value(("P", h, b))
            if finished is not None:
                return finished
            continue

        if ctor in ("Quad/Solid", "Solid"):
            fields = _parse_field_dict(stream)
            h, b = _decode_leaf_fields(fields)
            finished = consume_value(("F", h, b))
            if finished is not None:
                return finished
            continue

        raise ValueError(f"Unknown constructor {ctor!r}")


def parse_bend_output(raw_text: str) -> tuple[int | None, int | None, Any]:
    """
    Parse Bend output into (depth_or_None, land_count_or_None, quad_tree).

    Supports:
      - (depth, (land_count, Quad/...))  [Bend 1 right-nested tuple]
      - (depth, land_count, Quad/...)    [flat 3-tuple]
      - (depth, Quad/...)
      - Quad/...
    """
    cleaned = strip_bend_cli_noise(raw_text)
    if not cleaned:
        raise ValueError("Input is empty after stripping Bend CLI metadata lines.")

    stream = TokenStream(cleaned)
    depth: int | None = None
    land_count: int | None = None
    nested_pair = False

    if stream.peek()[0] == "LPAREN":
        stream.next()
        first = int(stream.expect("INT"))
        stream.expect("COMMA")
        if stream.peek()[0] == "LPAREN":
            # Right-nested Bend 1 tuple: (depth, (land_count, tree))
            stream.next()
            depth = first
            land_count = int(stream.expect("INT"))
            stream.expect("COMMA")
            nested_pair = True
        elif stream.peek()[0] == "INT":
            second = int(stream.next()[1])
            stream.expect("COMMA")
            depth = first
            land_count = second
        else:
            depth = first
        tree = parse_quad_iterative(stream)
        if nested_pair:
            stream.expect("RPAREN")
        stream.expect("RPAREN")
    else:
        tree = parse_quad_iterative(stream)

    if stream.peek()[0] != "EOF":
        tok = stream.peek()
        raise ValueError(f"Trailing unexpected token after Quad tree: {tok}")

    return depth, land_count, tree


def infer_tree_depth(tree: Any) -> int:
    """Iteratively compute maximum depth of a parsed Quad tree."""
    max_d = 0
    stack: list[tuple[Any, int]] = [(tree, 0)]
    while stack:
        node, d = stack.pop()
        if node[0] == "S":
            nd = d + 1
            if nd > max_d:
                max_d = nd
            stack.append((node[1], nd))
            stack.append((node[2], nd))
            stack.append((node[3], nd))
            stack.append((node[4], nd))
    return max_d


def reconstruct_grids(
    tree: Any, depth: int
) -> tuple[list[int], list[int], int]:
    """
    Iteratively expand Quad tree into flat row-major height and biome grids.
    Strict quadrant order: nw, ne, sw, se.
    Supports both Quad/Pixel (1x1) and Quad/Solid (filled s x s region).
    """
    size = 1 << depth
    total = size * size
    heights = [-1] * total
    biomes = [-1] * total

    stack: list[tuple[Any, int, int, int]] = [(tree, 0, 0, size)]
    filled = 0

    while stack:
        node, x, y, s = stack.pop()
        tag = node[0]
        if tag == "S":
            if s < 2:
                raise ValueError(
                    f"Quad/Split encountered at leaf resolution (x={x}, y={y}); "
                    f"tree depth exceeds declared depth {depth}."
                )
            half = s >> 1
            # Push in reverse so pop order is nw, ne, sw, se
            stack.append((node[4], x + half, y + half, half))  # se
            stack.append((node[3], x, y + half, half))         # sw
            stack.append((node[2], x + half, y, half))         # ne
            stack.append((node[1], x, y, half))                # nw
        elif tag == "P":
            if s != 1:
                raise ValueError(
                    f"Quad/Pixel encountered at block size {s}x{s} (expected 1x1). "
                    f"Check --depth (currently {depth}) or use Quad/Solid for compressed blocks."
                )
            idx = y * size + x
            heights[idx] = node[1]
            biomes[idx] = node[2]
            filled += 1
        elif tag == "F":
            h, b = node[1], node[2]
            for row in range(y, y + s):
                base = row * size + x
                for col in range(s):
                    heights[base + col] = h
                    biomes[base + col] = b
            filled += s * s
        else:
            raise ValueError(f"Internal error: unknown node tag {tag!r}")

    if filled != total:
        raise ValueError(
            f"Incomplete quadtree: filled {filled} pixels, expected {total} ({size}x{size})."
        )

    return heights, biomes, size


def clamp_byte(v: float) -> int:
    if v < 0.0:
        return 0
    if v > 255.0:
        return 255
    return int(round(v))


def render_images(
    heights: list[int],
    biomes: list[int],
    size: int,
    use_shade: bool = True,
    scale: int = 1,
) -> tuple[Image.Image, Image.Image]:
    """Render colored biome map (with optional NW hillshading) and grayscale heightmap."""
    color_img = Image.new("RGB", (size, size))
    height_img = Image.new("L", (size, size))
    color_pixels = color_img.load()
    height_pixels = height_img.load()
    assert color_pixels is not None and height_pixels is not None

    for y in range(size):
        row_off = y * size
        y_up = y - 1 if y > 0 else 0
        y_dn = y + 1 if y + 1 < size else size - 1
        up_off = y_up * size
        dn_off = y_dn * size

        for x in range(size):
            idx = row_off + x
            h = heights[idx]
            b = biomes[idx]

            # Heightmap pixel (0..1023 -> 0..255)
            height_pixels[x, y] = (h * 255) // 1023

            base_rgb, h_lo, h_hi, span = BIOME_PALETTE[b]
            denom = max(1, h_hi - h_lo)
            t = max(0.0, min(1.0, (h - h_lo) / denom))
            # Mild brightness modulation within biome
            height_mod = 1.0 + (t - 0.5) * span

            shade_mod = 1.0
            if use_shade:
                x_lt = x - 1 if x > 0 else 0
                x_rt = x + 1 if x + 1 < size else size - 1
                dz_dx = (heights[row_off + x_rt] - heights[row_off + x_lt]) * 0.5
                dz_dy = (heights[dn_off + x] - heights[up_off + x]) * 0.5
                # Light from NW (-x, -y): slope facing NW gets brighter
                slope = (-dz_dx - dz_dy) / 140.0
                slope = max(-0.28, min(0.28, slope))
                if b in (0, 1):
                    # Strongly attenuate shading on water
                    slope *= 0.12
                shade_mod = 1.0 + slope

            factor = height_mod * shade_mod
            color_pixels[x, y] = (
                clamp_byte(base_rgb[0] * factor),
                clamp_byte(base_rgb[1] * factor),
                clamp_byte(base_rgb[2] * factor),
            )

    if scale > 1:
        new_size = (size * scale, size * scale)
        color_img = color_img.resize(new_size, resample=Image.Resampling.NEAREST)
        height_img = height_img.resize(new_size, resample=Image.Resampling.NEAREST)

    return color_img, height_img


def generate_demo_dump(depth: int = 6, seed: int = 42) -> str:
    """
    Generate an in-memory Bend-format stdout dump using the exact same u24
    algorithm as island.bend, for testing without Bend installed.
    """
    mask24 = 0xFFFFFF

    def u24(v: int) -> int:
        return v & mask24

    def hash2d(x: int, y: int, s: int) -> int:
        h = u24(
            u24(x * 3747613)
            + u24(y * 6682653)
            + u24(s * 1442695)
            + 1013904
        )
        h = u24(h ^ (h >> 11))
        h = u24(h * 2246823)
        h = u24(h ^ (h >> 13))
        return h & 1023

    def lerp(a: int, b: int, t: int, sc: int) -> int:
        if b >= a:
            return a + (((b - a) * t) // sc)
        return a - (((a - b) * t) // sc)

    def smooth(t: int, sc: int) -> int:
        return ((t * t) * ((3 * sc) - (2 * t))) // (sc * sc)

    def noise_layer(x: int, y: int, sc: int, s: int) -> int:
        gx, gy = x // sc, y // sc
        fx = smooth(x % sc, sc)
        fy = smooth(y % sc, sc)
        v00 = hash2d(gx, gy, s)
        v10 = hash2d(gx + 1, gy, s)
        v01 = hash2d(gx, gy + 1, s)
        v11 = hash2d(gx + 1, gy + 1, s)
        top = lerp(v00, v10, fx, sc)
        bot = lerp(v01, v11, fx, sc)
        return lerp(top, bot, fy, sc)

    def terrain_height(x: int, y: int, s: int) -> int:
        o1 = noise_layer(x, y, 64, s)
        o2 = noise_layer(x, y, 32, s + 17)
        o3 = noise_layer(x, y, 16, s + 37)
        o4 = noise_layer(x, y, 8, s + 73)
        return ((o1 * 8) + (o2 * 4) + (o3 * 2) + o4) // 15

    size = 1 << depth
    half = size >> 1

    def island_height(x: int, y: int) -> int:
        raw = terrain_height(x, y, seed)
        dx = x - half if x >= half else half - x
        dy = y - half if y >= half else half - y
        nx = (dx * 128) // half
        ny = (dy * 128) // half
        d2 = nx * nx + ny * ny
        falloff = (d2 * 5) >> 7
        boosted = raw + 220
        if boosted > falloff:
            h = boosted - falloff
            return 1023 if h > 1023 else h
        return 0

    def classify_biome(h: int) -> int:
        if h < 280:
            return 0
        if h < 390:
            return 1
        if h < 445:
            return 2
        if h < 680:
            return 3
        if h < 820:
            return 4
        return 5

    land_total = 0

    def build_str(d: int, x: int, y: int, s: int) -> str:
        nonlocal land_total
        if d < depth:
            h = s >> 1
            nw = build_str(d + 1, x, y, h)
            ne = build_str(d + 1, x + h, y, h)
            sw = build_str(d + 1, x, y + h, h)
            se = build_str(d + 1, x + h, y + h, h)
            return f"Quad/Split {{ nw: {nw}, ne: {ne}, sw: {sw}, se: {se} }}"
        ht = island_height(x, y)
        bm = classify_biome(ht)
        if bm >= 2:
            land_total += 1
        return f"Quad/Pixel {{ height: {ht}, biome: {bm} }}"

    quad_str = build_str(0, 0, 0, size)
    return f"Result: ({depth}, {land_total}, {quad_str})\n- ITRS: 0\n- TIME: 0.00s\n"


def print_statistics(
    biomes: list[int],
    size: int,
    bend_land_count: int | None,
    source_label: str,
) -> None:
    """Print biome breakdown and land count verification to stdout."""
    total = size * size
    counts = Counter(biomes)
    py_land_count = sum(counts[b] for b in (2, 3, 4, 5))

    print(f"Source: {source_label}")
    print(f"Map size: {size}x{size} ({total:,} pixels)")
    print("-" * 52)
    print(f"{'ID':<3} {'Biome':<20} {'Pixels':>10} {'Share':>10}")
    print("-" * 52)
    for b_id in range(6):
        c = counts.get(b_id, 0)
        pct = (c / total) * 100.0
        print(f"{b_id:<3} {BIOME_NAMES[b_id]:<20} {c:>10,} {pct:>9.2f}%")
    print("-" * 52)
    land_pct = (py_land_count / total) * 100.0
    print(f"Land pixels (biomes 2..5): {py_land_count:,} ({land_pct:.2f}%)")
    if bend_land_count is not None:
        status = "MATCH" if bend_land_count == py_land_count else "MISMATCH"
        print(f"Bend count_land(map):      {bend_land_count:,} [{status}]")
        if bend_land_count != py_land_count:
            raise ValueError(
                f"Land count mismatch: Bend reported {bend_land_count}, "
                f"but render_map.py counted {py_land_count}."
            )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render a Bend quadtree island map dump to PNG."
    )
    parser.add_argument(
        "input",
        nargs="?",
        help="Path to Bend stdout dump file, or '-' to read from stdin.",
    )
    parser.add_argument(
        "--out",
        default="map.png",
        help="Output path for the colored biome PNG (default: map.png).",
    )
    parser.add_argument(
        "--heightmap",
        default=None,
        help="Optional output path for the grayscale heightmap PNG.",
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=None,
        help="Override quadtree depth if omitted from Bend output.",
    )
    parser.add_argument(
        "--scale",
        type=int,
        default=1,
        help="Integer nearest-neighbor upscaling factor (default: 1).",
    )
    parser.add_argument(
        "--no-shade",
        action="store_true",
        help="Disable NW hillshading.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Generate a small in-memory dump and render without Bend installed.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.scale < 1:
        parser.error("--scale must be an integer >= 1")

    if args.demo:
        demo_depth = args.depth if args.depth is not None else 6
        raw_text = generate_demo_dump(depth=demo_depth, seed=42)
        source_label = f"in-memory demo (depth={demo_depth})"
    else:
        if not args.input:
            parser.error("Provide an input file path (or '-'), or pass --demo.")
        if args.input == "-":
            raw_text = sys.stdin.read()
            source_label = "stdin"
        else:
            in_path = Path(args.input)
            if not in_path.is_file():
                print(f"Error: input file not found: {in_path}", file=sys.stderr)
                return 2
            raw_text = in_path.read_text(encoding="utf-8")
            source_label = str(in_path)

    try:
        parsed_depth, bend_land_count, tree = parse_bend_output(raw_text)
        depth = args.depth if args.depth is not None else parsed_depth
        if depth is None:
            depth = infer_tree_depth(tree)
        heights, biomes, size = reconstruct_grids(tree, depth)
        color_img, height_img = render_images(
            heights=heights,
            biomes=biomes,
            size=size,
            use_shade=not args.no_shade,
            scale=args.scale,
        )

        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        color_img.save(out_path)

        if args.heightmap:
            hm_path = Path(args.heightmap)
            hm_path.parent.mkdir(parents=True, exist_ok=True)
            height_img.save(hm_path)

        print_statistics(
            biomes=biomes,
            size=size,
            bend_land_count=bend_land_count,
            source_label=source_label,
        )
        print(f"Saved map:       {out_path}")
        if args.heightmap:
            print(f"Saved heightmap: {args.heightmap}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
