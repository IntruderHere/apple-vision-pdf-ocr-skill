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

_SRC = os.path.join(_HERE, 'vision_tables.swift')
_CACHE_DIR = os.path.join(os.path.expanduser('~'), '.cache', 'apple-vision-pdf-ocr')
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


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('pdf')
    ap.add_argument('--page', type=int, required=True, help='номер страницы с 1')
    ap.add_argument('--dpi', type=int, default=vision_ocr.DEFAULT_DPI)
    ap.add_argument('--engine', choices=['auto', 'swift', 'columns'], default='auto',
                    help='auto: RecognizeDocumentsRequest, при пустом — table_columns')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--save-json', metavar='FILE',
                    help='сохранить весь машинный вывод (таблицы + транскрипт)')
    a = ap.parse_args()
    if a.page < 1:
        sys.exit(f'--page is 1-based: page 1 is the first page, got {a.page}')
    if a.dpi <= 0:
        sys.exit(f'--dpi must be > 0, got {a.dpi}')

    started = time.time()
    tables, text, engine = page_tables(a.pdf, a.page - 1, a.dpi, a.engine)
    if a.engine == 'swift' and not tables:
        print('warning: swift RecognizeDocumentsRequest вернул 0 таблиц '
              '(повёрнутый/плотный скан?); используйте --engine columns или auto',
              file=sys.stderr)
    if a.json:
        print(json.dumps({'page': a.page, 'engine': engine,
                          'tables': tables, 'text': text},
                         ensure_ascii=False, indent=1))
    else:
        print(f'стр. {a.page}: таблиц {len(tables)} (движок {engine})')
        for i, t in enumerate(tables, 1):
            rows = t.get('rows', [])
            print(f'  таблица {i}: строк {len(rows)}, '
                  f'столбцов {max((len(r) for r in rows), default=0)}')
            for row in rows:
                print('    ' + ' | '.join(c or '—' for c in _cells(row)))
    if a.save_json:
        with open(a.save_json, 'w', encoding='utf-8') as fh:
            json.dump({'page': a.page, 'engine': engine,
                       'tables': tables, 'text': text},
                      fh, ensure_ascii=False, indent=1)
    print(f'# {time.time() - started:.1f} с', file=sys.stderr)


if __name__ == '__main__':
    main()
