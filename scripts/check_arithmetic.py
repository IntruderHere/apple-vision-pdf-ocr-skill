#!/usr/bin/env python3
"""Arithmetic checks for OCR tables and Russian financial text (no OCR deps).

Functions are importable from `vision_tables.py` and usable as a CLI:

    check_arithmetic.py --text ocr.txt [--json]
    check_arithmetic.py --tables tables.json [--json]

Exit code 1 if mismatches are found, 0 otherwise.
"""
import argparse
import json
import re
import sys

_AMOUNT_RE = re.compile(r'^[-+]?\(?\d[\d \u00a0]*(?:[.,]\d{1,2})?\)?$')
_VAT_RE = re.compile(r'НДС\s*(?:по\s+ставке\s*)?(\d+(?:[.,]\d+)?)\s*%', re.I)


def parse_amount(value):
    if value is None:
        return None
    s = str(value).strip()
    if not s or not _AMOUNT_RE.match(s):
        return None
    neg = s.startswith('(') and s.endswith(')')
    s = re.sub(r'[()\s\u00a0]', '', s).replace(',', '.')
    try:
        n = float(s)
    except ValueError:
        return None
    return -n if neg else n


def _norm(s):
    return ' '.join(str(s or '').replace('\u00a0', ' ').split())


def check_table(table):
    """Sum numeric columns above Итого/Всего rows in one table dict."""
    rows = table.get('rows') or []
    grid = []
    for row in rows:
        vals = []
        for c in row:
            vals.append(_norm(c.get('text', '') if isinstance(c, dict) else c))
        grid.append(vals)
    mismatches = []
    checks = 0
    for ri, row in enumerate(grid):
        joined = ' '.join(row).strip().lower()
        if not joined or not re.match(r'^(итого|всего|total)\b', joined):
            continue
        for ci, cell in enumerate(row):
            total = parse_amount(cell)
            if total is None:
                continue
            nums = []
            for rj in range(ri):
                prev = grid[rj]
                if ci >= len(prev):
                    continue
                v = parse_amount(prev[ci])
                if v is not None:
                    nums.append(v)
            if not nums:
                continue
            checks += 1
            s = round(sum(nums), 2)
            if abs(s - round(total, 2)) > 0.01:
                mismatches.append({
                    'row': ri + 1, 'column': ci + 1,
                    'label': ' '.join(row).strip()[:80],
                    'expected_sum': s, 'found_total': round(total, 2),
                    'delta': round(total - s, 2),
                    'terms': len(nums),
                })
    return checks, mismatches


def check_tables(tables):
    checks = 0
    mismatches = []
    for ti, t in enumerate(tables or [], 1):
        c, m = check_table(t)
        checks += c
        for x in m:
            x['table'] = ti
            mismatches.append(x)
    return {'ok': not mismatches, 'checks': checks, 'mismatches': mismatches}


def check_text(text):
    """VAT/base/total checks from lines like `Сумма НДС 22% 112 580,73`."""
    lines = [_norm(x) for x in str(text or '').splitlines()]
    lines = [x for x in lines if x]
    mismatches = []
    checks = 0
    base = vat = total_with_vat = None
    base_ri = None
    for i, line in enumerate(lines):
        low = line.lower()
        is_vat = 'ндс' in low and bool(_VAT_RE.search(line))
        is_with_vat = 'с учетом ндс' in low or 'с учётом ндс' in low
        if is_with_vat:
            nums = [parse_amount(tok) for tok in re.findall(r'[-+]?\(?\d[\d \u00a0]*(?:[.,]\d{1,2})?\)?', line)]
            nums = [n for n in nums if n is not None]
            if nums:
                total_with_vat = nums[-1]
            continue
        if is_vat and not is_with_vat:
            m = _VAT_RE.search(line)
            rate = float(m.group(1).replace(',', '.')) if m else None
            nums = [parse_amount(tok) for tok in re.findall(r'[-+]?\(?\d[\d \u00a0]*(?:[.,]\d{1,2})?\)?', line)]
            # drop the rate token itself (e.g. 22) when no decimal
            nums = [n for n in nums if n is not None and not (rate is not None and abs(n - rate) < 1e-9)]
            vat_val = nums[-1] if nums else None
            if rate is not None and vat_val is not None and base is not None:
                checks += 1
                exp = round(base * rate / 100.0, 2)
                if abs(exp - round(vat_val, 2)) > 0.02:
                    mismatches.append({'line': i + 1, 'kind': 'vat',
                                       'label': line[:100], 'base': base,
                                       'rate': rate, 'expected': exp,
                                       'found': round(vat_val, 2)})
                vat = round(vat_val, 2)
            continue
        if re.match(r'^(итого|всего)\b', low) and not any(w in low for w in ('ндс',)):
            nums = [parse_amount(tok) for tok in re.findall(r'[-+]?\(?\d[\d \u00a0]*(?:[.,]\d{1,2})?\)?', line)]
            nums = [n for n in nums if n is not None]
            if nums:
                base = nums[0]
                base_ri = i
                continue
        if is_with_vat and vat is not None and base is not None and base_ri is not None and i > base_ri:
            pass
    if base is not None and vat is not None and total_with_vat is not None:
        checks += 1
        exp = round(base + vat, 2)
        if abs(exp - round(total_with_vat, 2)) > 0.02:
            mismatches.append({'kind': 'total_with_vat', 'base': base, 'vat': vat,
                               'expected': exp, 'found': round(total_with_vat, 2)})
    return {'ok': not mismatches, 'checks': checks, 'mismatches': mismatches}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--tables', metavar='JSON', help='vision_tables.py --json output')
    g.add_argument('--text', metavar='FILE', help='OCR text file')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    if a.tables:
        data = json.load(open(a.tables, encoding='utf-8'))
        tables = data.get('tables', []) if isinstance(data, dict) else data
        res = check_tables(tables)
    else:
        res = check_text(open(a.text, encoding='utf-8').read())
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(('OK' if res['ok'] else 'MISMATCH') +
              f": проверок {res['checks']}, расхождений {len(res['mismatches'])}")
        for m in res['mismatches']:
            print('  ', json.dumps(m, ensure_ascii=False))
    sys.exit(0 if res['ok'] else 1)


if __name__ == '__main__':
    main()
