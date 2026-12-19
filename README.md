# Параллельный генератор карты острова на Bend (HVM2) + Python (Pillow)

Мини-проект демонстрирует параллельную генерацию процедурного рельефа и биомов острова на языке **Bend** (Python-подобный синтаксис, среда выполнения HVM2) с помощью алгебраического квадродерева `Quad`, конструкций `bend`/`fork` и параллельной свёртки `fold`, а также визуализацию результата в PNG на **Python (Pillow)**.

## Структура проекта

- `island.bend` — генератор карты острова:
  - алгебраический тип `Quad` (`Split { ~nw, ~ne, ~sw, ~se }`, `Pixel { height, biome }`);
  - 4-октавный сглаженный value noise (`hash2d`, `lerp`, `smooth`, `noise_layer`, `terrain_height`) строго в рамках беззнакового `u24` (`0..16 777 215`);
  - радиальная маска острова (`island_height`) без ухода `u24` в минус;
  - классификатор 6 биомов (`classify_biome`): глубокий океан (`0`), мелководье (`1`), пляж (`2`), равнина и лес (`3`), скалы и горы (`4`), снег (`5`);
  - параллельная сборка квадродерева (`build_map`) через `bend`/`fork` в порядке `nw`, `ne`, `sw`, `se`;
  - линейное клонирование дерева (`clone_quad`) и подсчёт пикселей суши (`count_land`) через `fold`.
- `render_map.py` — итеративный парсер вывода Bend и рендерер PNG (цветная карта с мягким NW hillshading + опциональная ч/б карта высот + сверка `count_land`).
- `requirements.txt` — Python-зависимость (`Pillow`).
- `.github/workflows/build-and-render.yml` — CI-пайплайн GitHub Actions: установка `hvm` и `bend-lang`, проверка `bend check`, компиляция/запуск Bend, рендер PNG и публикация артефактов.

> **Примечание о сжатии квадродерева (`Quad/Solid`):** в текущей версии `island.bend` используются узлы `Quad/Split` и `Quad/Pixel` ради простоты и линейности. При желании можно добавить конструктор `Quad/Solid { height, biome }` и `fold`-проход для сжатия 4 одинаковых дочерних узлов — парсер в `render_map.py` уже поддерживает `Quad/Solid`.

## Формат вывода `island.bend`

Функция `main()` возвращает кортеж:

```text
(depth, land_count, Quad/Split { nw: ..., ne: ..., sw: ..., se: ... })
```

Рекомендуемые значения `depth` в `island.bend`:
- `6` — `64×64` (быстрый тест);
- `8` — `256×256` (значение по умолчанию);
- `9` — `512×512` (крупная карта);
- `10` — `1024×1024` (очень крупная карта, требует заметно больше памяти и времени).

## Локальный запуск на macOS

### 1. Виртуальное окружение Python и тест без Bend (`--demo`)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Проверка синтаксиса и демо-рендер в памяти
python3 -m py_compile render_map.py
python3 render_map.py --demo --out demo.png --heightmap demo_height.png --scale 4
```

### 2. Установка и запуск Bend (если установлен Rust/Cargo)

На macOS обычно отсутствует CUDA, поэтому используется многопоточный C-бэкенд (`run-c`) или интерпретатор Rust (`run-rs` / `run`):

```bash
cargo install hvm bend-lang
bend --help
bend check island.bend

# Запуск на CPU и сохранение результата в map.txt
bend run-c island.bend > map.txt

# Рендер карты и карты высот
python3 render_map.py map.txt --out map.png --heightmap heightmap.png --scale 2

# Либо напрямую через stdin:
bend run-c island.bend | python3 render_map.py - --out map.png --scale 2
```

Дополнительные флаги `render_map.py`:
- `--out <path>` — путь к цветной карте (по умолчанию `map.png`);
- `--heightmap <path>` — сохранить ч/б карту высот;
- `--depth <N>` — переопределить глубину квадродерева;
- `--scale <K>` — целочисленное масштабирование (`NEAREST`);
- `--no-shade` — отключить NW hillshading;
- `--demo` — сгенерировать дамп в памяти и отрендерить без установленного Bend.

## Запуск и артефакты в GitHub Actions

Workflow `.github/workflows/build-and-render.yml` запускается автоматически при `push` в `main`, при `pull_request`, а также вручную через **Actions → Build and Render Bend Island → Run workflow** (с выбором бэкенда `run-c` / `run-rs` / `run` и глубины карты `6..9`).

По завершении прогона в разделе **Artifacts** доступны:
- `map.png` — цветная карта острова с биомами и hillshading;
- `heightmap.png` — ч/б карта высот;
- `stats.txt` — статистика биомов и сверка `count_land`;
- `island.c` и `island_bin` (если компиляция через `bend gen-c` и `gcc` прошла успешно).

Текстовая статистика также автоматически выводится в **Summary** прогона.
