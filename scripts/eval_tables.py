#!/usr/bin/env python3
"""Row/cell-level precision/recall/F1 for extracted tables vs ground truth.

    eval_tables.py --extracted-json tables.json --truth expected.json [--json]

Extracted JSON: output of `vision_tables.py --json` (single page dict or pages).
Truth JSON: list of tables; each table is a list of rows; each row is a list of
strings (or {"rows": [[...]]} for one table). Text is whitespace-normalized,
trailing empty cells in a row are dropped.
"""
import argparse
import json
import sys


def _cell(x):
    if isinstance(x, dict):
        x = x.get('text', '')
    return ' '.join(str(x or '').replace('\u00a0', ' ').split())


def _row(row):
    vals = [_cell(c) for c in row]
    while vals and not vals[-1]:
        vals.pop()
    return tuple(vals)


def _tables_from_extracted(data):
    if isinstance(data, list):
        return [[[_cell(c) for c in row] for row in (t.get('rows') or [])] for t in data]
    tables = data.get('tables') or []
    if tables:
        return [[[_cell(c) for c in row] for row in (t.get('rows') or [])] for t in tables]
    pages = data.get('pages') or []
    out = []
    for p in pages:
        for t in p.get('tables') or []:
            out.append([[_cell(c) for c in row] for row in (t.get('rows') or [])])
    return out


def _norm_truth(tdata):
    if isinstance(tdata, dict) and 'rows' in tdata:
        return tdata['rows']
    return tdata


def evaluate(ext_tables, truth_tables):
    ext_rows, gt_rows = [], []
    for t in ext_tables:
        for r in t:
            if _row(r):
                ext_rows.append(_row(r))
    for t in truth_tables:
        t = _norm_truth(t)
        for r in t:
            if _row(r):
                gt_rows.append(_row(r))
    def prf(a, b, key):
        from collections import Counter
        ca, cb = Counter(a), Counter(b)
        tp = sum((ca & cb).values())
        p = tp / sum(ca.values()) if ca else (1.0 if not cb else 0.0)
        r = tp / sum(cb.values()) if cb else (1.0 if not ca else 0.0)
        f = 2 * p * r / (p + r) if p + r else 0.0
        return {'precision': round(p, 4), 'recall': round(r, 4), 'f1': round(f, 4),
                'tp': tp, 'pred': sum(ca.values()), 'truth': sum(cb.values())}
    ext_cells, gt_cells = [], []
    for t in ext_tables:
        for ri, r in enumerate(t):
            for ci, c in enumerate(r):
                if _cell(c):
                    ext_cells.append((ri, ci, _cell(c)))
    for t in truth_tables:
        t = _norm_truth(t)
        for ri, r in enumerate(t):
            for ci, c in enumerate(r):
                if _cell(c):
                    gt_cells.append((ri, ci, _cell(c)))
    return {'rows': prf(ext_rows, gt_rows, 'row'),
            'cells': prf(ext_cells, gt_cells, 'cell')}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--extracted-json', required=True)
    ap.add_argument('--truth', required=True, help='JSON: list of tables (rows of strings)')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    ext = _tables_from_extracted(json.load(open(a.extracted_json, encoding='utf-8')))
    truth = json.load(open(a.truth, encoding='utf-8'))
    if (isinstance(truth, list) and truth and isinstance(truth[0], list)
            and (not truth[0] or isinstance(truth[0][0], str))):
        truth = [truth]  # single table as list of rows
    res = evaluate(ext, truth)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        for k in ('rows', 'cells'):
            x = res[k]
            print(f"{k}: P={x['precision']:.3f} R={x['recall']:.3f} F1={x['f1']:.3f} "
                  f"({x['tp']}/{x['pred']} vs {x['truth']})")
    sys.exit(0 if res['rows']['f1'] == 1.0 and res['cells']['f1'] == 1.0 else 1)


if __name__ == '__main__':
    main()
