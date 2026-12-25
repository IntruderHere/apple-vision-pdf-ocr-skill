#!/usr/bin/env python3
"""Разбор матричной таблицы на скане: столбцы, шапка, строка ИТОГО.

Печатает для страницы: устойчивую ориентацию, столбцы с привязанными
названиями из шапки и строки, где сумма средних клеток равна крайним
(это строка ИТОГО/Всего).

Числа назначаются столбцам по x-координате, а не по порядку чтения Vision:
на повёрнутой странице порядок чтения даёт обратный порядок столбцов, причём
суммы при этом сходятся. Скан часто завален на 1–2° — угол измеряется по
проекционному профилю изображения (`estimate_skew`), страница разворачивается
и OCR-ится заново; для остаточного наклона координаты x дополнительно
исправляются сдвигом (`estimate_shear`).

    python3 table_columns.py report.pdf --page 3
    python3 table_columns.py report.pdf --page 3 --deg 90 --json
"""
import argparse
import collections
import json
import math
import os
import re
import sys

import fitz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import vision_ocr  # noqa: E402

AMOUNT_RE = re.compile(r'^-?\d+(\.\d{1,2})?$')
_CACHE_LIMIT = 16
_cache = collections.OrderedDict()


def _clean_amount(t):
    """One amount token → '1234.56'-style string or None.

    Cyrillic З/О misreads inside a number ('З 500,00') are repaired only when
    the whole token is numeric-like (`vision_ocr.fix_number_token`). Plain
    integers (row numbers, years) and short dot-pairs (`27.03` = date,
    `1.10` = version/clause) are rejected: they are not money cells and used
    to pollute column clustering.
    """
    raw = t.strip().replace('\u00a0', ' ')
    s = raw.replace(' ', '').replace(',', '.')
    if not AMOUNT_RE.fullmatch(s):
        fixed = vision_ocr.fix_number_token(s)
        if fixed is None:
            return None
        s = fixed.replace(',', '.')
        raw = fixed
    compact = s.lstrip('-')
    if ',' not in raw and '.' not in raw:
        # bare integer: reject years and short row numbers
        if len(compact) <= 3 or (len(compact) == 4 and 1900 <= int(compact) <= 2100):
            return None
    if ',' not in raw and '.' in raw:
        left, _, frac = compact.partition('.')
        if len(left) <= 2:            # 27.03, 1.5, 12.05 — dates/versions
            return None
    return s


def is_amount(t):
    return bool(AMOUNT_RE.fullmatch(_clean_amount(t) or ''))


def val(t):
    s = _clean_amount(t) or ''
    try:
        return float(s)
    except ValueError:
        return None


def blocks(pdf, pno, deg, dpi=250):
    key = (pdf, pno, deg, dpi)
    if key not in _cache:
        # page_blocks handles the page's own /Rotate without resampling and
        # applies `deg` as an extra CCW rotation on top of the display view
        _cache[key] = vision_ocr.page_blocks(pdf, pno, dpi, rotate=deg or 0)
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)
    else:
        _cache.move_to_end(key)
    return _cache[key]


def upright_deg(pdf, pno, dpi=250):
    """Ориентация, в которой длинные блоки широкие и заголовок у верхней кромки.

    Если страница уже горизонтальна (deg 0 даёт широкие текстовые блоки),
    остальные три OCR-прохода не делаются: перевёрнутая на 180° страница
    ловится `mirrored()` в `analyse()` по геометрии подписей строк.
    """
    def score(deg):
        bl = blocks(pdf, pno, deg, dpi)
        longs = [b for b in bl if len(b['text']) > 15 and not is_amount(b['text'])]
        if not longs:
            return None
        ratio = sum((b['w'] / b['h'] if b['h'] else 0) for b in longs) / len(longs)
        if ratio < 3:                      # текст «на боку» — не наш вариант
            return None
        titles = [b for b in bl if 'Таблица' in b['text'] or 'Продолжение' in b['text']]
        ytop = max((b['y'] + b['h'] / 2) for b in titles) if titles else 0.5
        return ratio + 5 * ytop

    s0 = score(0)
    if s0 is not None:
        return 0
    best = None
    for deg in (90, 180, 270):
        sc = score(deg)
        if sc is not None and (best is None or sc > best[1]):
            best = (deg, sc)
    return best[0] if best else 0


