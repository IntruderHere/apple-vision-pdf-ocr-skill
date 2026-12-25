#!/usr/bin/env python3
"""Метрика качества распознавания: CER и точность чисел по dpi.

Сам строит эталонные образцы (текст, плотная числовая таблица, форма с
реквизитами), рендерит их как скан-PDF и считает:
  CER — доля ошибочных символов (расстояние Левенштейна / длина эталона);
  числа — доля сумм, прочитанных точно (совпадение с точностью до пробелов).
Отдельно можно прогнать свои реальные сканы: `--manifest file.json` со списком
{"pdf": "...", "text_file": "..."} (или "text": "...") — эталон текста страницы.

    python3 scripts/eval_accuracy.py                 # синтетика, dpi 150/200/250
    python3 scripts/eval_accuracy.py --dpi 150,250 --json
    python3 scripts/eval_accuracy.py --manifest real.json
"""
import argparse
import collections
import json
import os
import random
import re
import shutil
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _SKILL_DIR)
sys.path.insert(0, _HERE)

import fitz  # noqa: E402

import vision_ocr  # noqa: E402


def _font():
    import make_test_scan as mts
    return mts._font()


def levenshtein(a, b):
    """Расстояние Левенштейна (две строки, O(min len) памяти)."""
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _flat(text):
    return ' '.join(text.split())


def cer(expected, got):
    e, g = _flat(expected), _flat(got)
    if not e:
        return 0.0
    return levenshtein(e, g) / float(len(e))


def _scan_pdf(outdir, name, doc, dpi=200):
    """Текстовая страница → PNG → PDF-скан (как у сканера/копира)."""
    png = os.path.join(outdir, name + '.png')
    doc.load_page(0).get_pixmap(dpi=dpi, alpha=False).save(png)
    scan = fitz.open()
    page = scan.new_page(width=doc[0].rect.width, height=doc[0].rect.height)
    page.insert_image(page.rect, filename=png)
    pdf = os.path.join(outdir, name + '.pdf')
    scan.save(pdf)
    scan.close()
    return pdf


def build_synthetic(outdir, scan_dpi=200):
    """Три эталонных образца: проза, плотная таблица сумм, реквизиты."""
    font = _font()
    random.seed(11)
    items = []

    # 1. Проза 10 pt
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_font(fontname='F1', fontfile=font)
    lines = [
        'Акт выполненных работ по договору подряда',
        'Исполнитель выполнил, а Заказчик принял работы по ремонту кровли.',
        'Срок выполнения работ составляет сорок пять календарных дней.',
        'Цена договора определяется сметной стоимостью выполненных работ.',
        'Оплата производится в течение десяти рабочих дней после подписания.',
    ]
    for i in range(20):
        lines.append(f'Пункт {i + 1}. {lines[i % 5]}')
    y = 60
    for line in lines:
        page.insert_text((40, y), line, fontname='F1', fontsize=10)
        y += 18
    expected = '\n'.join(lines)
    pdf = _scan_pdf(outdir, 'prose', doc, dpi=scan_dpi)
    doc.close()
    items.append({'name': 'проза 10pt', 'pdf': pdf, 'expected': expected,
                  'numbers': []})

    # 2. Плотная числовая таблица 8 pt
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_font(fontname='F1', fontfile=font)
    y = 40
    nums = []
    for i in range(55):
        left = f'{random.randint(1, 999999):,}'.replace(',', ' ') + f',{random.randint(0, 99):02d}'
        right = f'{random.randint(1, 99)},00'
        nums.extend([left, right])
        page.insert_text((30, y), f'{i + 1}. Позиция ведомости', fontname='F1', fontsize=8)
        page.insert_text((330, y), left, fontname='F1', fontsize=8)
        page.insert_text((480, y), right, fontname='F1', fontsize=8)
        y += 12
    pdf = _scan_pdf(outdir, 'numbers', doc, dpi=scan_dpi)
    doc.close()
    items.append({'name': 'таблица 8pt', 'pdf': pdf, 'expected': '',
                  'numbers': nums})

    # 3. Реквизиты: ИНН/ОГРН/КПП
    doc = fitz.open()
    page = doc.new_page(width=595, height=400)
    page.insert_font(fontname='F1', fontfile=font)
    rows = [('ИНН', '7707083893'), ('ОГРН', '1027700132195'),
            ('КПП', '773601001'), ('БИК', '044525225'),
            ('Сумма договора', '1 250 000,00')]
    y = 60
    for label, value in rows:
        page.insert_text((40, y), label, fontname='F1', fontsize=11)
        page.insert_text((220, y), value, fontname='F1', fontsize=11)
        y += 28
    pdf = _scan_pdf(outdir, 'form', doc, dpi=scan_dpi)
    doc.close()
    items.append({'name': 'реквизиты', 'pdf': pdf, 'expected': '',
                  'numbers': [v for _, v in rows if not v.startswith('0445')]})
    return items


