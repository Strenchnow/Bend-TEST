# Parallel Island Map Generator with Biomes and Statistics (Bend 1 / HVM2)
#
# Output format returned by main():
#   (depth, land_count, map)
# where:
#   - depth      : u24 quadtree depth (map size is 2^depth x 2^depth)
#   - land_count : u24 count of land pixels (biome >= 2), computed via `fold`
#   - map        : Quad tree in strict nw, ne, sw, se order

type Quad:
  Split { ~nw, ~ne, ~sw, ~se }
  Pixel { height, biome }

# Deterministic 2D integer hash returning a value in 0..1023.
# Intentional u24 modular wraparound (mod 2^24) is confined to this hash.
def hash2d(x, y, seed):
  h = (x * 3747613) + (y * 6682653) + (seed * 1442695) + 1013904
  h = h ^ (h >> 11)
  h = h * 2246823
  h = h ^ (h >> 13)
  return h & 1023

# Safe unsigned linear interpolation in u24 without underflow or overflow.
# Inputs: a, b in 0..1023; t in 0..scale; scale in 1..128.
# Max intermediate product: 1023 * 128 = 130,944 << 16,777,215.
def lerp(a, b, t, scale):
  if b >= a:
    return a + (((b - a) * t) / scale)
  else:
    return a - (((a - b) * t) / scale)

# Integer smoothstep in 0..scale for scale in 1..128.
# Max intermediate product: 128 * 128 * 384 = 6,291,456 << 16,777,215.
def smooth(t, scale):
  return ((t * t) * ((3 * scale) - (2 * t))) / (scale * scale)

# Smooth 2D value noise layer returning 0..1023.
def noise_layer(x, y, scale, seed):
  gx = x / scale
  gy = y / scale
  fx = smooth(x % scale, scale)
  fy = smooth(y % scale, scale)
  v00 = hash2d(gx,     gy,     seed)
  v10 = hash2d(gx + 1, gy,     seed)
  v01 = hash2d(gx,     gy + 1, seed)
  v11 = hash2d(gx + 1, gy + 1, seed)
  top = lerp(v00, v10, fx, scale)
  bot = lerp(v01, v11, fx, scale)
  return lerp(top, bot, fy, scale)

# 4-octave fractal value noise normalized to 0..1023.
# Max numerator: 1023 * (8 + 4 + 2 + 1) = 15,345 << 16,777,215.
def terrain_height(x, y, seed):
  o1 = noise_layer(x, y, 64, seed)
  o2 = noise_layer(x, y, 32, seed + 17)
  o3 = noise_layer(x, y, 16, seed + 37)
  o4 = noise_layer(x, y, 8,  seed + 73)
  return ((o1 * 8) + (o2 * 4) + (o3 * 2) + o4) / 15

# Safe absolute difference for u24 (avoids negative values).
def abs_diff(a, b):
  if a >= b:
    return a - b
  else:
    return b - a

# Radial island mask applied to 4-octave terrain height, returning 0..1023.
# Coordinates are normalized to 0..128 relative to half-size so intermediate
# values stay well within u24 even at depth 10 (1024x1024).
def island_height(x, y, size, seed):
  raw = terrain_height(x, y, seed)
  half = size >> 1
  dx = abs_diff(x, half)
  dy = abs_diff(y, half)
  nx = (dx * 128) / half
  ny = (dy * 128) / half
  d2 = (nx * nx) + (ny * ny)
  falloff = (d2 * 5) >> 7
  boosted = raw + 220
  if boosted > falloff:
    h = boosted - falloff
    if h > 1023:
      return 1023
    else:
      return h
  else:
    return 0

# Classify height (0..1023) into 6 biomes:
#   0 - deep ocean
#   1 - shallow water
#   2 - beach
#   3 - plains and forest
#   4 - rocks and mountains
#   5 - snow
def classify_biome(h):
  if h < 280:
    return 0
  else:
    if h < 390:
      return 1
    else:
      if h < 445:
        return 2
      else:
        if h < 680:
          return 3
        else:
          if h < 820:
            return 4
          else:
            return 5

# Parallel quadtree construction via `bend` and 4 independent `fork` calls
# in strict order: nw, ne, sw, se.
def build_map(depth, seed):
  size = 1 << depth
  bend d = 0, x = 0, y = 0, s = size:
    when d < depth:
      half = s >> 1
      nd = d + 1
      node = Quad/Split {
        nw: fork(nd, x,        y,        half),
        ne: fork(nd, x + half, y,        half),
        sw: fork(nd, x,        y + half, half),
        se: fork(nd, x + half, y + half, half)
      }
    else:
      h = island_height(x, y, size, seed)
      b = classify_biome(h)
      node = Quad/Pixel { height: h, biome: b }
  return node

# Linearly clone a Quad tree via `fold` so the tree can be both folded for
# statistics and returned in main() without implicit duplication of ADT nodes.
def clone_quad(q):
  fold q:
    case Quad/Split:
      (nw1, nw2) = q.nw
      (ne1, ne2) = q.ne
      (sw1, sw2) = q.sw
      (se1, se2) = q.se
      return (
        Quad/Split { nw: nw1, ne: ne1, sw: sw1, se: se1 },
        Quad/Split { nw: nw2, ne: ne2, sw: sw2, se: se2 }
      )
    case Quad/Pixel:
      h = q.height
      b = q.biome
      return (
        Quad/Pixel { height: h, biome: b },
        Quad/Pixel { height: h, biome: b }
      )

# Count land pixels (biomes >= 2: beach, plains/forest, rocks/mountains, snow)
# in parallel using `fold`.
def count_land(q):
  fold q:
    case Quad/Split:
      return q.nw + q.ne + q.sw + q.se
    case Quad/Pixel:
      if q.biome >= 2:
        return 1
      else:
        return 0

def main():
  # Recommended depths:
  #   6  -> 64x64   (quick test)
  #   8  -> 256x256 (default)
  #   9  -> 512x512 (large map)
  #   10 -> 1024x1024 (very large map)
  depth = 8
  seed = 42
  raw_map = build_map(depth, seed)
  (map_for_stats, map_for_export) = clone_quad(raw_map)
  land_count = count_land(map_for_stats)
  return (depth, land_count, map_for_export)
