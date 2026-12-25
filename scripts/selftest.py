#!/usr/bin/env python3
"""Самопроверка OCR-скриптов на синтетических образцах.

    python3 scripts/selftest.py [--keep]

Строит образцы во временной папке (текстовый PDF, скан-PDF, PNG, PDF с
невидимым текстовым слоем-«штампом», плотная таблица 9 pt) и проверяет:
порядок чтения, детект текстового слоя, crop_ocr (включая retry на мелком
тексте), vision_table_row и JSON-режим CLI.

Код возврата 0 — всё сошлось. `--keep` оставляет образцы и печатает путь.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _SKILL_DIR)
sys.path.insert(0, _HERE)

import fitz  # noqa: E402

import make_test_scan as mts  # noqa: E402
import video_ocr  # noqa: E402
import vision_ocr  # noqa: E402

FAILED = []


def check(name, cond, detail=''):
    if cond:
        print(f'PASS  {name}')
    else:
        print(f'FAIL  {name}' + (f' — {detail}' if detail else ''))
        FAILED.append(name)


def build_fixtures(outdir):
    """Синтетические документы; возвращает пути."""
    font = mts._font()
    paths = {k: os.path.join(outdir, v) for k, v in (
        ('text_pdf', 'test_text.pdf'),
        ('png', 'test_scan.png'),
        ('scan_pdf', 'test_scan.pdf'),
        ('wm_pdf', 'test_wm.pdf'),
        ('dense_pdf', 'test_dense_scan.pdf'),
        ('many_pdf', 'test_many_scans.pdf'),
        ('sideways_pdf', 'test_sideways.pdf'),
        ('hidden_pdf', 'test_hidden_text.pdf'),
        ('layer_table_pdf', 'test_layer_table.pdf'),
    )}

    doc = fitz.open()
    mts.build_page(doc, font)
    doc.save(paths['text_pdf'])
    doc.load_page(0).get_pixmap(dpi=150, alpha=False).save(paths['png'])
    doc.close()

    scan = fitz.open()
    page = scan.new_page(width=595, height=400)
    page.insert_image(page.rect, filename=paths['png'])
    scan.save(paths['scan_pdf'])
    scan.close()

    # скан + невидимый «штамп» ЭДО: раньше такая страница молча пропускалась
    wm = fitz.open()
    page = wm.new_page(width=595, height=400)
    page.insert_image(page.rect, filename=paths['png'])
    page.insert_font(fontname='F1', fontfile=font)
    page.insert_text((20, 20),
                     'Сформировано в системе электронного документооборота 1',
                     fontname='F1', fontsize=4, render_mode=3)
    wm.save(paths['wm_pdf'])
    wm.close()

    # плотная таблица 9 pt: Vision теряет часть строк на низком dpi
    dense = fitz.open()
    page = dense.new_page(width=595, height=500)
    page.insert_font(fontname='F1', fontfile=font)
    page.insert_text((40, 40), 'Ведомость объёмов работ', fontname='F1', fontsize=13)
    for i in range(12):
        y = 80 + i * 14
        page.insert_text((40, y), f'Строка {i + 1}', fontname='F1', fontsize=9)
        page.insert_text((200, y), f'{1000 + i * 111},00', fontname='F1', fontsize=9)
        page.insert_text((320, y), f'{(i + 1) * 3}', fontname='F1', fontsize=9)
    dense_png = os.path.join(outdir, 'dense.png')
    dense.load_page(0).get_pixmap(dpi=150, alpha=False).save(dense_png)
    dense_scan = fitz.open()
    page = dense_scan.new_page(width=595, height=500)
    page.insert_image(page.rect, filename=dense_png)
    dense_scan.save(paths['dense_pdf'])
    dense_scan.close()

    # «фото на боку»: картинка повёрнута, без /Rotate у страницы
    from PIL import Image
    sideways_png = os.path.join(outdir, 'sideways.png')
    Image.open(paths['png']).rotate(90, expand=True).save(sideways_png)
    side = fitz.open()
    page = side.new_page(width=400, height=595)
    page.insert_image(page.rect, filename=sideways_png)
    side.save(paths['sideways_pdf'])
    side.close()

    # скан + невидимый (opacity 0) и белый текст: страница обязана уйти в OCR
    hidden = fitz.open()
    page = hidden.new_page(width=595, height=400)
    page.insert_image(page.rect, filename=paths['png'])
    page.insert_font(fontname='F1', fontfile=font)
    page.insert_text((20, 20), 'Сформировано в системе ЭДО, подписано ЭП',
                     fontname='F1', fontsize=10, fill_opacity=0)
    page.insert_text((20, 40), 'Документ подписан, проверка не требуется',
                     fontname='F1', fontsize=10, color=(1, 1, 1))
    hidden.save(paths['hidden_pdf'])
    hidden.close()

    # таблица с настоящим текстовым слоем, нарисованная «снизу вверх»
    table = fitz.open()
    page = table.new_page(width=595, height=400)
    page.insert_font(fontname='F1', fontfile=font)
    for y, left, right in ((300, 'Итого', '137 503,38'),
                           (200, 'Всего к оплате', '6 200,00'),
                           (100, 'Наименование', 'Сумма')):
        page.insert_text((40, y), left, fontname='F1', fontsize=12)
        page.insert_text((300, y), right, fontname='F1', fontsize=12)
    table.save(paths['layer_table_pdf'])
    table.close()

    # 12 одинаковых скан-страниц: многопоточный режим и повторные прогоны
    many = fitz.open()
    for _ in range(12):
        page = many.new_page(width=595, height=400)
        page.insert_image(page.rect, filename=paths['png'])
    many.save(paths['many_pdf'])
    many.close()

    return paths


def run_cli_checks(paths, outdir):
    """CLI-проверки, вызывающие Vision в отдельных процессах.

    Должны выполняться ДО первого in-process вызова Vision: если процесс-родитель
    уже инициализировал Vision (даже потом простаивает), дочерний CLI иногда
    навсегда встаёт в дедлок Apple Vision (VNCRImageReaderDetector /
    dispatch_semaphore_wait). Поэтому main() запускает эту фазу отдельным
    процессом до своих Vision-проверок.
    """
    font = mts._font()
    # --- 7. CLI: таблица по метке и JSON
    row = subprocess.run(
        [sys.executable, os.path.join(_HERE, 'vision_table_row.py'),
         paths['scan_pdf'], '--page', '1', '--label', 'Всего к оплате'],
        capture_output=True, text=True)
    check('vision_table_row читает строку',
          row.returncode == 0 and row.stdout.startswith('Всего к оплате | '),
          (row.stdout or row.stderr).strip()[:120])
    row0 = subprocess.run(
        [sys.executable, os.path.join(_HERE, 'vision_table_row.py'),
         paths['scan_pdf'], '--page', '0', '--label', 'Всего к оплате'],
        capture_output=True, text=True)
    check('vision_table_row: --page 0 отклонён (нумерация с 1)',
          row0.returncode != 0 and '1-based' in row0.stderr,
          (row0.stderr or '').strip()[:120])

    js = subprocess.run(
        [sys.executable, os.path.join(_SKILL_DIR, 'vision_ocr.py'),
         paths['scan_pdf'], '--json'],
        capture_output=True, text=True)
    try:
        data = json.loads(js.stdout)
        has_blocks = bool(data[0]['pages'][0]['blocks'][0]['text'])
    except Exception as e:  # noqa: BLE001
        data, has_blocks = None, False
        check('CLI --json разбирается', False, f'{e}: {js.stdout[:120]}')
    else:
        check('CLI --json разбирается', has_blocks)
        check('CLI --json: schema_version=1.0', data[0].get('schema_version') == '1.0',
              str(data[0].get('schema_version')))
        schema_path = os.path.join(_SKILL_DIR, 'schemas', 'ocr-output.schema.json')
        try:
            import jsonschema
            schema = json.load(open(schema_path, encoding='utf-8'))
            jsonschema.validate(data, schema)
            check('CLI --json: валиден по JSON Schema', True)
        except ImportError:
            check('CLI --json: JSON Schema файл есть', os.path.exists(schema_path))
        except Exception as exc:                 # noqa: BLE001
            check('CLI --json: валиден по JSON Schema', False, str(exc)[:160])

    # --- encrypted PDFs + password, searchable PDF + hOCR
    cli = os.path.join(_SKILL_DIR, 'vision_ocr.py')
    enc = os.path.join(outdir, 'encrypted.pdf')
    with fitz.open(paths['scan_pdf']) as _src:
        _src.save(enc, encryption=fitz.PDF_ENCRYPT_AES_256,
                  owner_pw='owner-secret', user_pw='user-secret')
    e_no = subprocess.run([sys.executable, cli, enc, '--timeout', '30', '--json'],
                          capture_output=True, text=True, timeout=90)
    try:
        e_no_j = json.loads(e_no.stdout)
        e_no_err = e_no_j[0].get('error', '')
    except Exception:                            # noqa: BLE001
        e_no_err = ''
    check('encrypted PDF без пароля: понятная ошибка и JSON',
          e_no.returncode == 1 and 'encrypted' in e_no_err.lower(),
          f'rc={e_no.returncode} {e_no_err[:100]}')
    e_ok = subprocess.run([sys.executable, cli, enc, '--password', 'user-secret',
                           '--timeout', '30', '--json'],
                          capture_output=True, text=True, timeout=120)
    try:
        e_ok_j = json.loads(e_ok.stdout)
        e_text = ' '.join(b.get('text', '') for pg in e_ok_j[0].get('pages', [])
                          for b in pg.get('blocks', []))
    except Exception:                            # noqa: BLE001
        e_ok_j, e_text = None, ''
    check('encrypted PDF с --password: текст распознан',
          e_ok.returncode == 0 and 'Всего к оплате' in e_text,
          f'rc={e_ok.returncode} text={e_text[:120]!r}')
    e_bad = subprocess.run([sys.executable, cli, enc, '--password', 'wrong',
                            '--timeout', '30', '--json'],
                           capture_output=True, text=True, timeout=90)
    check('encrypted PDF с неверным паролем: ошибка 1',
          e_bad.returncode == 1 and 'incorrect' in (e_bad.stdout + e_bad.stderr).lower(),
          (e_bad.stdout + e_bad.stderr)[:120])

    srch = os.path.join(outdir, 'searchable.pdf')
    hocr = os.path.join(outdir, 'searchable.hocr')
    sr = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                         '--searchable-pdf', srch, '--hocr', hocr, '--timeout', '0', '--json'],
                        capture_output=True, text=True, timeout=180)
    try:
        sr_j = json.loads(sr.stdout)
        sr_ok = sr.returncode == 0 and sr_j[0].get('searchable_pdf', {}).get('inserted_blocks', 0) > 0
    except Exception:                            # noqa: BLE001
        sr_j, sr_ok = None, False
    sr_text = ''
    if os.path.exists(srch):
        with fitz.open(srch) as _sd:
            sr_text = ' '.join(p.get_text('text') for p in _sd).replace('\u00a0', ' ')
    hocr_xml = False
    if os.path.exists(hocr):
        try:
            import xml.etree.ElementTree as _ET
            _ET.parse(hocr)
            hocr_xml = True
        except Exception:                        # noqa: BLE001
            hocr_xml = False
    check('searchable PDF: файл создан, текст извлекается, hOCR есть',
          sr_ok and 'Всего к оплате' in sr_text and os.path.exists(hocr)
          and 'ocrx_word' in open(hocr, encoding='utf-8').read() and hocr_xml,
          f'rc={sr.returncode} pdf={os.path.exists(srch)} xml={hocr_xml} text={sr_text[:100]!r} '
          f'err={(sr.stderr or "")[-120:]}')
    same = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                           '--searchable-pdf', paths['scan_pdf'], '--timeout', '0'],
                          capture_output=True, text=True, timeout=60)
    check('searchable PDF: вывод не перезаписывает исходник',
          same.returncode == 1 and 'must differ' in same.stderr,
          (same.stderr or '')[-100:])

    # --- 8. CLI: батч не обрывается, ошибки видны, расширение не решает
    import shutil as _shutil
    broken = os.path.join(outdir, 'broken.pdf')
    with open(broken, 'wb') as fh:
        fh.write(b'not a pdf at all')
    fake_pdf = os.path.join(outdir, 'fake.pdf')
    _shutil.copyfile(paths['png'], fake_pdf)
    cli = os.path.join(_SKILL_DIR, 'vision_ocr.py')
    batch = subprocess.run([sys.executable, cli, paths['scan_pdf'], broken],
                           capture_output=True, text=True)
    check('CLI: битый файл не обрывает батч',
          batch.returncode == 1 and 'Всего к оплате' in batch.stdout
          and 'broken.pdf' in batch.stderr, (batch.stdout or '')[:80] + '|' + (batch.stderr or '')[:80])
    pages_out = subprocess.run([sys.executable, cli, paths['scan_pdf'], '--pages', '0'],
                               capture_output=True, text=True)
    check('CLI: --pages вне диапазона — ошибка, а не тишина',
          pages_out.returncode == 1 and 'selects no pages' in pages_out.stderr,
          pages_out.stderr.strip()[:100])
    fake = subprocess.run([sys.executable, cli, fake_pdf], capture_output=True, text=True)
    ver = subprocess.run([sys.executable, cli, '--version'],
                         capture_output=True, text=True, timeout=30)
    check('CLI: --version печатает версию', ver.returncode == 0
          and '1.10.1' in ver.stdout and 'Traceback' not in ver.stderr,
          (ver.stdout or ver.stderr).strip())
    tiny = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                           '--timeout', '0.001', '--json'],
                          capture_output=True, text=True, timeout=30)
    try:
        tiny_ok = bool(json.loads(tiny.stdout)[0].get('error'))
    except Exception:                        # noqa: BLE001
        tiny_ok = False
    check('CLI: watchdog убивает зависший воркер и отдаёт JSON-ошибку',
          tiny.returncode == 1 and tiny_ok and 'timed out' in tiny.stderr,
          f'rc={tiny.returncode} err={(tiny.stderr or "")[:120]}')
    check('CLI: PNG с именем .pdf распознаётся как картинка',
          fake.returncode == 0 and 'Всего к оплате' in fake.stdout,
          (fake.stdout or fake.stderr).strip()[:100])
    pg = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                         '--page-timeout', '30', '--json'],
                        capture_output=True, text=True, timeout=90)
    try:
        pg_j = json.loads(pg.stdout)
        pg_txt = ' '.join(b.get('text', '') for page in pg_j[0].get('pages', [])
                          for b in page.get('blocks', []))
    except Exception:                            # noqa: BLE001
        pg_j, pg_txt = None, ''
    check('CLI: --page-timeout 30 отрабатывает страницу', pg.returncode == 0
          and 'Всего к оплате' in pg_txt, f'rc={pg.returncode} text={pg_txt[:80]!r}')
    pg_fail = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                              '--page-timeout', '0.001', '--json'],
                             capture_output=True, text=True, timeout=60)
    try:
        pg_fail_j = json.loads(pg_fail.stdout)
        pg_err = any('timed out' in str(pg.get('error', '')) for pg in pg_fail_j[0].get('pages', []))
    except Exception:                            # noqa: BLE001
        pg_err = False
    check('CLI: --page-timeout 0.001 → ошибка страницы в JSON', pg_fail.returncode == 1 and pg_err,
          f'rc={pg_fail.returncode} out={pg_fail.stdout[:120]!r}')

    # повреждённый (обрезанный) PDF: должен дать ошибку и валидный JSON
    trunc = os.path.join(outdir, 'trunc.pdf')
    with open(paths['scan_pdf'], 'rb') as fh:
        data = fh.read()
    with open(trunc, 'wb') as fh:
        fh.write(data[:max(200, len(data) // 2)])
    tr = subprocess.run([sys.executable, cli, trunc, '--json'],
                        capture_output=True, text=True, timeout=120)
    try:
        tj = json.loads(tr.stdout)
        tr_error = any('error' in p for p in tj[0].get('pages', []))
    except Exception:                        # noqa: BLE001
        tj, tr_error = None, False
    check('CLI: обрезанный PDF → JSON валиден, страница помечена error',
          tr.returncode == 1 and tj is not None and tr_error,
          f'rc={tr.returncode} out={tr.stdout[:100]!r} err={tr.stderr[:80]!r}')
    for tool in ('table_columns.py', 'vision_tables.py'):
        p0 = subprocess.run([sys.executable, os.path.join(_HERE, tool),
                             paths['scan_pdf'], '--page', '0'],
                            capture_output=True, text=True, timeout=60)
        check(f'{tool}: --page 0 отклонён без traceback',
              p0.returncode != 0 and '1-based' in p0.stderr
              and 'Traceback' not in p0.stderr,
              (p0.stderr or '')[-120:])
    pneg = subprocess.run([sys.executable, cli, paths['scan_pdf'],
                           '--pages', '-1'],
                          capture_output=True, text=True, timeout=60)
    check('CLI: --pages -1 отклонён', pneg.returncode != 0
          and 'bad --pages' in pneg.stderr, (pneg.stderr or '')[:100])

    # --- 9. матричная таблица: столбцы и строка ИТОГО по координатам
    import make_test_scan as _mts
    font = _mts._font()
    mt = fitz.open()
    page = mt.new_page(width=700, height=400)
    page.insert_font(fontname='F1', fontfile=font)
    page.insert_text((30, 30), 'Таблица 2. Сведения о расходах', fontname='F1', fontsize=12)
    heads = [('Всего', 300), ('АО «Альфа»', 380), ('ООО «Бета»', 470),
             ('ООО «Гамма»', 560), ('ИТОГО', 640)]
    for text, x in heads:
        page.insert_text((x, 60), text, fontname='F1', fontsize=9)
    rows = [('1.', 'Оплата труда', '0,00', '0,00', '0,00', '0,00'),
            ('2.', 'Материально-техническая', '3 500,00', '1 000,00', '2 000,00', '500,00'),
            ('ИТОГО', '', '3 500,00', '1 000,00', '2 000,00', '500,00')]
    for i, (num, name, total, a, b, c) in enumerate(rows):
        y = 100 + i * 40
        page.insert_text((30, y), num, fontname='F1', fontsize=9)
        page.insert_text((60, y), name, fontname='F1', fontsize=9)
        for x, v in ((300, total), (380, a), (470, b), (560, c), (640, total)):
            page.insert_text((x, y), v, fontname='F1', fontsize=9)
    mt_png = os.path.join(outdir, 'matrix.png')
    mt.load_page(0).get_pixmap(dpi=200, alpha=False).save(mt_png)
    mt_scan = fitz.open()
    page = mt_scan.new_page(width=700, height=400)
    page.insert_image(page.rect, filename=mt_png)
    mt_scan.save(os.path.join(outdir, 'matrix.pdf'))
    mt_scan.close()
    mt.close()

    # анализ — отдельным процессом: в одном процессе после десятков
    # PDF→PNG→CGImage циклов Vision начинает «висеть»
    tc = subprocess.run([sys.executable, os.path.join(_HERE, 'table_columns.py'),
                         os.path.join(outdir, 'matrix.pdf'), '--page', '1', '--json'],
                        capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(tc.stdout)
    except Exception as exc:                     # noqa: BLE001
        data = {}
        check('table_columns: JSON разбирается', False, f'{exc}: {tc.stderr[:80]}')
    if data:
        check('table_columns: JSON разбирается', True)
        tot = [r for r in data['rows'] if r['sum_ok']]
        check('table_columns: находит строку ИТОГО по сумме', bool(tot),
              str([r['cells'] for r in tot])[:160])
        cells = [c for c in (tot[0]['cells'] if tot else []) if c]
        check('table_columns: суммы строки ИТОГО на месте',
              '1 000,00' in cells and '2 000,00' in cells and '500,00' in cells,
              str(cells)[:160])
        check('table_columns: ориентация определена',
              data['deg'] in (0, 90, 180, 270), str(data.get('deg')))
        heads = ' '.join(c['header'] for c in data['columns'])
        check('table_columns: названия колонок взяты из шапки',
              'Альфа' in heads and 'Бета' in heads and 'Гамма' in heads
              and 'ИТОГО' in heads, heads)

        # та же таблица, перевёрнутая на 180°: ориентация и шапка определяются
        # без подсказки (раньше переворот ловился только по зашитым словам)
        flip_png = os.path.join(outdir, 'matrix180.png')
        from PIL import Image as _Im
        _Im.open(mt_png).rotate(180).save(flip_png)
        flip = fitz.open()
        page = flip.new_page(width=700, height=400)
        page.insert_image(page.rect, filename=flip_png)
        flip_pdf = os.path.join(outdir, 'matrix180.pdf')
        flip.save(flip_pdf)
        flip.close()
        tf = subprocess.run([sys.executable, os.path.join(_HERE, 'table_columns.py'),
                             flip_pdf, '--page', '1', '--json'],
                            capture_output=True, text=True, timeout=120)
        try:
            fdata = json.loads(tf.stdout)
        except Exception:                        # noqa: BLE001
            fdata = {}
        fheads = ' '.join(c['header'] for c in fdata.get('columns', []))
        check('table_columns: перевёрнутая на 180° — deg=180 и шапка на месте',
              fdata.get('deg') == 180
              and 'Альфа' in fheads and 'ИТОГО' in fheads
              and any(r['sum_ok'] for r in fdata.get('rows', [])),
              f"deg={fdata.get('deg')} heads={fheads!r} stderr={tf.stderr[:80]}")

        # та же таблица, заваленная на 1.2°: наклон измеряется по проекции
        # изображения и страница разворачивается перед OCR
        skew_png = os.path.join(outdir, 'matrix_skew.png')
        _Im.open(mt_png).rotate(1.2, expand=True,
                                fillcolor=(255, 255, 255)).save(skew_png)
        sk = fitz.open()
        page = sk.new_page(width=720, height=460)
        page.insert_image(page.rect, filename=skew_png)
        skew_pdf = os.path.join(outdir, 'matrix_skew.pdf')
        sk.save(skew_pdf)
        sk.close()
        ts = subprocess.run([sys.executable, os.path.join(_HERE, 'table_columns.py'),
                             skew_pdf, '--page', '1', '--json'],
                            capture_output=True, text=True, timeout=180)
        try:
            sdata = json.loads(ts.stdout)
        except Exception:                        # noqa: BLE001
            sdata = {}
        sheads = ' '.join(c['header'] for c in sdata.get('columns', []))
        check('table_columns: наклон 1.2° развёрнут, столбцы и ИТОГО на месте',
              sdata.get('derotated') is True
              and len(sdata.get('columns', [])) == 5
              and 'Альфа' in sheads and 'ИТОГО' in sheads
              and any(r['sum_ok'] for r in sdata.get('rows', [])),
              f"derot={sdata.get('derotated')} heads={sheads!r} "
              f"cols={len(sdata.get('columns', []))} stderr={ts.stderr[:80]}")

        # структурные таблицы через Swift Vision API (macOS 26+), с откатом
        tv = subprocess.run([sys.executable, os.path.join(_HERE, 'vision_tables.py'),
                             os.path.join(outdir, 'matrix.pdf'), '--page', '1',
                             '--json'], capture_output=True, text=True, timeout=300)
        try:
            vdata = json.loads(tv.stdout)
        except Exception:                        # noqa: BLE001
            vdata = {}
        vt = vdata.get('tables', [])
        vtext = ' '.join(' '.join(c.get('text', '') for c in r)
                         for t in vt for r in t.get('rows', []))
        check('vision_tables: таблица 4×7 с шапкой и ИТОГО (swift или columns)',
              bool(vt) and vdata.get('engine') in ('swift', 'columns')
              and 'Альфа' in vtext and '3 500,00' in vtext and 'ИТОГО' in vtext,
              f"engine={vdata.get('engine')} tables={len(vt)} "
              f"stderr={tv.stderr.strip()[-80:]}")
        check('vision_tables: поле text — строка (единый контракт движков)',
              isinstance(vdata.get('text'), str), type(vdata.get('text')).__name__)
        vbad = subprocess.run([sys.executable, os.path.join(_HERE, 'vision_tables.py'),
                               os.path.join(outdir, 'matrix.pdf'), '--page', '99', '--json'],
                              capture_output=True, text=True, timeout=60)
        check('vision_tables: --page вне диапазона — ошибка, не пустая таблица',
              vbad.returncode != 0 and 'does not exist' in vbad.stderr
              and 'Traceback' not in vbad.stderr,
              (vbad.stderr or '')[-100:])

        # экспорт CSV/XLSX и арифметическая проверка
        import openpyxl
        xlsx_path = os.path.join(outdir, 'matrix_tables.xlsx')
        csv_path = os.path.join(outdir, 'matrix_tables.csv')
        ex = subprocess.run([sys.executable, os.path.join(_HERE, 'vision_tables.py'),
                             os.path.join(outdir, 'matrix.pdf'), '--page', '1',
                             '--xlsx', xlsx_path, '--csv', csv_path,
                             '--check-arithmetic', '--json'],
                            capture_output=True, text=True, timeout=300)
        try:
            exd = json.loads(ex.stdout)
        except Exception:                         # noqa: BLE001
            exd = {}
        check('vision_tables: XLSX/CSV экспорт и блок arithmetic',
              ex.returncode == 0 and os.path.exists(xlsx_path) and os.path.exists(csv_path)
              and 'arithmetic' in exd and 'ok' in exd['arithmetic'],
              f'rc={ex.returncode} err={(ex.stderr or "")[-120:]}')
        try:
            wb = openpyxl.load_workbook(xlsx_path)
            xok = len(wb.sheetnames) >= 1 and wb[wb.sheetnames[0]].max_row >= 3
        except Exception:                         # noqa: BLE001
            xok = False
        check('vision_tables: XLSX читается, строки на месте', xok)

        import check_arithmetic
        good_txt = 'Итого 511 730,59\nСумма НДС 22% 112 580,73\nВсего с учетом НДС 624 311,32'
        bad_txt = 'Итого 511 730,59\nСумма НДС 22% 100 000,00\nВсего с учетом НДС 611 730,59'
        check('check_arithmetic: НДС/итог верно — ok', check_arithmetic.check_text(good_txt)['ok'])
        check('check_arithmetic: неверный НДС — расхождение',
              not check_arithmetic.check_text(bad_txt)['ok'])
        vat20 = 'Итого 100,00\nСумма НДС 20% 20,00\nВсего с учетом НДС 120,00'
        check('check_arithmetic: НДС 20% = 20,00 не путается с ставкой',
              check_arithmetic.check_text(vat20)['ok']
              and check_arithmetic.check_text(vat20)['checks'] == 2,
              str(check_arithmetic.check_text(vat20)))
        nested_tab = [{'rows': [[{'text': 'A'}, {'text': '10,00'}],
                                [{'text': 'B'}, {'text': '20,00'}],
                                [{'text': 'Итого'}, {'text': '30,00'}],
                                [{'text': 'C'}, {'text': '5,00'}],
                                [{'text': 'ИТОГО'}, {'text': '35,00'}]]}]
        check('check_arithmetic: промежуточное Итого не удваивает сумму',
              check_arithmetic.check_tables(nested_tab)['ok'],
              str(check_arithmetic.check_tables(nested_tab)))
        bad_tab = [{'rows': [[{'text': 'A'}, {'text': '10,00'}],
                             [{'text': 'B'}, {'text': '20,00'}],
                             [{'text': 'ИТОГО'}, {'text': '35,00'}]]}]
        check('check_arithmetic: сумма строк != Итого — расхождение',
              not check_arithmetic.check_tables(bad_tab)['ok'])

        import eval_tables
        ev = eval_tables.evaluate([[['a', 'b'], ['c', 'd']]],
                                  [[['a', 'b'], ['c', 'x']]])
        check('eval_tables: row/cell F1 считаются',
              abs(ev['rows']['f1'] - 0.5) < 1e-6 and abs(ev['cells']['f1'] - 0.75) < 1e-6,
              str(ev))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--keep', action='store_true',
                    help='keep the generated fixtures and print the path')
    ap.add_argument('--phase', choices=['main', 'cli'], default='main',
                    help=argparse.SUPPRESS)
    ap.add_argument('--outdir', default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.phase == 'cli':
        outdir = args.outdir or tempfile.mkdtemp(prefix='ocr_selftest_cli_')
        paths = build_fixtures(outdir)
        run_cli_checks(paths, outdir)
        if not args.outdir:
            shutil.rmtree(outdir, ignore_errors=True)
        return 1 if FAILED else 0

    outdir = args.outdir or tempfile.mkdtemp(prefix='ocr_selftest_')
    paths = build_fixtures(outdir)

    # CLI-проверки — в отдельном процессе ДО любого своего вызова Vision
    # (иначе дочерний CLI рискует попасть в кросс-процессный дедлок Vision).
    try:
        cli_phase = subprocess.run(
            [sys.executable, os.path.abspath(__file__), '--phase', 'cli',
             '--outdir', outdir],
            capture_output=True, text=True, timeout=900)
        c_out = cli_phase.stdout or ''
        c_err = cli_phase.stderr or ''
        c_rc = cli_phase.returncode
    except subprocess.TimeoutExpired:
        c_out, c_err, c_rc = '', 'timeout 900s', -1
    if c_out:
        sys.stdout.write(c_out)
        sys.stdout.flush()
    for line in c_out.splitlines():
        if line.startswith('FAIL  '):
            FAILED.append(line[6:].split(' — ')[0].strip())
    if c_rc != 0 and not any(ln.startswith('FAIL  ') for ln in c_out.splitlines()):
        FAILED.append(f'CLI-фаза не завершилась (код {c_rc}): {c_err[-120:]}')
    font = mts._font()

    # --- 1. текстовый слой: страница с настоящим текстом не идёт в Vision
    pages = vision_ocr.ocr_pdf_pages(paths['text_pdf'])
    check('текстовый PDF читается слоем', pages[0][1] == 'text', str(pages[0][1]))
    check('текстовый PDF содержит текст', 'Всего к оплате' in pages[0][2])
    check('текстовый слой без NBSP', '\u00a0' not in pages[0][2])

    # --- 2. скан: OCR и порядок чтения (клетки строки склеены табом)
    text = vision_ocr.ocr_pdf(paths['scan_pdf'])
    check('скан распознан',
          re.search(r'Всего к оплате\t.*6\s?200,00.*7\s?233,33', text) is not None,
          text.replace('\n', ' / ')[:160])
    check('порядок строк сверху вниз',
          text.find('Всего к оплате') < text.find('Итого по смете'),
          text.replace('\n', ' / ')[:160])
    check('скан помечен как OCR-страница',
          vision_ocr.ocr_pdf_pages(paths['scan_pdf'])[0][1] == 'blocks')

    # --- 3. невидимый текстовый слой не отменяет OCR
    wm_pages = vision_ocr.ocr_pdf_pages(paths['wm_pdf'])
    check('страница со «штампом» уходит в OCR', wm_pages[0][1] == 'blocks',
          f"kind={wm_pages[0][1]}")
    check('штамп не подменяет содержимое',
          'Всего к оплате' in vision_ocr.ocr_pdf(paths['wm_pdf']))

    # --- 4. force_ocr и --pages
    check('force_ocr игнорирует текстовый слой',
          vision_ocr.ocr_pdf_pages(paths['text_pdf'], force_ocr=True)[0][1] == 'blocks')
    check('_parse_pages: 2,4-5 из 6', vision_ocr._parse_pages('2,4-5', 6) == {2, 4, 5})
    check('_parse_pages: клип по границам', vision_ocr._parse_pages('0-2,99', 6) == {1, 2})
    check('_parse_pages: пустая строка = все страницы',
          vision_ocr._parse_pages('', 4) == {1, 2, 3, 4})
    try:
        vision_ocr._parse_pages('5-2,a', 10)
        bad_spec = False
    except ValueError:
        bad_spec = True
    check('_parse_pages: мусор → ValueError', bad_spec)
    try:
        vision_ocr._parse_pages('-1', 5)
        neg_spec = False
    except ValueError:
        neg_spec = True
    check('_parse_pages: отрицательный аргумент → ValueError', neg_spec)
    check('_parse_pages: iterable of ints', vision_ocr._parse_pages([1, 3], 5) == {1, 3})
    try:
        vision_ocr.vision_page(paths['scan_pdf'], 9)
        oob = False
    except Exception as e:  # noqa: BLE001
        oob = 'does not exist' in str(e)
    check('страница за границей → понятная ошибка', oob)

    # --- 5. crop_ocr: регистр, отсутствие совпадений, строка целиком, retry
    hits = vision_ocr.crop_ocr(paths['scan_pdf'], 0, 'всего к оплате')
    check('crop_ocr не зависит от регистра', bool(hits), str(hits)[:120])
    check('crop_ocr: пустой результат на мусоре',
          vision_ocr.crop_ocr(paths['scan_pdf'], 0, 'нет такой строки') == [])
    row_hits = vision_ocr.crop_ocr(paths['scan_pdf'], 0, 'Итого по смете', row=True)
    check('crop_ocr(row=True) читает строку целиком',
          bool(row_hits) and any('137' in line for line in row_hits[0][1]),
          str(row_hits)[:160])
    dense_hits = vision_ocr.crop_ocr(paths['dense_pdf'], 0, 'Строка 5')
    check('crop_ocr находит мелкий текст (9 pt)', bool(dense_hits), str(dense_hits)[:120])

    # --- 5b. многопоточный режим: ни одна страница не «теряется»
    # (гонка инициализации Vision и пулы отдавали пустые страницы / SIGSEGV)
    for trial in range(2):
        many = vision_ocr.ocr_pdf_pages(paths['many_pdf'], workers=4)
        lost = [no for no, kind, payload in many if kind != 'blocks' or not payload]
        check(f'12 страниц в 4 потока, прогон {trial + 1}: пустых нет',
              len(many) == 12 and not lost, f'страниц {len(many)}, пустые {lost}')

    # --- 5c. страница «на боку»: текст читается, кроп не пустой
    side_text = vision_ocr.ocr_pdf(paths['sideways_pdf'])
    check('боковая страница: текст и порядок',
          side_text.count('\n') >= 3 and 'Всего к оплате' in side_text,
          side_text.replace('\n', ' / ')[:140])
    side_crop = vision_ocr.crop_ocr(paths['sideways_pdf'], 0, 'Всего к оплате', row=True)
    check('боковая страница: кроп строки не пустой',
          bool(side_crop) and bool(side_crop[0][1]), str(side_crop)[:120])

    # --- 5d. невидимый/белый текст не считается содержимым страницы
    hidden_pages = vision_ocr.ocr_pdf_pages(paths['hidden_pdf'])
    hidden_text = vision_ocr.ocr_pdf(paths['hidden_pdf'])
    check('opacity 0 / белый текст: страница уходит в OCR',
          hidden_pages[0][1] == 'blocks', hidden_pages[0][1])
    check('opacity 0 / белый текст: штамп не в выдаче',
          'Сформировано' not in hidden_text and 'Всего к оплате' in hidden_text,
          hidden_text.replace('\n', ' / ')[:140])

    # --- 5e. текстовая страница: порядок чтения как у OCR, клетки через таб
    layer_lines = vision_ocr.ocr_pdf(paths['layer_table_pdf']).splitlines()
    check('текстовый слой: строки сверху вниз',
          layer_lines[1:2] == ['--- page 1 ---'] or
          layer_lines.index('Наименование\tСумма') < layer_lines.index('Итого\t137 503,38'),
          ' / '.join(layer_lines[:5]))
    check('текстовый слой: клетки склеены табом',
          any('\t' in line for line in layer_lines), ' / '.join(layer_lines[:5]))

    # --- 5f. fallback-рендер (Quartz не читает страницу) не даёт пустую страницу
    fb_img = vision_ocr._pdf_page_cgimage_fitz(paths['scan_pdf'], 0, 150)
    check('fallback-рендер читается Vision', len(vision_ocr.vision_blocks(fb_img)) > 0)

    # --- 6. vision_blocks: геометрия и уверенность
    blocks = vision_ocr.vision_blocks(vision_ocr.pdf_page_cgimage(paths['scan_pdf'], 0, 150))
    ok_box = all(0.0 <= b['x'] <= 1.0 and 0.0 <= b['y'] <= 1.0
                 and b['w'] > 0 and b['h'] > 0 for b in blocks)
    check('vision_blocks: bbox в 0..1', ok_box and bool(blocks))
    check('vision_blocks: confidence присутствует',
          all(0.0 <= b['confidence'] <= 1.0 for b in blocks))

    # --- 10. нормализация чисел и контрольные суммы реквизитов
    check('normalize: 746 703.08 → 746 703,08, даты не тронуты',
          vision_ocr.fix_decimal_commas('746 703.08 и 01.02.2024')
          == '746 703,08 и 01.02.2024')
    check('normalize: № и NBSP', vision_ocr.normalize_ocr_text('Nº\u00a05') == '№ 5')
    check('fix_number_token: З 500,00 → 3500,00',
          vision_ocr.fix_number_token('З 500,00') == '3500,00'
          and vision_ocr.fix_number_token('слово') is None)
    check('ИНН: 7707083893 верный, 7707083894 нет',
          vision_ocr.check_inn('7707083893') is True
          and vision_ocr.check_inn('7707083894') is False)
    check('ИНН 12 цифр: 500100732259 верный, ...250 нет',
          vision_ocr.check_inn('500100732259') is True
          and vision_ocr.check_inn('500100732250') is False)
    check('fix_decimal_commas: версии/пункты не тронуты',
          vision_ocr.fix_decimal_commas('версия 1.10, п. 3.10, раздел 12.05') ==
          'версия 1.10, п. 3.10, раздел 12.05')
    check('fix_decimal_commas: табличные ячейки 0.00/7.50 и крупные суммы',
          vision_ocr.fix_decimal_commas('0,00\t7.50\t330319.97\t28.08.2026\t20.26 г.') ==
          '0,00\t7,50\t330319,97\t28.08.2026\t20.26 г.')
    check('fix_decimal_commas: нулевая ячейка без таба',
          vision_ocr.fix_decimal_commas('0.00 ₽ и 0.005') == '0,00 ₽ и 0.005')
    check('fix_company_prefixes: 0O0/0О0/0ОO → ООО, суммы не тронуты',
          vision_ocr.fix_company_prefixes('0O0 «KHC» 0О0 «ГК» 0ОO «MTC» 8 000 000,00 000 «ГК»')
          == 'ООО «KHC» ООО «ГК» ООО «MTC» 8 000 000,00 000 «ГК»')
    check('normalize_ocr_text чинит префикс ООО',
          'ООО «ГК»' in vision_ocr.normalize_ocr_text('0О0 «ГК» 746 703.08'))
    check('ОГРН/СНИЛС контрольные суммы',
          vision_ocr.check_ogrn('1027700132195') is True
          and vision_ocr.check_ogrn('1027700132196') is False
          and vision_ocr.check_snils('112-233-445 95') is True
          and vision_ocr.check_snils('112-233-445 96') is False)

    # repair_requisites: верный ИНН распознан как ok, неверный — как ошибка
    form = fitz.open()
    page = form.new_page(width=595, height=300)
    page.insert_font(fontname='F1', fontfile=font)
    page.insert_text((40, 60), 'ИНН 7707083893', fontname='F1', fontsize=12)
    page.insert_text((40, 100), 'ИНН 7707083894', fontname='F1', fontsize=12)
    form_pdf = os.path.join(outdir, 'form_inn.pdf')
    form.save(form_pdf)
    form.close()
    rep = vision_ocr.repair_requisites(form_pdf, 0, dpi=250)
    kinds = [(r['kind'], r['original'], r['ok'], r['fixed']) for r in rep]
    check('repair_requisites: верный ИНН ok, неверный помечен',
          any(k == 'ИНН' and '7707083893' in o and ok for k, o, ok, _ in kinds)
          and any(k == 'ИНН' and '7707083894' in o and not ok for k, o, ok, _ in kinds),
          str(kinds)[:200])

    # --- 11. страница с /Rotate 270 (портретный скан с повёрнутой таблицей):
    # Quartz игнорирует /Rotate; раньше страница уходила в ocr_upright и
    # разворачивалась «не туда», тонкие нули превращались в 00°0.
    land = fitz.open()
    lp = land.new_page(width=700, height=400)
    lp.insert_font(fontname='F1', fontfile=font)
    lp.insert_text((30, 40), 'Таблица 2. Сведения о расходах', fontname='F1', fontsize=12)
    for i, row in enumerate(['1. Оплата труда', '2. Материально-техническая',
                             '4. Материальная поддержка']):
        lp.insert_text((30, 100 + i * 50), row, fontname='F1', fontsize=10)
        for j, val in enumerate(['1 791 314,56', '264 000,00', '72 000,00',
                                 '0,00', '0,00']):
            lp.insert_text((300 + j * 70, 100 + i * 50), val, fontname='F1', fontsize=10)
    land_png = os.path.join(outdir, 'land.png')
    land.load_page(0).get_pixmap(dpi=200, alpha=False).save(land_png)
    land.close()
    rot = fitz.open()
    rp = rot.new_page(width=400, height=700)
    rp.insert_image(rp.rect, filename=land_png, rotate=270)
    rp.set_rotation(270)
    rot_pdf = os.path.join(outdir, 'rot270.pdf')
    rot.save(rot_pdf)
    rot.close()
    rblocks = vision_ocr.page_blocks(rot_pdf, 0, dpi=250)
    rtext = '\n'.join(vision_ocr.reading_order(rblocks))
    check('/Rotate 270: page_blocks читает ориентацию верно, суммы без 00°0',
          not vision_ocr.looks_rotated(rblocks)
          and rtext.lstrip().startswith('Таблица 2')
          and '1 791 314,56' in rtext and '264 000,00' in rtext
          and '00°0' not in rtext,
          rtext[:120].replace('\n', ' / '))
    rcrop = vision_ocr.crop_ocr(rot_pdf, 0, '1 791 314')
    check('/Rotate 270: crop_ocr возвращает непустую строку',
          bool(rcrop) and any('1 791 314,56' in line
                              for _, lines in rcrop for line in lines),
          str(rcrop)[:160])

    # --- 11b. склейка разорванных сумм по геометрии (reading_order)
    def _blk(text, x, y, w, h):
        return {'text': text, 'confidence': 1.0, 'x': x, 'y': y, 'w': w, 'h': h}
    m1 = vision_ocr._merge_split_amount_blocks([
        _blk('Итого', 0.21, 0.708, 0.05, 0.020),
        _blk('228', 0.276, 0.708, 0.0214, 0.020),
        _blk('1797', 0.2974, 0.708, 0.0285, 0.020),
        _blk(',32', 0.3262, 0.708, 0.0178, 0.020)])
    mtext1 = [b['text'] for b in m1]
    check('склейка сумм: спаны 228/1797/,32 → 2 281 797,32',
          '2 281 797,32' in mtext1, repr(mtext1))
    m2 = vision_ocr._merge_split_amount_blocks([
        _blk('6 931', 0.847, 0.831, 0.032, 0.019),
        _blk('148,97', 0.847, 0.807, 0.039, 0.021)])
    check('склейка сумм: перенос 6 931 / 148,97 → 6 931 148,97',
          [b['text'] for b in m2] == ['6 931 148,97'],
          repr([b['text'] for b in m2]))
    m3 = vision_ocr._merge_split_amount_blocks([
        _blk('12', 0.10, 0.70, 0.020, 0.020),
        _blk('34', 0.15, 0.70, 0.020, 0.020),
        _blk(',00', 0.25, 0.70, 0.020, 0.020)])
    check('склейка сумм: разные ячейки 12 / 34 / ,00 не склеиваются',
          [b['text'] for b in m3] == ['12', '34', ',00'], repr([b['text'] for b in m3]))
    m4 = vision_ocr._merge_split_amount_blocks([
        _blk('30101810500000000653', 0.63, 0.735, 0.17, 0.012),
        _blk('40102810745370000024', 0.63, 0.715, 0.17, 0.012)])
    check('склейка сумм: отклонённая цепочка не теряет числовые блоки',
          [b['text'] for b in m4] == ['30101810500000000653', '40102810745370000024'],
          repr([b['text'] for b in m4]))
    m5 = vision_ocr._merge_split_amount_blocks([
        _blk('7 50', 0.93, 0.732, 0.016, 0.010),
        _blk('384,05', 0.93, 0.715, 0.016, 0.010)])
    check('склейка сумм: «7 50» + «384,05» из разных строк не склеиваются',
          [b['text'] for b in m5] == ['7 50', '384,05'], repr([b['text'] for b in m5]))
    skew_blocks = []
    for r, base in enumerate((0.20, 0.25, 0.30, 0.35)):
        for c in range(4):
            x = 0.10 + 0.25 * c
            skew_blocks.append(_blk(f'r{r}c{c}', x, base + 0.03 * (x + 0.04 - 0.5),
                                    0.08, 0.010))
    got_slope = vision_ocr._estimate_row_slope(skew_blocks)
    check('наклон строк (deskew): оценка ~0.03', abs(got_slope - 0.03) <= 0.006,
          got_slope)

    # --- 12. форматы изображений: png/jpg/webp/bmp/tiff/heic/ico, multi-page
    # TIFF и EXIF Orientation=6 (фото с телефона) через подсказку ориентации
    from PIL import Image as _PILImage
    pages_img = {}
    for key, txt in (('one', 'Договор поставки номер семнадцать'),
                     ('two', 'Приложение номер два к договору')):
        bd = fitz.open()
        bpage = bd.new_page(width=700, height=300)
        bpage.insert_font(fontname='F1', fontfile=font)
        bpage.insert_text((40, 90), txt, fontname='F1', fontsize=20)
        bpage.insert_text((40, 150), 'Сумма 1 234 567,89 руб', fontname='F1', fontsize=16)
        png = os.path.join(outdir, f'img_{key}.png')
        bd.load_page(0).get_pixmap(dpi=200, alpha=False).save(png)
        bd.close()
        pages_img[key] = png
    im_one = _PILImage.open(pages_img['one']).convert('RGB')
    im_two = _PILImage.open(pages_img['two']).convert('RGB')
    img_dir = os.path.join(outdir, 'imgfmt')
    os.makedirs(img_dir, exist_ok=True)
    im_one.save(os.path.join(img_dir, 'a.png'))
    im_one.save(os.path.join(img_dir, 'a.jpg'), quality=92)
    im_one.save(os.path.join(img_dir, 'a.bmp'))
    im_one.save(os.path.join(img_dir, 'a.tif'))
    try:
        im_one.save(os.path.join(img_dir, 'a.webp'))
    except Exception as exc:                 # noqa: BLE001
        print(f'SKIP  изображение a.webp: Pillow не умеет webp ({exc})')
    im_one.save(os.path.join(img_dir, 'multi.tiff'), save_all=True,
                append_images=[im_two])
    im_one.resize((256, 128)).save(os.path.join(img_dir, 'a.ico'),
                                   sizes=[(16, 16), (256, 128)])
    try:
        subprocess.run(['sips', '-s', 'format', 'heic', pages_img['one'],
                        '--out', os.path.join(img_dir, 'a.heic')],
                       capture_output=True, timeout=60)
    except Exception as exc:                 # noqa: BLE001
        print(f'SKIP  изображение a.heic: sips не сконвертировал ({exc})')
    exif = _PILImage.Exif()
    exif[0x0112] = 6
    im_one.rotate(-90, expand=True).save(os.path.join(img_dir, 'exif6.jpg'),
                                         exif=exif, quality=92)

    for name in ('a.png', 'a.jpg', 'a.bmp', 'a.tif', 'a.webp', 'a.heic'):
        p = os.path.join(img_dir, name)
        if not os.path.exists(p):
            continue
        try:
            txt = vision_ocr.ocr_image(p)
        except Exception as exc:                 # noqa: BLE001
            txt = f'ERR {exc}'
        check(f'изображение {name}: текст и сумма распознаны',
              'Договор поставки' in txt and '1 234 567,89' in txt,
              txt[:80].replace('\n', ' / '))
    ico_path = os.path.join(img_dir, 'a.ico')
    ico_blocks = vision_ocr.image_blocks(ico_path)
    ico_text = '\n'.join(b['text'] for b in ico_blocks).lower()
    check('ICO: берётся крупнейший кадр, текст читается',
          bool(ico_blocks) and 'договор поставки' in ico_text,
          str([b['text'][:30] for b in ico_blocks])[:90])
    multi_path = os.path.join(img_dir, 'multi.tiff')
    multi_txt = vision_ocr.ocr_image(multi_path)
    check('многостраничный TIFF: оба кадра и маркеры страниц',
          vision_ocr.image_frame_count(multi_path) == 2
          and '--- page 1 ---' in multi_txt and '--- page 2 ---' in multi_txt
          and 'Договор поставки' in multi_txt
          and 'Приложение номер два' in multi_txt,
          multi_txt[:120].replace('\n', ' / '))
    exif_txt = vision_ocr.ocr_image(os.path.join(img_dir, 'exif6.jpg'))
    check('EXIF Orientation=6 (повёрнутое фото): текст и сумма верно',
          'Договор поставки' in exif_txt and '1 234 567,89' in exif_txt,
          exif_txt[:100].replace('\n', ' / '))

    # --- 13. видео: кадры с шага every, два слайда, склейка повторов
    if not shutil.which('ffmpeg'):
        print('SKIP  видео: ffmpeg недоступен (источник mp4 не создать)')
    else:
        try:
            vid = os.path.join(outdir, 'lecture.mp4')
            subprocess.run(
                ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
                 '-loop', '1', '-t', '1.5', '-i', pages_img['one'],
                 '-loop', '1', '-t', '1.5', '-i', pages_img['two'],
                 '-filter_complex',
                 '[0:v][1:v]concat=n=2:v=1:a=0,fps=10,scale=1280:640,format=yuv420p',
                 '-c:v', 'libx264', '-preset', 'veryfast', vid],
                capture_output=True, timeout=180)
            vres = video_ocr.ocr_video(vid, every=0.5, engine='ffmpeg')
            shown = video_ocr.select_output(vres, dedupe=True)
            vtext = '\n'.join(r['text'] for r in shown)
            check('видео (ffmpeg): оба слайда с таймкодами, повторы склеены',
                  os.path.exists(vid)
                  and len(shown) == 2
                  and 'Договор поставки' in vtext and 'Приложение номер два' in vtext
                  and all('t' in r and 'time' in r for r in shown),
                  f'кадров {len(shown)}: {[r["t"] for r in shown]}')
            vres2 = video_ocr.ocr_video(vid, every=0.5, engine='avfoundation')
            vtext2 = '\n'.join(r['text'] for r in video_ocr.select_output(vres2))
            check('видео (AVFoundation, без ffmpeg): те же два слайда',
                  'Договор поставки' in vtext2
                  and 'Приложение номер два' in vtext2,
                  vtext2[:100].replace('\n', ' / '))
        except Exception as exc:                 # noqa: BLE001
            check('видео: извлечение кадров и OCR', False, str(exc)[:160])

    if args.keep:
        print(f'\nfixtures: {outdir}')
    else:
        shutil.rmtree(outdir, ignore_errors=True)

    print()
    if FAILED:
        print(f'ПРОВАЛЕНО {len(FAILED)}: ' + ', '.join(FAILED))
        return 1
    print('все проверки пройдены')
    return 0


def _run_watched():
    """Re-exec the suite under a parent timeout so a Vision deadlock cannot hang CI.

    The library phase runs Vision in-process; if VNRecognizeTextRequest deadlocks
    the child is killed after VISION_SELFTEST_TIMEOUT (default 180 s) and the
    parent exits 124. Set VISION_SELFTEST_TIMEOUT=0 to disable the wrapper.
    """
    if os.environ.get('VISION_SELFTEST_CHILD') == '1':
        return main()
    try:
        timeout = float(os.environ.get('VISION_SELFTEST_TIMEOUT', '180'))
    except ValueError:
        timeout = 180.0
    if timeout <= 0:
        return main()
    env = dict(os.environ, VISION_SELFTEST_CHILD='1')
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), *sys.argv[1:]],
            env=env, timeout=timeout)
        return proc.returncode
    except subprocess.TimeoutExpired:
        print(f'\nFAIL  selftest: timed out after {timeout:g}s — possible Vision '
              f'deadlock; worker killed', file=sys.stderr)
        return 124


if __name__ == '__main__':
    sys.exit(_run_watched())