def _ocr_text(pdf, dpi):
    """OCR text without page markers — CER compares against page text only."""
    chunks = []
    for _no, kind, payload in vision_ocr.ocr_pdf_pages(
            pdf, dpi=dpi, force_ocr=True):
        if kind == 'text':
            chunks.append(payload)
        elif kind == 'blocks':
            chunks.append('\n'.join(vision_ocr.reading_order(payload)))
    return '\n'.join(chunks)


_NUM_TOKEN = re.compile(
    r'(?<![\d.,-])-?(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,]\d{1,2})?(?![\d])')


def _amount_tokens(text):
    """Normalised amount tokens (multiset) — substring match is not exact."""
    out = collections.Counter()
    for m in _NUM_TOKEN.finditer(text):
        s = m.group(0).replace(' ', '').replace('\u00a0', '')
        if s.count(',') + s.count('.') > 1:
            continue
        out[s.replace(',', '.')] += 1
    return out


def _exact_numbers(expected, ocr_text):
    exp = _amount_tokens(' '.join(expected))
    got = _amount_tokens(ocr_text)
    return sum(min(n, got.get(k, 0)) for k, n in exp.items())


def evaluate(items, dpis):
    out = []
    for item in items:
        row = {'name': item['name'], 'results': []}
        for dpi in dpis:
            raw = _ocr_text(item['pdf'], dpi)
            entry = {'dpi': dpi}
            if item.get('expected'):
                entry['cer'] = round(100.0 * cer(item['expected'], raw), 2)
            if item.get('numbers'):
                exact = _exact_numbers(item['numbers'], raw)
                entry['numbers_exact'] = exact
                entry['numbers_total'] = len(item['numbers'])
                entry['numbers_pct'] = round(100.0 * exact / len(item['numbers']), 1)
            row['results'].append(entry)
        out.append(row)
    return out


def load_manifest(path):
    items = []
    with open(path, encoding='utf-8') as fh:
        entries = json.load(fh)
    if not isinstance(entries, list):
        raise ValueError('--manifest must contain a JSON list of entries')
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not entry.get('pdf'):
            raise ValueError(f'--manifest entry {i} has no "pdf" field')
        if not os.path.exists(entry['pdf']):
            raise ValueError(f'--manifest entry {i}: no such file {entry["pdf"]!r}')
        text = entry.get('text', '')
        if entry.get('text_file'):
            with open(entry['text_file'], encoding='utf-8') as fh:
                text = fh.read()
        items.append({'name': entry.get('name') or os.path.basename(entry['pdf']),
                      'pdf': entry['pdf'], 'expected': text, 'numbers': []})
    return items


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dpi', default='150,200,250')
    ap.add_argument('--manifest', help='JSON-список реальных сканов с эталоном')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--keep', action='store_true')
    a = ap.parse_args()
    try:
        dpis = [int(d) for d in a.dpi.split(',') if d.strip()]
    except ValueError:
        ap.error(f'--dpi expects comma-separated integers, got {a.dpi!r}')
    if not dpis or any(d <= 0 for d in dpis):
        ap.error('--dpi must contain positive integers')
    outdir = tempfile.mkdtemp(prefix='ocr_eval_')
    try:
        if a.manifest:
            try:
                items = load_manifest(a.manifest)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                ap.error(f'--manifest: {exc}')
            results = evaluate(items, dpis)
        else:
            results = []
            for dpi in dpis:
                sub = os.path.join(outdir, f'dpi_{dpi}')
                os.makedirs(sub, exist_ok=True)
                items = build_synthetic(sub, scan_dpi=dpi)
                part = evaluate(items, [dpi])
                if not results:
                    results = [{'name': r['name'], 'results': []} for r in part]
                for dst, src in zip(results, part):
                    dst['results'].extend(src['results'])
    finally:
        if a.keep:
            print(f'fixtures: {outdir}', file=sys.stderr)
        else:
            shutil.rmtree(outdir, ignore_errors=True)

    if a.json:
        print(json.dumps({'dpi': dpis, 'results': results},
                         ensure_ascii=False, indent=1))
        return
    print(f'{"образец":<16} {"dpi":>4} {"CER %":>7} {"числа":>12}')
    for row in results:
        for e in row['results']:
            c = f"{e['cer']:.2f}" if 'cer' in e else '—'
            n = (f"{e['numbers_exact']}/{e['numbers_total']} "
                 f"({e['numbers_pct']}%)" if 'numbers_exact' in e else '—')
            print(f"{row['name']:<16} {e['dpi']:>4} {c:>7} {n:>14}")


if __name__ == '__main__':
    main()
