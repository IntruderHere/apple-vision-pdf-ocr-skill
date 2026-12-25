# AV OCR — a skill for agents (macOS only)

A skill that teaches an AI agent to extract text from scanned PDFs, images and video frames with Apple Vision,
plus a standalone script (`vision_ocr.py`) you can call directly. Current version: **v1.10.1** (see `CHANGELOG.md`).
It works with any agent that can read `SKILL.md`
and run shell commands; the only hard requirement is macOS.

🇬🇧 [English](#english) · 🇷🇺 [Русский](#русский)

---

## English

### What it does

`vision_ocr.py` reads a PDF's own text layer only when that layer is genuinely readable — visible text that
covers a real part of the page. A scan carrying an invisible EDMS stamp ("generated in system X", white on
white, `opacity 0`, render mode 3) is OCR'd instead of being skipped, so the content is never silently lost.
Scanned pages are rendered to a CGImage (250 dpi by default) and read with Apple Vision (`ru-RU` + `en-US`);
raster images go straight to Vision. Output is in reading order: one visual line per row, cells of a table row
joined by a tab.

### Features

- **Page detection** — a page is OCR'd when its *visible* text layer has fewer than 40 characters, or covers
  under 1 % of a page that carries images. `--force-ocr` overrides the check.
- **Accuracy first** — default render is 250 dpi. `eval_accuracy.py` builds each synthetic scan at the
  same dpi it is read, compares CER without page markers and matches amounts as token multisets; on the
  clean 8–9 pt fixture 150 and 250 dpi both read 100 % of amounts (on real pale scans low dpi can lose
  characters — inspect `--manifest` results for your own documents). text output already converts decimal dots to commas (`746 703.08` → `746 703,08`, including table cells `0.00`/`7.50`);
  `--normalize` additionally cleans `№`/`Nº` and ООО-prefix, and `--raw` disables both; `check_inn` / `check_ogrn` / `check_snils` /
  `repair_requisites()` validate requisites by checksum — a failure signal that needs no ground truth,
  because Vision confidence stays at 1.0 even on wrong digits.
- **Vocabulary and language** — `--custom-words` passes a vocabulary (КС-2, СМР, names) to Vision;
  `--auto-lang` lets it detect the page language.
- **Page `/Rotate` without resampling** — Quartz ignores `/Rotate`, and rotating the bitmap before OCR
  blurs thin zeros into `00°0` on real scans (20-30 % of cells). `page_blocks()` gives Vision the image
  with an orientation hint instead (`vision_blocks(..., orientation=1|3|6|8)`), tries both ±180° hints
  and keeps the cleaner read (box coords mapped back). On 13 real cofinancing scans: visually verified
  amounts 31/36 → 35/36, garbage tokens across the corpus 30 → 8.
- **Orientation rescue on upright scans** — when the default read of an unrotated page contains
  `00°0`-style garbage tokens (dense `0,00` table cells), the page is re-read once with a 180°
  orientation hint and the cleaner result wins (boxes mapped back). On 72 real reports (24.12.2026):
  garbage tokens 76 → 0 after the company-prefix fix (`0O0`/`0О0`/`0ОO` → `ООО`, built into reading
  order), one amount lost at 250 dpi restored.
- **Deskew for wide tables** — `_estimate_row_slope()` measures scan skew from block centres and
  `reading_order()` aligns rows before grouping; a 1–2° skew on a 13-column form otherwise mixes
  adjacent rows. Verified on scanned КС-2 acts: «Итого прямые затраты» now pairs with 408,47 instead
  of numbers from the next row.
- **Split amounts glued by geometry** — amounts torn apart by narrow table cells or PDF text
  spans («6 931» / «148,97», «228» / «1797» / «,32») are reassembled from block bboxes only:
  same-line spans with a tiny x-gap (a fragment must already carry a space grouping or 4+ digits)
  or one column with a line gap; the result must be a valid money amount. Separate cells stay
  separate (`12 / 34 / ,00` are not glued). On the 24.12.2026 corpus this found the last two
  missing reference amounts (ЮУрГУ, СПбГУ).
- **Images** — any raster format ImageIO decodes by content: PNG, JPEG, TIFF (multi-page),
  HEIC/HEIF, GIF, BMP, ICO/ICNS (largest frame is used), WebP, JP2, PSD, TGA, with Pillow as a
  fallback for formats ImageIO refuses. EXIF orientation (phone photos) is passed to Vision as an
  orientation hint without resampling; multi-page TIFF/GIF frames are selectable with `--pages`.
- **Reading order** — blocks are grouped into visual lines by bbox overlap, sorted top→bottom, cells joined
  with a tab; text-layer pages go through the same path. `--raw` keeps Vision's own order for debugging.
- **Sideways pages** — a photo rotated by 90° is detected from block geometry and turned upright before OCR.
- **High-res re-OCR** — `crop_ocr()` finds a line at 300 dpi (auto-retry at 450 when the needle is missed),
  then re-reads only that strip from an 800-dpi region render; `row=True` takes the whole visual line.
  Matching ignores case, ё/е and lost spaces inside numbers.
- **Table rows** — `scripts/vision_table_row.py` prints the cells of one table row left to right; `--json`
  for machine use. `--page` is 1-based across all CLIs.
- **Matrix tables** — `scripts/table_columns.py` assigns numbers to columns by x-coordinate (not by reading
  order), binds column headers from the header band and finds the ИТОГО/Всего row by sum convergence;
  `--try-all` tries 0/90/180/270°, a 180° flip is detected from block geometry. Scan skew is measured from
  the image projection profile (`estimate_skew`) and the page is rotated before OCR.
- **Structured tables** — `scripts/vision_tables.py` calls the Swift-only `RecognizeDocumentsRequest`
  (macOS 26+) and returns the real grid: rows, columns, merged cells with `rowRange`/`columnRange`;
  falls back to `table_columns.py` when Swift or the API is unavailable (`--engine swift|columns`).
- **Structured output** — `--searchable-pdf OUT.pdf` overlays invisible Vision text
  (Arial/Helvetica, render mode 3) on scanned pages, leaving existing text layers untouched;
  `--hocr OUT.hocr` also writes word-level hOCR. `vision_tables.py --csv/--xlsx` exports tables
  (one sheet per page/table, merged cells honored); `schemas/ocr-output.schema.json` fixes the
  `--json` contract (`schema_version: "1.0"`).
- **Table arithmetic** — `scripts/check_arithmetic.py` (also `vision_tables.py --check-arithmetic`)
  validates row sums against Итого/Всего rows and VAT/base/total lines, returning JSON mismatches;
  `scripts/eval_tables.py` computes row/cell precision/recall/F1 against ground truth.
- **Encrypted PDFs & per-page watchdog** — `--password` / `VISION_OCR_PASSWORD` decrypts protected
  PDFs to a temp file; `--page-timeout SEC` runs each PDF page in its own child so a hung page is
  isolated as an error page while the rest of the document finishes.
- **Accuracy eval** — `scripts/eval_accuracy.py` measures CER and number exact-match across dpi on generated
  fixtures; `--manifest real.json` runs your own scanned PDFs against reference text.
- **CLI** — `--pages 1-5,9` (PDF pages and image frames), `--force-ocr`, `--json` (per-page text, or blocks with bboxes and confidence),
  `--raw`, `--workers`, `--dpi`, `--timeout SEC` (per-file watchdog: a hung Vision worker is killed and
  retried once; default 180 s, `0` disables), `--version`. One bad file no longer aborts a batch, and
  files are dispatched by content, not by extension.
- **Video (frame-by-frame)** — Apple Vision has no video API, so `scripts/video_ocr.py` extracts frames every
  N seconds (ffmpeg, or the bundled Swift `AVAssetImageGenerator` helper when ffmpeg is absent), OCRs each
  frame and prints timestamped text: consecutive duplicate frames collapse, `--unique-lines` keeps only new
  lines, `--start/--end/--every/--json` control the range and output.
- **Self-test** — `scripts/selftest.py` generates its own fixtures (text PDF, scan, invisible-stamp scan,
  dense 9 pt table, sideways page, matrix table and its 180° flip, 12-page scan) and runs the full check
  suite; no real documents needed.

### Requirements

- macOS (Apple Vision is a system framework; nothing else can run it)
- Python 3.9+ with the pyobjc frameworks `Vision` and `Quartz`
- PyMuPDF; Pillow only as a fallback for unusual image formats
- Optional: numpy + Pillow for scan-skew measurement in `table_columns.py`; openpyxl for XLSX export
- Optional: Swift toolchain (Xcode Command Line Tools) for structured tables (`vision_tables.py`)

```bash
python3 -m pip install -r requirements.txt
# or: pip3 install pyobjc-framework-Vision pyobjc-framework-Quartz PyMuPDF Pillow numpy
```

> In a sandboxed Python (for example an agent's in-process sandbox) pyobjc is usually unavailable — run the
> scripts through a real shell with the system `python3`.

### Installation

The skill is a folder containing `SKILL.md`; the folder name is the skill name.

```bash
git clone https://github.com/IntruderHere/av-ocr-skill.git av-ocr
```

Then put that folder where your agent looks for skills — the layout is the same everywhere, only the parent
directory differs (user-level or project-level, per agent):

```bash
~/.hermes/skills/media/av-ocr        # Hermes Agent, user-level
<project>/.agents/skills/av-ocr      # project-level convention
```

An agent that has no skill folders at all can simply be pointed at `SKILL.md` and `vision_ocr.py`: the
knowledge lives in the markdown, the work is done by the script.

### Usage

```bash
python3 vision_ocr.py scan.pdf photo.jpg > text.txt
python3 vision_ocr.py big.pdf --pages 1-5,9 --json > blocks.json
python3 vision_ocr.py scan.pdf --force-ocr --workers 6
```

Or import the functions:

```python
import vision_ocr
text = vision_ocr.ocr_pdf("scan.pdf")                 # whole document
pages = vision_ocr.ocr_pdf_pages("scan.pdf")          # (page_no, kind, payload) per page
blocks = vision_ocr.vision_blocks(cgimage)            # text, confidence, x, y, w, h (0..1, bottom-left)
lines = vision_ocr.reading_order(blocks)              # tab-joined visual lines
hits = vision_ocr.crop_ocr("scan.pdf", 0, "Итого", row=True)   # re-read one line at high resolution
```

Output: text to stdout in reading order — tab-separated cells, `--- page N ---` markers, and
`[OCR ERROR ...]` for pages Vision could not read. `--json` returns either `{"page": N, "text": ...}` or
`{"page": N, "blocks": [...]}`, and `{"page": N, "error": ...}` when a page failed.

Read one table row left to right (`--page` is 1-based, as in every CLI of this skill):

```bash
python3 scripts/vision_table_row.py invoice.pdf --page 1 --label "Всего к оплате"
# → Всего к оплате | 6 200,00 | 1 033,33 | 7 233,33
python3 scripts/vision_table_row.py invoice.pdf --page 1 --label "Всего к оплате" --json
```

Parse a matrix table (rows × counterparty columns) on a scanned page:

```bash
python3 scripts/table_columns.py report.pdf --page 3          # auto orientation
python3 scripts/table_columns.py report.pdf --page 3 --try-all
python3 scripts/table_columns.py report.pdf --page 3 --json
```

Searchable PDF, hOCR, table export and arithmetic checks:

```bash
python3 vision_ocr.py scan.pdf --searchable-pdf scan_searchable.pdf --hocr scan.hocr
python3 vision_ocr.py secret.pdf --password "..."                # or VISION_OCR_PASSWORD=...
python3 vision_ocr.py big.pdf --page-timeout 60                 # isolate a hung page
python3 scripts/vision_tables.py report.pdf --pages 1-3 --xlsx tables.xlsx --csv tables.csv --check-arithmetic
python3 scripts/check_arithmetic.py --text ocr.txt --json
python3 scripts/eval_tables.py --extracted-json tables.json --truth expected.json
```

Re-read a garbled line at high resolution:

```python
import vision_ocr
for matched, lines in vision_ocr.crop_ocr("act.pdf", 0, "Итого", row=True, dpi=800):
    print(matched, "→", lines)
```

### Self-test

```bash
python3 scripts/selftest.py         # full suite, ~10–15 s (parent timeout 180 s kills a Vision deadlock)
python3 scripts/eval_accuracy.py    # CER and number accuracy by dpi
python3 scripts/selftest.py --keep  # keep the generated fixtures and print their path
```

### Files

| File | Description |
|---|---|
| `SKILL.md` | The skill itself: strategy, pyobjc pitfalls, reading order, form-header playbook, verification |
| `vision_ocr.py` | CLI + library (`ocr_pdf`, `ocr_pdf_pages`, `vision_blocks`, `page_blocks`, `region_blocks`, `crop_ocr`, `pdf_page_cgimage`, `pdf_region_cgimage`); re-exports the layout/text API |
| `vision_layout.py` | Reading order, geometry-aware split-amount gluing, row-skew deskew |
| `vision_text.py` | Normalization (`fix_decimal_commas`, `fix_company_prefixes`, `normalize_ocr_text`) and INN/OGRN/SNILS checksum validators |
| `scripts/vision_table_row.py` | One table row by label: `render_page`, `ocr_bboxes`, `--json` |
| `scripts/table_columns.py` | Matrix table: columns by x-coordinate, skew measurement and rotation, header binding, ИТОГО row by sums |
| `scripts/vision_tables.py` | Structured tables via Swift Vision `RecognizeDocumentsRequest`; falls back to `table_columns.py` |
| `scripts/video_ocr.py` | Frame-by-frame video OCR: ffmpeg or AVFoundation frames, dedupe, timestamps, JSON |
| `scripts/video_frames.swift` | Swift AVAssetImageGenerator helper (compiled to cache on first use) |
| `scripts/vision_tables.swift` | The Swift helper (compiled to `~/.cache/av-ocr/vision_tables_bin` on first use) |
| `scripts/eval_accuracy.py` | Accuracy harness: CER and number exact-match by dpi on fixtures or real scans (`--manifest`) |
| `scripts/check_arithmetic.py` | Row-sum and VAT/base/total arithmetic checks; JSON mismatches |
| `scripts/eval_tables.py` | Row/cell precision/recall/F1 for extracted tables vs ground truth |
| `schemas/ocr-output.schema.json` | JSON Schema for `vision_ocr.py --json` (`schema_version: "1.0"`); docs in `references/json-schema.md` |
| `scripts/make_test_scan.py` | Writes the three base fixtures (text PDF, PNG, scan PDF) |
| `scripts/selftest.py` | Full self-test on generated fixtures (101 checks, watchdog-wrapped) |
| `requirements.txt`, `pyproject.toml` | Pinned runtime dependencies and ruff/mypy config |
| `CHANGELOG.md`, `.github/workflows/ci.yml` | Version history and CI (py_compile + ruff + mypy + selftest) |
| `references/upd.md` | Universal transfer document (УПД): key fields, totals line, how to verify sums |
| `references/scan-table-columns.md` | Scanned matrix tables: rotations, skew, header binding, multi-page continuations |
| `references/large-diagram-ocr.md` | Huge raster diagrams (family trees, org charts): per-shape OCR at 3×, links from 1 px lines |

### Known limits

- Handwritten dates and names may be misread (use `crop_ocr()` around the label at high dpi); on dense
  tables Vision occasionally drops a single small cell or swaps a row — verify totals arithmetically.
- `vision_tables.py --engine swift` (macOS 26+) may return 0 tables on rotated/dense scans; `--engine auto`
  falls back to `table_columns.py`, and explicit `swift` now prints a warning.
- A dense A4 page costs ~0.5 s (Vision dominates, the render is ~0.15 s), so four threads buy only a few
  percent; ~2.5 pages/s is a realistic figure.
- `crop_ocr` holds ~25–30 MB RSS per call (Vision keeps the image of each request): for hundreds of crops run
  per document or per page range (`--pages`) instead of one giant batch.

---

## Русский

Текущая версия: **v1.10.1** (см. `CHANGELOG.md`).

### Что делает

`vision_ocr.py` читает собственный текстовый слой PDF только если тот действительно читаем — это видимый
текст, занимающий реальную часть страницы. Скан с невидимой печатью ЭДО («сформировано в системе …», белым
по белому, `opacity 0`, render mode 3) уходит в OCR, а не пропускается, поэтому содержимое не теряется
молча. Страницы-сканы рендерятся в CGImage (250 dpi по умолчанию) и распознаются Apple Vision (`ru-RU` +
`en-US`); растровые картинки отправляются в Vision напрямую. Вывод — в порядке чтения: одна визуальная
строка на строку, клетки строки таблицы склеены табом.

### Возможности

- **Детект страницы** — страница уходит в OCR, если её *видимый* текстовый слой короче 40 символов или
  занимает меньше 1 % площади страницы с картинками. `--force-ocr` отключает проверку.
- **Точность прежде всего** — рендер по умолчанию 250 dpi. `eval_accuracy.py` строит синтетический скан
  на том же dpi, на котором читает, считает CER без маркеров страниц и сверяет суммы как токены; на
  чистом образце 8–9 pt 150 и 250 dpi одинаково читают 100 % сумм (на реальных бледных сканах низкое
  dpi может терять символы — смотрите `--manifest` на своих документах). текстовый вывод уже меняет десятичные точки на запятые (`746 703.08` → `746 703,08`, включая табличные `0.00`/`7.50`);
  `--normalize` дополнительно чистит `№`/`Nº` и префикс ООО, `--raw` отключает оба; `check_inn` / `check_ogrn` / `check_snils` /
  `repair_requisites()` проверяют реквизиты по контрольной сумме — сигнал ошибки без эталона, поскольку
  confidence у Vision остаётся 1.0 даже при неверных цифрах.
- **Словарь и язык** — `--custom-words` передаёт Vision словарь (КС-2, СМР, названия контрагентов);
  `--auto-lang` включает автоопределение языка страницы.
- **/Rotate страниц без ресемплинга** — Quartz игнорирует `/Rotate`, а поворот битмапа перед OCR
  размывает тонкие нули в `00°0` на реальных сканах (20–30 % ячеек). `page_blocks()` передаёт Vision
  подсказку ориентации (`vision_blocks(..., orientation=1|3|6|8)`), пробует обе ±180° и берёт вариант
  чище (координаты переворачиваются обратно). На 13 реальных сканах софинансирования: визуально
  подтверждённые суммы 31/36 → 35/36, мусорные токены по корпусу 30 → 8.
- **Спасание неповёрнутых сканов с нулями** — если базовое чтение страницы без `/Rotate` даёт
  мусорные токены `00°0` (плотные таблицы из `0,00`), страница перечитывается один раз с подсказкой
  ориентации 180°, побеждает вариант чище (координаты переворачиваются обратно). Замер на 72
  реальных отчётах (24.12.2026): мусорных токенов 76 → 0 после нормализации префикса ООО
  (`0O0`/`0О0`/`0ОO` → `ООО`, встроена в reading order), возвращена сумма, потерянная на 250 dpi.
- **Автокоррекция наклона строк (deskew)** — `_estimate_row_slope()` оценивает наклон по центрам
  блоков, `reading_order()` выравнивает строки до группировки; при наклоне 1–2° на форме из 13 колонок
  иначе смешиваются соседние строки. Проверено на сканах КС-2: «Итого прямые затраты» получает 408,47,
  а не числа из следующей строки.
- **Склейка разорванных сумм по геометрии** — суммы, разорванные узкими ячейками или спанами
  текстового слоя («6 931» / «148,97», «228» / «1797» / «,32»), склеиваются только по bbox:
  соседние спаны строки с минимальным x-зазором (фрагмент уже должен иметь разрядный пробел
  или 4+ цифры) либо один столбец с межстрочным зазором; результат обязан быть денежной записью.
  Разные ячейки не склеиваются (`12 / 34 / ,00` остаются раздельными). На корпусе 24.12.2026
  это нашло две последние эталонные суммы (ЮУрГУ, СПбГУ).
- **Префикс ООО (нормализация OCR)**: смешанные токены `0O0`/`0О0`/`0ОO` → `ООО`
  автоматически (и в `--normalize`); чисто цифровые `000` в суммах (`8 000 000,00`) не трогаются.
- **Картинки** — любой растровый формат, который декодирует ImageIO по содержимому: PNG, JPEG, TIFF
  (многостраничный), HEIC/HEIF, GIF, BMP, ICO/ICNS (берётся крупнейший кадр), WebP, JP2, PSD, TGA;
  Pillow — fallback для форматов, которые ImageIO не открыл. EXIF-ориентация фото передаётся Vision
  подсказкой ориентации без ресемплинга; кадры многостраничного TIFF/GIF выбираются через `--pages`.
- **Порядок чтения** — блоки собираются в визуальные строки по перекрытию bbox, сортируются сверху вниз,
  клетки склеиваются табом; страницы с текстовым слоем идут тем же путём. `--raw` оставляет порядок Vision
  для отладки.
- **Страница «на боку»** — фото, повёрнутое на 90°, определяется по геометрии блоков и разворачивается
  перед OCR.
- **Высоко-резкое повторное OCR** — `crop_ocr()` находит строку на 300 dpi (авторетрай 450, если метка не
  нашлась), затем перечитывает только её полосу из региона-рендера 800 dpi; `row=True` берёт всю визуальную
  строку. Сравнение нечувствительно к регистру, ё/е и потерянным пробелам внутри чисел.
- **Строки таблиц** — `scripts/vision_table_row.py` печатает клетки одной строки слева→направо; `--json`
  для машинной обработки. `--page` во всех CLI — с 1.
- **Матричные таблицы** — `scripts/table_columns.py` назначает числа столбцам по x-координате (а не по
  порядку чтения), привязывает названия колонок из шапки и находит строку ИТОГО/Всего по сходимости сумм;
  `--try-all` перебирает 0/90/180/270°, переворот на 180° определяется по геометрии блоков. Наклон скана
  измеряется по проекционному профилю изображения (`estimate_skew`), страница разворачивается перед OCR.
- **Структурные таблицы** — `scripts/vision_tables.py` вызывает Swift-API `RecognizeDocumentsRequest`
  (macOS 26+) и возвращает настоящую сетку: строки, столбцы, объединённые ячейки (`rowRange`/`columnRange`);
  без Swift или пустом результате автоматически откатывается на `table_columns.py` (`--engine swift|columns`).
- **Структурированный вывод** — `--searchable-pdf OUT.pdf` накладывает невидимый текст Vision
  (Arial/Helvetica, render mode 3) на сканы, не трогая страницы с текстовым слоем; `--hocr OUT.hocr`
  пишет hOCR. `vision_tables.py --csv/--xlsx` экспортирует таблицы (лист на таблицу, объединённые
  ячейки учитываются), `schemas/ocr-output.schema.json` фиксирует контракт `--json`
  (`schema_version: "1.0"`).
- **Арифметика таблиц** — `scripts/check_arithmetic.py` (и `vision_tables.py --check-arithmetic`)
  сверяет суммы строк с Итого/Всего и связку база/НДС/итог, отдаёт JSON расхождений;
  `scripts/eval_tables.py` считает precision/recall/F1 по строкам и ячейкам.
- **Зашифрованные PDF и страничный watchdog** — `--password` / `VISION_OCR_PASSWORD` расшифровывает
  защищённый PDF во временный файл; `--page-timeout SEC` запускает каждую страницу в отдельном
  процессе, зависшая страница помечается ошибкой, остальные продолжают обрабатываться.
- **Метрика точности** — `scripts/eval_accuracy.py` считает CER и точность чисел по dpi на синтетических
  образцах; `--manifest real.json` прогоняет ваши сканы против эталонного текста.
- **CLI** — `--pages 1-5,9` (страницы PDF и кадры изображений), `--force-ocr`, `--json` (текст по страницам либо блоки с bbox и confidence),
  `--raw`, `--workers`, `--dpi`. Битый файл больше не обрывает пакет, а тип файла определяется по
  содержимому, а не по расширению.
- **Видео (покадрово)** — у Apple Vision нет API для видео, поэтому `scripts/video_ocr.py` извлекает кадры с
  шагом N секунд (ffmpeg, а без него — встроенная Swift-обёртка на `AVAssetImageGenerator`), распознаёт
  каждый кадр и печатает текст с таймкодами: подряд идущие повторы склеиваются, `--unique-lines` оставляет
  только новые строки, `--start/--end/--every/--json` управляют диапазоном и выводом.
- **Самопроверка** — `scripts/selftest.py` сам строит образцы (текстовый PDF, скан, скан с невидимой
  печатью, плотная таблица 9 pt, «боковая» страница, матричная таблица и она же перевёрнутая на 180°,
  12-страничный скан) и прогоняет весь набор проверок; реальные документы не нужны.

### Требования

- macOS (Apple Vision — системный фреймворк, вне macOS работать не будет)
- Python 3.9+ с pyobjc-фреймворками `Vision` и `Quartz`
- PyMuPDF; Pillow — только как fallback для редких форматов картинок
- Опционально: numpy + Pillow для измерения наклона в `table_columns.py`; openpyxl для экспорта XLSX
- Опционально: Swift (Xcode Command Line Tools) для структурных таблиц (`vision_tables.py`)

```bash
python3 -m pip install -r requirements.txt
# or: pip3 install pyobjc-framework-Vision pyobjc-framework-Quartz PyMuPDF Pillow numpy
```

> В песочнице Python (например, внутрипроцессный sandbox агента) pyobjc обычно нет — запускайте скрипты
> через настоящий shell с системным `python3`.

### Установка

Скилл — это папка с `SKILL.md`; имя папки = имя скилла.

```bash
git clone https://github.com/IntruderHere/av-ocr-skill.git av-ocr
```

Дальше папку кладут туда, где ваш агент ищет скиллы — раскладка везде одна, различается только родительский
каталог (пользовательский или проектный, по правилам конкретного агента):

```bash
~/.hermes/skills/media/av-ocr        # Hermes Agent, пользовательский уровень
<project>/.agents/skills/av-ocr      # проектная конвенция
```

Агенту, который вообще не умеет папки скиллов, достаточно указать на `SKILL.md` и `vision_ocr.py`:
знание живёт в markdown, работу делает скрипт.

### Использование

```bash
python3 vision_ocr.py scan.pdf photo.jpg > text.txt
python3 vision_ocr.py big.pdf --pages 1-5,9 --json > blocks.json
python3 vision_ocr.py scan.pdf --force-ocr --workers 6
```

Или импортировать функции:

```python
import vision_ocr
text = vision_ocr.ocr_pdf("scan.pdf")                 # весь документ
pages = vision_ocr.ocr_pdf_pages("scan.pdf")          # (page_no, kind, payload) по страницам
blocks = vision_ocr.vision_blocks(cgimage)            # text, confidence, x, y, w, h (0..1, от низа)
lines = vision_ocr.reading_order(blocks)              # визуальные строки, склеенные табом
hits = vision_ocr.crop_ocr("scan.pdf", 0, "Итого", row=True)   # перечитать строку в высоком разрешении
```

Вывод: текст в stdout в порядке чтения — клетки через таб, маркеры `--- page N ---`, `[OCR ERROR ...]` для
страниц, которые Vision не прочитал. `--json` отдаёт либо `{"page": N, "text": ...}`, либо
`{"page": N, "blocks": [...]}`, а при сбое страницы — `{"page": N, "error": ...}`.

Чтение одной строки таблицы слева→направо (`--page` 1-based, как во всех CLI скилла):

```bash
python3 scripts/vision_table_row.py счёт.pdf --page 1 --label "Всего к оплате"
# → Всего к оплате | 6 200,00 | 1 033,33 | 7 233,33
python3 scripts/vision_table_row.py счёт.pdf --page 1 --label "Всего к оплате" --json
```

Разбор матричной таблицы (строки × столбцы контрагентов) на странице-скане:

```bash
python3 scripts/table_columns.py report.pdf --page 3          # авто-ориентация
python3 scripts/table_columns.py report.pdf --page 3 --try-all
python3 scripts/table_columns.py report.pdf --page 3 --json
```

Searchable PDF, hOCR, экспорт таблиц и арифметика:

```bash
python3 vision_ocr.py scan.pdf --searchable-pdf scan_searchable.pdf --hocr scan.hocr
python3 vision_ocr.py secret.pdf --password "..."                # или VISION_OCR_PASSWORD=...
python3 vision_ocr.py big.pdf --page-timeout 60                 # изолировать зависшую страницу
python3 scripts/vision_tables.py report.pdf --pages 1-3 --xlsx tables.xlsx --csv tables.csv --check-arithmetic
python3 scripts/check_arithmetic.py --text ocr.txt --json
python3 scripts/eval_tables.py --extracted-json tables.json --truth expected.json
```

Перечитать неразборчивую строку в высоком разрешении:

```python
import vision_ocr
for matched, lines in vision_ocr.crop_ocr("акт.pdf", 0, "Итого", row=True, dpi=800):
    print(matched, "→", lines)
```

### Самопроверка

```bash
python3 scripts/selftest.py         # весь набор проверок, ~10–15 с (родительский таймаут 180 с убьёт дедлок Vision)
python3 scripts/eval_accuracy.py    # CER и точность чисел по dpi
python3 scripts/selftest.py --keep  # оставить сгенерированные образцы и напечатать путь
```

### Файлы

| Файл | Описание |
|---|---|
| `SKILL.md` | Сам скилл: стратегия, подводные камни pyobjc, порядок чтения, шапка бланков, верификация |
| `vision_ocr.py` | CLI + библиотека (`ocr_pdf`, `ocr_pdf_pages`, `vision_blocks`, `page_blocks`, `region_blocks`, `crop_ocr`, `pdf_page_cgimage`, `pdf_region_cgimage`); реэкспортирует layout/text API |
| `vision_layout.py` | Порядок чтения, склейка разорванных сумм по геометрии, deskew наклона строк |
| `vision_text.py` | Нормализация (`fix_decimal_commas`, `fix_company_prefixes`, `normalize_ocr_text`) и проверки ИНН/ОГРН/СНИЛС по контрольным суммам |
| `scripts/vision_table_row.py` | Одна строка таблицы по метке: `render_page`, `ocr_bboxes`, `--json` |
| `scripts/table_columns.py` | Матричная таблица: столбцы по x-координате, измерение и разворот наклона, привязка шапки, строка ИТОГО по суммам |
| `scripts/vision_tables.py` | Структурные таблицы через Swift Vision `RecognizeDocumentsRequest`, откат на `table_columns.py` |
| `scripts/video_ocr.py` | Покадровый OCR видео: кадры через ffmpeg или AVFoundation, склейка повторов, таймкоды, JSON |
| `scripts/video_frames.swift` | Swift-обёртка на AVAssetImageGenerator (компилируется в кэш при первом вызове) |
| `scripts/vision_tables.swift` | Swift-обёртка (компилируется в `~/.cache/av-ocr/vision_tables_bin` при первом вызове) |
| `scripts/eval_accuracy.py` | Метрика качества: CER и точность чисел по dpi на образцах или реальных сканах (`--manifest`) |
| `scripts/make_test_scan.py` | Пишет три базовых образца (текстовый PDF, PNG, PDF-скан) |
| `scripts/selftest.py` | Полная самопроверка на сгенерированных образцах (101 проверок, с watchdog) |
| `scripts/check_arithmetic.py` | Проверка сумм строк и связки база/НДС/итог; JSON расхождений |
| `scripts/eval_tables.py` | Precision/recall/F1 по строкам и ячейкам таблиц против эталона |
| `schemas/ocr-output.schema.json` | JSON Schema для `vision_ocr.py --json` (`schema_version: "1.0"`); описание — `references/json-schema.md` |
| `requirements.txt`, `pyproject.toml` | Зафиксированные зависимости и конфиг ruff/mypy |
| `CHANGELOG.md`, `.github/workflows/ci.yml` | История версий и CI (py_compile + ruff + mypy + selftest) |
| `references/upd.md` | УПД: ключевые поля, строка итогов, как проверять суммы |
| `references/scan-table-columns.md` | Матричные таблицы на сканах: повороты, наклон, шапка, продолжения на других страницах |
| `references/large-diagram-ocr.md` | Огромные растровые схемы (родословные, оргструктуры): OCR по элементу при 3×, связи по линиям 1 px |

### Известные ограничения

- Скан, перевёрнутый на 180°, читается верно, но порядок строк выходит обратным — разверните файл заранее
  (для матричных таблиц `table_columns.py` сам определяет переворот и разворачивает рендер).
- На плотных таблицах Vision иногда теряет одиночную мелкую клетку; итоги проверяйте арифметикой.
- Плотная страница A4 стоит ~0.5 с (доминирует вызов Vision, рендер ~0.15 с), поэтому четыре потока дают
  лишь единицы процентов; реалистичная цифра — ~2.5 страницы/с.
- `crop_ocr` держит ~25–30 МБ RSS на вызов (Vision удерживает изображение каждого запроса): сотни кропов
  гоняйте по документам или диапазонам страниц (`--pages`), а не одним пакетом.
- Рукописные даты и ФИО могут распознаваться неверно (используйте `crop_ocr()` по метке на высоком dpi);
  на плотных таблицах Vision иногда теряет мелкую ячейку или путает строку — итоги проверяйте арифметикой.
- `vision_tables.py --engine swift` (macOS 26+) может вернуть 0 таблиц на повёрнутом/плотном скане;
  `--engine auto` откатывается на `table_columns.py`, явный `swift` теперь печатает предупреждение.

---

## License / Лицензия

MIT — use as-is. / Использовать как есть.