def mirrored(bl):
    """Страница перевёрнута на 180°: подписи строк уехали правее чисел.

    Признак общий для любых форм, без привязки к конкретным словам: на
    нормальной странице горизонтальные подписи строк (названия статей) стоят
    левее числовых столбцов, на перевёрнутой — правее их медианы. Подписи берём
    только из полосы самих строк (не шапку: названия колонок и так над числами)
    и только горизонтальные — вертикальные названия строк в этих формах и в
    нормальной ориентации стоят справа, переворот они не выдают.
    """
    amts = [b for b in bl if is_amount(b['text'])]
    if not amts:
        return False
    xs = sorted(b['x'] + b['w'] / 2 for b in amts)
    mid = xs[len(xs) // 2]
    ys = [b['y'] + b['h'] / 2 for b in amts]
    ylo, yhi = min(ys) - 0.03, max(ys) + 0.03
    labels = sorted(b['x'] + b['w'] / 2 for b in bl
                    if not is_amount(b['text']) and 2 < len(b['text']) <= 60
                    and b['w'] > 1.5 * b['h']
                    and ylo <= b['y'] + b['h'] / 2 <= yhi)
    if labels and labels[len(labels) // 2] > mid + 0.02:
        return True
    return False


def cluster(values, tol):
    out = []
    for v in sorted(values):
        if out and v - out[-1][-1] <= tol:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(c) / len(c) for c in out]


def cluster_intervals(intervals, gap_tol=0.004):
    """Merge overlapping/touching x-intervals into column ranges.

    Numeric cells in a column are left-, right- or centre-aligned, and their
    widths vary with the amount's magnitude; clustering by centre splits one
    column into several (observed 3 -> 5 on the fixture). Intervals overlap
    regardless of alignment, so they are merged by small horizontal gap.
    """
    out = []
    for x0, x1 in sorted(intervals):
        if out and x0 <= out[-1][1] + gap_tol:
            out[-1][1] = max(out[-1][1], x1)
        else:
            out.append([x0, x1])
    return out


def estimate_shear(pts, tol=0.010, span=0.10, step=0.002):
    """Наклон скана: x' = x + k*(y - 0.5). k подбирается по минимуму числа столбцов.

    pts — [(x, y)]. Возвращает k (0.0, если наклона нет).
    """
    if len(pts) < 8:
        return 0.0
    best = None  # (k, (n_cols, spread))
    k = -span
    while k <= span + 1e-9:
        xs = [x + k * (y - 0.5) for x, y in pts]
        cols = cluster(xs, tol)
        spread = sum((v - min(cols, key=lambda c: abs(c - v))) ** 2 for v in xs)
        score = (len(cols), round(spread, 6))
        if best is None or score < best[1]:
            best = (k, score)
        k += step
    return round(best[0], 4)


def estimate_skew(path, pno, deg=None, dpi=100, max_deg=5.0):
    """Угол наклона строк скана по проекционному профилю, градусы (CCW).

    Серый рендер 100 dpi → маска тёмных пикселей → для каждого угла дисперсия
    профиля по строкам (ровные строки текста дают резкие пики). Сначала шаг
    0.5°, затем уточнение 0.1°. Возвращает None, если нет numpy/PIL.
    """
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        return None
    with fitz.open(path) as doc:
        pix = doc.load_page(pno).get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    im = Image.fromarray(((arr < 128) * 255).astype(np.uint8))
    if deg:
        im = im.rotate(deg, resample=Image.BILINEAR, fillcolor=0)

    def score(angle):
        r = np.asarray(im.rotate(angle, resample=Image.BILINEAR, fillcolor=0))
        prof = r.sum(axis=1).astype(np.float64)
        if prof.max() <= 0:
            return 0.0
        return float(((prof - prof.mean()) ** 2).mean())

    best_a, best_s = 0.0, score(0.0)
    a = -max_deg
    while a <= max_deg + 1e-9:
        s = score(a)
        if s > best_s:
            best_a, best_s = a, s
        a += 0.5
    a = best_a - 0.5
    while a <= best_a + 0.5 + 1e-9:
        s = score(a)
        if s > best_s:
            best_a, best_s = a, s
        a += 0.1
    return round(best_a, 2)


def derotated_blocks(pdf, pno, deg, angle, dpi):
    """Повернуть рендер на измеренный наклон и пере-OCR-ить страницу.

    Один поворот на суммарный угол вместо трёх последовательных: каждый
    промежуточный `rotated_cgimage` ресемплит битмап и мылит цифры.
    """
    img0 = vision_ocr.pdf_page_cgimage(pdf, pno, dpi)
    page_rot = vision_ocr._path_rotation(pdf, pno)
    total = ((360 - page_rot) % 360 + int(deg or 0) + float(angle or 0)) % 360
    turned = img0 if abs(total) < 1e-6 else vision_ocr.rotated_cgimage(img0, total)
    if not turned:
        return None
    bl = vision_ocr.vision_blocks(turned)
    amts = [b for b in bl if is_amount(b['text'])]
    return bl if amts else None


def analyse(pdf, pno, deg=None, xtol=0.010, ytol=0.008, dpi=250):
    auto = deg is None
    deg = upright_deg(pdf, pno, dpi) if auto else deg
    bl = blocks(pdf, pno, deg, dpi)
    if auto and mirrored(bl):
        # автоповорот ошибся на 180°: текст читается, но столбцы идут справа налево
        deg = (deg + 180) % 360
        bl = blocks(pdf, pno, deg, dpi)
    amts = [b for b in bl if is_amount(b['text'])]
    if not amts:
        return {'page': pno + 1, 'deg': deg, 'columns': [], 'rows': [],
                'error': 'чисел не найдено'}
    derotated = False
    angle = estimate_skew(pdf, pno, deg)
    if angle is not None and abs(angle) >= 0.3:
        turned = derotated_blocks(pdf, pno, deg, angle, dpi)
        if turned:
            bl = turned
            amts = [b for b in bl if is_amount(b['text'])]
            derotated = True
    pts = [(a['x'] + a['w'] / 2, a['y'] + a['h'] / 2) for a in amts]
    k = estimate_shear(pts, tol=xtol)
    intervals = []
    for a in amts:
        yc = a['y'] + a['h'] / 2
        x0 = a['x'] + k * (yc - 0.5)
        intervals.append((x0, x0 + a['w']))
    ranges = cluster_intervals(intervals, gap_tol=max(0.003, 0.5 * ytol))
    centers = [(lo + hi) / 2.0 for lo, hi in ranges]

    def col_of(a):
        yc = a['y'] + a['h'] / 2
        x0 = a['x'] + k * (yc - 0.5)
        x1 = x0 + a['w']
        best_i, best_score = 0, -1.0
        for i, (lo, hi) in enumerate(ranges):
            ov = min(x1, hi) - max(x0, lo)
            if ov > best_score:
                best_i, best_score = i, ov
        if best_score > 0:
            return best_i
        return min(range(len(centers)), key=lambda i: abs(centers[i] - (x0 + x1) / 2))

    rows = {}
    for a in amts:
        rows.setdefault(round((a['y'] + a['h'] / 2) / ytol), []).append(a)
    keys = sorted(rows, reverse=True)

    # полоса таблицы в координатах y: pts — это (x, y), поэтому берём r[1],
    # а не r[0] (раньше в полосу попадал размах x, и фильтр был пустышкой).
    # Шапка лежит НАД числами (y больше), и часто не вплотную к первой строке,
    # поэтому вверх полоса шире (+0.18): две строки шапки и отступ от чисел.
    yvals = [y for _, y in pts]
    ymin, ymax = min(yvals), max(yvals)
    skip = ('Таблица', 'Продолжение', 'Сведения', 'Направление', 'Средства,',
            'из них', 'Приводятся', 'Учитываются')
    hdr = [(b['x'] + b['w'] / 2 + k * (b['y'] + b['h'] / 2 - 0.5),
            b['y'] + b['h'] / 2, b['text'].strip()) for b in bl
           if not is_amount(b['text']) and 2 < len(b['text']) <= 60
           and ymin - 0.03 <= b['y'] + b['h'] / 2 <= ymax + 0.18
           and not any(b['text'].startswith(w) for w in skip)]
    columns = []
    for i, c in enumerate(centers):
        near = sorted([h for h in hdr if abs(h[0] - c) < 0.05], key=lambda h: -h[1])
        columns.append({'i': i, 'x': round(c, 3),
                        'header': ' '.join(h[2] for h in near[:3])[:90]})

    out_rows = []
    for key in keys:
        items = sorted(rows[key], key=lambda a: a['x'])
        cells = [''] * len(centers)
        for a in items:
            cells[col_of(a)] = a['text']
        vals = [val(c) for c in cells if c]
        y = sum(a['y'] + a['h'] / 2 for a in items) / len(items)
        total_like = False
        if len(vals) >= 3 and vals[0]:
            if vals[0] == vals[-1]:          # форма с колонкой «ИТОГО» справа
                total_like = abs(sum(v for v in vals[1:-1] if v) - vals[0]) < 1
            else:                            # форма без «ИТОГО»: Всего = Σ партнёров
                total_like = abs(sum(v for v in vals[1:] if v) - vals[0]) < 1
        out_rows.append({'y': round(y, 3), 'cells': cells, 'sum_ok': total_like})
    return {'page': pno + 1, 'deg': deg, 'shear': k, 'derotated': derotated,
            'columns': columns, 'rows': out_rows}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('pdf')
    ap.add_argument('--page', type=int, required=True, help='номер страницы с 1')
    ap.add_argument('--deg', type=int, choices=[0, 90, 180, 270], default=None,
                    help='поворот рендера; по умолчанию определяется автоматически')
    ap.add_argument('--dpi', type=int, default=250)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--try-all', action='store_true',
                    help='перебрать 0/90/180/270 и показать строку ИТОГО в каждом')
    a = ap.parse_args()
    if a.page < 1:
        sys.exit(f'--page is 1-based: page 1 is the first page, got {a.page}')
    if a.dpi <= 0:
        sys.exit(f'--dpi must be > 0, got {a.dpi}')

    if a.try_all:
        for deg in (0, 90, 180, 270):
            r = analyse(a.pdf, a.page - 1, deg, dpi=a.dpi)
            amts = [b for b in blocks(a.pdf, a.page - 1, deg, a.dpi) if is_amount(b['text'])]
            clean = sum(1 for b in amts if ',' in b['text'] or '.' in b['text'])
            tot = [row for row in r['rows'] if row['sum_ok']]
            print(f"deg {deg:3d}: чисел {len(amts):3d}, с копейками {clean:3d}, "
                  f"строк-ИТОГО {len(tot)}")
            for row in tot[:2]:
                print('      ' + ' | '.join(c or '—' for c in row['cells']))
        return

    res = analyse(a.pdf, a.page - 1, a.deg, dpi=a.dpi)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return
    if res.get('error'):
        print(f"стр. {res['page']}: {res['error']}")
        return
    print(f"стр. {res['page']} (поворот {res['deg']}°, наклон {res.get('shear')}"
          f"{', развёрнуто' if res.get('derotated') else ''}), "
          f"столбцов: {len(res['columns'])}")
    for c in res['columns']:
        print(f"  c{c['i']} x={c['x']:.3f} :: {c['header']}")
    print('  --- строки (ИТОГО? = крайние равны сумме средних) ---')
    for r in res['rows']:
        mark = 'ИТОГО?' if r['sum_ok'] else '      '
        cells = ' | '.join(c or '—' for c in r['cells'])
        print(f"  y={r['y']:.2f} {mark} {cells}")


if __name__ == '__main__':
    main()
