#!/usr/bin/env python3
"""Структурированные таблицы со скана через Vision `RecognizeDocumentsRequest`.

macOS 26+: Swift-API возвращает готовую сетку таблицы — строки, столбцы,
объединённые ячейки (rowRange/columnRange) — без кластеризации по x и оценки
наклона. Обёртка компилирует `vision_tables.swift` при первом вызове и отдаёт
JSON с клетками. Если Swift/SDK недоступны или API не находит таблицу —
откат на геометрический `table_columns.py`.

    python3 vision_tables.py report.pdf --page 3
    python3 vision_tables.py report.pdf --page 3 --json
    python3 vision_tables.py report.pdf --page 3 --engine columns
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _SKILL_DIR)

import fitz  # noqa: E402

import vision_ocr  # noqa: E402  (поднимает sys.path и настройки OCR)
import check_arithmetic  # noqa: E402  (локальный модуль scripts/)

_SRC = os.path.join(_HERE, 'vision_tables.swift')
_CACHE_DIR = os.path.join(os.path.expanduser('~'), '.cache', 'av-ocr')
_BIN = os.path.join(_CACHE_DIR, 'vision_tables_bin')


def ensure_binary(rebuild=False):
    """Скомпилировать Swift-обёртку в кэш (пересборка при изменении исходника)."""
    if not os.path.exists(_SRC):
        raise RuntimeError('vision_tables.swift is missing')
    if (not rebuild and os.path.exists(_BIN)
            and os.path.getmtime(_BIN) >= os.path.getmtime(_SRC)):
        return _BIN
    os.makedirs(_CACHE_DIR, exist_ok=True)
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix='vision_tables_bin_', suffix='.tmp',
                               dir=_CACHE_DIR)
    os.close(fd)
    try:
        res = subprocess.run(['swiftc', '-O', '-o', tmp, _SRC],
                             capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            raise RuntimeError('swiftc failed: ' + (res.stderr or '').strip()[:300])
        os.replace(tmp, _BIN)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return _BIN


def _render_page_png(pdf, page_index, dpi):
    with fitz.open(pdf) as doc:
        pix = doc.load_page(page_index).get_pixmap(dpi=dpi, alpha=False)
    fd, path = tempfile.mkstemp(suffix='.png', prefix='vtables_')
    os.close(fd)
    pix.save(path)
    return path


def swift_tables(pdf, page_index, dpi=vision_ocr.DEFAULT_DPI):
    """Таблицы страницы через Swift Vision API.

    Возвращает список таблиц: [{'rows': [[{text, rowRange, columnRange}]]}]
    и полный текст страницы (transcript). Пустой список таблиц — не ошибка.
    """
    binary = ensure_binary()
    img = _render_page_png(pdf, page_index, dpi)
    try:
        res = subprocess.run([binary, img], capture_output=True, text=True,
                             timeout=120)
    finally:
        try:
            os.unlink(img)
        except OSError:
            pass
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:300] or 'vision_tables_bin failed')
    data = json.loads(res.stdout or '{}')
    docs = data.get('documents') or []
    tables = []
    text = ''
    for d in docs:
        text += d.get('text', '')
        tables.extend(d.get('tables') or [])
    return tables, text


def columns_tables(pdf, page_index, dpi=250):
    """Откат: геометрический разбор `table_columns.py` → одна таблица строк.

    Returns (tables, text) with the same contract as `swift_tables`: cell texts
    as strings in one transcript line per row; an empty/failed parse is [] or
    an exception, never a fake empty table.
    """
    res = subprocess.run(
        [sys.executable, os.path.join(_HERE, 'table_columns.py'), pdf,
         '--page', str(page_index + 1), '--dpi', str(dpi), '--json'],
        capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:300] or 'table_columns failed')
    data = json.loads(res.stdout)
    if data.get('error'):
        raise RuntimeError('table_columns: ' + str(data['error']))
    rows = [r['cells'] for r in data.get('rows', [])]
    cells = [[{
        'text': c,
        'rowRange': [ri, ri],
        'columnRange': [ci, ci],
    } for ci, c in enumerate(row)] for ri, row in enumerate(rows)]
    text = '\n'.join(' | '.join(c or '' for c in row) for row in rows)
    return ([{'rows': cells}] if rows else []), text


def page_tables(pdf, page_index, dpi=vision_ocr.DEFAULT_DPI, engine='auto'):
    """Таблицы страницы: Swift API, при неудаче/пустом результате — columns."""
    if engine in ('auto', 'swift'):
        try:
            tables, text = swift_tables(pdf, page_index, dpi)
            if tables or engine == 'swift':
                return tables, text, 'swift'
        except Exception as e:                                 # noqa: BLE001
            if engine == 'swift':
                raise
            print(f'note: vision_tables swift path unavailable ({e}); '
                  'falling back to table_columns.py', file=sys.stderr)
    try:
        tables, text = columns_tables(pdf, page_index, dpi)
    except Exception as exc:                                   # noqa: BLE001
        print(f'ERROR: таблицы не разобраны: {exc}', file=sys.stderr)
        return [], '', 'columns'
    return tables, text, 'columns'


def _cells(row):
    return [' '.join(c.get('text', '').split()) for c in row]


def table_grid(table):
    """Return list of text rows for a table (cells with rowRange/columnRange)."""
    rows = table.get('rows') or []
    out = []
    for row in rows:
        out.append([_norm_cell(c.get('text', '') if isinstance(c, dict) else c) for c in row])
    return out


def _norm_cell(s):
    return ' '.join(str(s or '').replace('\u00a0', ' ').split())


def export_csv(all_tables, path):
    """Write tables to CSV: plain grid for one table, page/table columns if many."""
    multi = len(all_tables) != 1
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh)
        if multi:
            w.writerow(['page', 'table', 'row'] + [f'col{i}' for i in range(1, max((len(r) for _, _, g, _ in all_tables for r in g), default=0) + 1)])
        for page, ti, grid, _raw in all_tables:
            for ri, row in enumerate(grid, 1):
                if multi:
                    w.writerow([page, ti, ri] + row)
                else:
                    w.writerow(row)


def export_xlsx(all_tables, path):
    """Write one sheet per page/table; honor merged rowRange/columnRange."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    wb.remove(wb.active)
    used = set()
    for page, ti, grid, raw in all_tables:
        name = f'p{page}_t{ti}'
        base = name
        n = 1
        while name in used:
            n += 1
            name = f'{base}_{n}'
        used.add(name)
        ws = wb.create_sheet(title=name[:31])
        for row in grid:
            ws.append(row)
        for c in ws[1]:
            c.font = Font(bold=True)
        merged = set()
        for r_i, row in enumerate(raw.get('rows') or []):
            for c_i, cell in enumerate(row):
                if not isinstance(cell, dict):
                    continue
                rr = cell.get('rowRange') or [r_i, r_i]
                cr = cell.get('columnRange') or [c_i, c_i]
                r1, r2, c1, c2 = int(rr[0]) + 1, int(rr[1]) + 1, int(cr[0]) + 1, int(cr[1]) + 1
                if r2 > r1 or c2 > c1:
                    key = (r1, r2, c1, c2)
                    if key not in merged:
                        merged.add(key)
                        try:
                            ws.merge_cells(start_row=r1, start_column=c1, end_row=r2, end_column=c2)
                        except Exception:
                            pass
        for col in ws.columns:
            width = max((len(str(c.value or '')) for c in col), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(60, max(8, width + 2))
    wb.save(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('pdf')
    ap.add_argument('--page', type=int, default=None, help='номер страницы с 1')
    ap.add_argument('--pages', default=None, help='страницы: 1-3,5 (1-based); можно вместо --page')
    ap.add_argument('--dpi', type=int, default=vision_ocr.DEFAULT_DPI)
    ap.add_argument('--engine', choices=['auto', 'swift', 'columns'], default='auto',
                    help='auto: RecognizeDocumentsRequest, при пустом — table_columns')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--save-json', metavar='FILE',
                    help='сохранить весь машинный вывод (таблицы + транскрипт)')
    ap.add_argument('--csv', metavar='FILE', help='экспорт таблиц в CSV')
    ap.add_argument('--xlsx', metavar='FILE', help='экспорт таблиц в XLSX (лист на таблицу)')
    ap.add_argument('--check-arithmetic', action='store_true',
                    help='проверить суммы строк/НДС и вывести расхождения (JSON + stderr)')
    a = ap.parse_args()
    if a.page is not None and a.pages is not None:
        ap.error('use either --page or --pages, not both')
    if a.page is None and a.pages is None:
        ap.error('one of --page or --pages is required')
    if a.page is not None and a.page < 1:
        sys.exit(f'--page is 1-based: page 1 is the first page, got {a.page}')
    if a.dpi <= 0:
        sys.exit(f'--dpi must be > 0, got {a.dpi}')

    started = time.time()
    with fitz.open(a.pdf) as doc:
        if doc.needs_pass:
            sys.exit('PDF is encrypted; decrypt it first (vision_ocr.py --password)')
        total = doc.page_count
    if a.page is not None:
        selected = [a.page]
    else:
        try:
            selected = sorted(vision_ocr._parse_pages(a.pages, total))
        except ValueError as exc:
            sys.exit(f'bad --pages: {exc}')
        if not selected:
            sys.exit(f'--pages selects no pages (document has {total})')
    if any(p < 1 or p > total for p in selected):
        sys.exit(f'page {selected[0]} does not exist: the document has {total} page(s)')
    results = []
    all_tables = []
    all_text = []
    for pi in selected:
        tables, text, eng = page_tables(a.pdf, pi - 1, a.dpi, a.engine)
        if a.engine == 'swift' and not tables:
            print('warning: swift RecognizeDocumentsRequest вернул 0 таблиц '
                  '(повёрнутый/плотный скан?); используйте --engine columns или auto',
                  file=sys.stderr)
        results.append({'page': pi, 'engine': eng, 'tables': tables, 'text': text})
        for ti, t in enumerate(tables, 1):
            all_tables.append((pi, ti, table_grid(t), t))
        all_text.append(text)
    arithmetic = check_arithmetic.check_tables([t for r in results for t in r['tables']]) if a.check_arithmetic else None
    if a.check_arithmetic:
        txt_res = check_arithmetic.check_text('\n'.join(all_text))
        arithmetic = {
            'ok': arithmetic['ok'] and txt_res['ok'],
            'checks': arithmetic['checks'] + txt_res['checks'],
            'mismatches': arithmetic['mismatches'] + txt_res['mismatches'],
        }
        if not arithmetic['ok']:
            print('ARITHMETIC WARNINGS:', file=sys.stderr)
            for m in arithmetic['mismatches']:
                print('  ' + json.dumps(m, ensure_ascii=False), file=sys.stderr)
    if a.csv:
        export_csv(all_tables, a.csv)
    if a.xlsx:
        export_xlsx(all_tables, a.xlsx)
    if a.json:
        if len(results) == 1:
            out = dict(results[0])
        else:
            out = {'pages': results, 'tables': [t for r in results for t in r['tables']]}
        if arithmetic is not None:
            out['arithmetic'] = arithmetic
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"стр. {r['page']}: таблиц {len(r['tables'])} (движок {r['engine']})")
            for i, t in enumerate(r['tables'], 1):
                rows = t.get('rows', [])
                print(f"  таблица {i}: строк {len(rows)}, "
                      f"столбцов {max((len(x) for x in rows), default=0)}")
                for row in rows:
                    print('    ' + ' | '.join(c or '—' for c in _cells(row)))
        if arithmetic is not None:
            print(f"арифметика: {'OK' if arithmetic['ok'] else 'РАСХОЖДЕНИЕ'} "
                  f"(проверок {arithmetic['checks']}, "
                  f"расхождений {len(arithmetic['mismatches'])})")
    if a.save_json:
        out = dict(results[0]) if len(results) == 1 else {'pages': results}
        if arithmetic is not None:
            out['arithmetic'] = arithmetic
        with open(a.save_json, 'w', encoding='utf-8') as fh:
            json.dump(out, fh, ensure_ascii=False, indent=1)
    print(f'# {time.time() - started:.1f} с', file=sys.stderr)
    if arithmetic is not None and not arithmetic['ok']:
        sys.exit(1)


if __name__ == '__main__':
    main()
