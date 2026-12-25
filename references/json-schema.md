# JSON output contract (`vision_ocr.py --json`)

`--json` prints a JSON array with one object per input file. The contract is
stable within the 1.x series; new optional fields may be added, existing
field names/types are not renamed or removed within `schema_version: "1.0"`.

Schema: [`schemas/ocr-output.schema.json`](../schemas/ocr-output.schema.json).

```json
[
  {
    "schema_version": "1.0",
    "file": "/abs/path/scan.pdf",
    "pages": [
      {"page": 1, "blocks": [
        {"text": "Всего к оплате", "confidence": 1.0,
         "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.02}
      ]},
      {"page": 2, "text": "текст из доверенного текстового слоя"},
      {"page": 3, "error": "[OCR ERROR p3: ...]"}
    ]
  }
]
```

- `schema_version` — `"1.0"`.
- `file` — input path as passed to the CLI.
- `pages` — array of page records:
  - `blocks`: `text`, `confidence` (0..1), normalized bbox `x,y,w,h` (Vision
    coordinates, origin bottom-left);
  - `text`: trusted PDF text layer (not OCR'd);
  - `error`: page-level OCR error.
- `error` (top-level on an item) — whole-file error (`pages` is omitted).
- `--searchable-pdf` mode returns one object with `searchable_pdf`:
  `file`, `output`, `font`, `pages`, `inserted_blocks`, and optional `hocr`.

Validate output locally:

```python
import json, jsonschema
schema = json.load(open("schemas/ocr-output.schema.json"))
data = json.load(open("result.json"))
jsonschema.validate(data, schema)
```

`schemas/ocr-output.schema.json` is also checked by `scripts/selftest.py`.
