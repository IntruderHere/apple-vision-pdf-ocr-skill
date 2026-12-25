# Changelog

## v1.9.8 — 2026-12-25

- CLI watchdog `--timeout SEC` (default 180, `0` disables): each input file runs in a child
  process; a hung Apple Vision call (`VNRecognizeTextRequest` semaphore deadlock) is killed,
  retried once, then reported as a per-file error instead of hanging the batch.
- `--version` (`vision_ocr.py 1.9.8`, `__version__` constant).
- `_estimate_row_slope()` samples at most 140 blocks, bounding the O(n²·61) skew search on
  very dense pages.
- `vision_tables.py --engine swift`: explicit warning when `RecognizeDocumentsRequest`
  returns zero tables (rotated/dense scans; use `--engine auto|columns`).
- Repository hygiene: removed committed `st_*.log`; `.gitignore` ignores `*.log`; added
  `requirements.txt`, `pyproject.toml`, `CHANGELOG.md`, GitHub Actions CI (`selftest` on macOS).
- README/SKILL brought in sync: corrected 150 dpi/eval wording, garbage 76 → 0 after the
  company-prefix fix, removed obsolete 180° limitation, documented `--timeout`/deskew.
- `selftest.py` runs itself under a parent timeout (`VISION_SELFTEST_TIMEOUT`, default 180 s;
  exit 124 if Vision deadlocks) and has +2 checks (watchdog kill/JSON error, `--version`) → 81 PASS.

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
