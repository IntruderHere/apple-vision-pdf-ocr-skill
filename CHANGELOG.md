# Changelog

## v1.10.1 — 2026-12-25

- Audit fixes: VAT amount equal to the tax rate (20% / 20,00) is no longer
  stripped as the rate token; subtotal rows are excluded from row-sum checks;
  hOCR output is valid XHTML (page divs, XML-escaped text); searchable PDF
  refuses to overwrite its input; vision_tables rejects out-of-range pages
  and malformed --pages with a clean error; selftest 101 PASS.

## v1.10.0 — 2026-12-25

- Structured output: `--searchable-pdf OUT.pdf` (invisible Vision text overlay, hOCR via `--hocr`);
  stable `--json` contract with `schema_version: "1.0"` and `schemas/ocr-output.schema.json`;
  `vision_tables.py --csv/--xlsx` exports (multi-page `--pages`, merged cell ranges).
- Table arithmetic: `scripts/check_arithmetic.py` (also `vision_tables.py --check-arithmetic`)
  checks row sums against Итого/Всего and VAT/base/total; `scripts/eval_tables.py` computes
  row/cell precision/recall/F1.
- Reliability: encrypted PDFs via `--password` / `VISION_OCR_PASSWORD`; `--page-timeout SEC`
  isolates hung pages in per-page child processes; tests for encrypted/wrong password,
  searchable PDF/hOCR, JSON schema, table exports/arithmetic, eval_tables; CI matrix
  macOS 14/15/latest; 97 selftest checks PASS.

## v1.9.9 — 2026-12-25

- Decimal commas by default in text output: `fix_decimal_commas` is applied in
  `ocr_pdf()` and CLI text mode unless `--raw`; `--normalize` adds NBSP/№/ООО fixes.
- `fix_decimal_commas` now also converts table cells (`0.00`, `7.50`, `330319.97`,
  `1000000.00`, `00.00₽`) while leaving dates (`28.08.2026`, `29.06 2026`) and
  `20.26 г.` untouched; selftest 83 PASS.

## v1.9.8 — 2026-12-25

- Skill renamed to `av-ocr`; SKILL name/display-name, local paths, README (RU/EN),
  pyproject, clone URLs and cache directory (`~/.cache/av-ocr`) updated.
- GitHub repository renamed to `IntruderHere/av-ocr-skill`; only tag/release `v1.4.1`
  is kept as the historical baseline.

## v1.9.7 — 2026-12-25

- Tech debt: split `vision_ocr.py` into `vision_ocr.py` (CLI/render/Vision/PDF/images),
  `vision_layout.py` (reading order, amount gluing, deskew) and `vision_text.py`
  (normalization, INN/OGRN/SNILS checks); public API remains in `vision_ocr`.
- `ruff check` clean; `mypy` passes on the new modules; CI runs ruff + mypy + selftest.
- README/SKILL module map and files table updated (RU/EN); duplicates/logs cleaned.

## v1.9.6 — 2026-12-25

- Ruff-clean code and ruff step in CI (unused imports, ambiguous loop vars, chained
  exceptions); version bump across SKILL/README/CHANGELOG/pyproject/`__version__`.

## v1.9.5 — 2026-12-25

- CLI watchdog `--timeout SEC` (default 180, `0` disables): each input file runs in a child
  process; a hung Apple Vision call (`VNRecognizeTextRequest` semaphore deadlock) is killed,
  retried once, then reported as a per-file error instead of hanging the batch.
- `--version` (`__version__`); note when `--normalize/--raw` are ignored with `--json`.
- `_estimate_row_slope()` samples at most 140 blocks, bounding dense-page skew search.
- `vision_tables.py --engine swift`: explicit warning when `RecognizeDocumentsRequest`
  returns zero tables (rotated/dense scans; use `--engine auto|columns`).
- Repository hygiene: removed committed `st_*.log` from current tree and history; `.gitignore`
  adds `*.log`; added `requirements.txt`, `pyproject.toml`, `CHANGELOG.md`, GitHub Actions CI.
- `selftest.py` re-execs under a parent timeout (`VISION_SELFTEST_TIMEOUT`, default 180 s;
  exit 124 on deadlock); +2 checks -> 81 PASS.

## v1.9.4

- Row-skew deskew (`_estimate_row_slope`/`_deskew_blocks`) before `reading_order()` line
  grouping; fixed «Итого прямые затраты» alignment on 13-column scanned КС-2 forms.
- Vertical amount gluing starts only for valid thousands groupings or 4+ digit fragments;
  «7 50» + «384,05» from adjacent table rows are no longer merged.
- `selftest` 79 PASS.

## v1.9.3

- Fix: rejected vertical amount-merge chains no longer drop numeric blocks (bank account
  numbers were lost from `reading_order()` on payment orders); regression test added.
- `selftest` 77 PASS.

## v1.9.2

- `fix_company_prefixes()`: mixed OCR tokens `0O0`/`0О0`/`0ОO` → `ООО` automatically in
  reading order and `normalize_ocr_text()`; amounts (`8 000 000,00`) untouched.
- Corpus garbage tokens 76 → 0.

## v1.9.1

- `CGPDFDocument` LRU cache by (mtime, size); per-crop autorelease pools; single combined
  rotation in `table_columns.derotated_blocks`; early exit in `upright_deg`; explicit
  `--deg` no longer flipped; removed dead Pillow loader; selftest 74 PASS.

## v1.9.0

- Correct 12-digit ИНН checksum; `fix_decimal_commas` no longer rewrites versions/clauses.
- `_parse_pages` accepts iterables, rejects negative/malformed specs.
- Geometry-aware amount gluing replaces text-based `repair_split_amounts`.
- `eval_accuracy`: CER without page markers, token-multiset number matching, scan built at
  the tested dpi.
- `table_columns` interval-overlap column clustering; stricter `is_amount` (dates/plain
  integers rejected); `vision_tables` unified JSON `text`; corrupt PDF → error JSON + rc 1;
  MuPDF stdout silenced; CLI validation; `image_frame_count` metadata-only; image batch
  decodes once; `video_ocr` no-frames is an error; `crop_ocr`/`repair_requisites` forward
  language options; selftest 74 PASS.

## v1.8.x

- Frame-by-frame video OCR (`video_ocr.py`, Swift AVFoundation fallback); image formats via
  ImageIO/Pillow; orientation rescue (`_upright_rescue`) and split-amount gluing.

## v1.7.0

- OCR any raster image (PNG/JPEG/TIFF/HEIC/GIF/BMP/ICO/WebP/JP2/PSD/TGA), multi-frame TIFF/GIF.

## v1.6.0

- PDF `/Rotate` honored through Vision orientation hints without bitmap resampling.

## v1.5.0

- 250 dpi default, ru-RU + en-US default languages, per-page autorelease pools, matrix
  table helpers (`vision_table_row.py`, `table_columns.py`, `vision_tables.py`), `eval_accuracy.py`.

## v1.4.1

- Baseline before the audit/QA series.
