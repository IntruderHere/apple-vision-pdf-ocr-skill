"""Reading order, geometry-aware amount gluing and table-row skew helpers."""

import re

from vision_text import fix_company_prefixes

def _same_line(a, b):
    """Vertical-overlap test: two blocks belong to the same visual line."""
    a1, a2 = a['y'], a['y'] + a['h']
    b1, b2 = b['y'], b['y'] + b['h']
    overlap = min(a2, b2) - max(a1, b1)
    return overlap > 0.5 * min(a['h'], b['h'])


def _same_column(a, b):
    """Horizontal-overlap test: two blocks belong to the same column."""
    a1, a2 = a['x'], a['x'] + a['w']
    b1, b2 = b['x'], b['x'] + b['w']
    overlap = min(a2, b2) - max(a1, b1)
    return overlap > 0.5 * min(a['w'], b['w'])


def _estimate_row_slope(blocks):
    """Estimate scan skew dy/dx from block centers so table rows group right.

    A 1-2° skew on a wide 13-column form shifts cell centers by a whole row
    height from left to right; fixed y-tolerance then mixes adjacent rows
    («Итого прямые затраты» + numbers of the next rows). We score candidate
    slopes by how many block pairs (|dx| >= 0.12) align horizontally after
    y' = y - m*(x-0.5); only a clear improvement over slope 0 is accepted.
    """
    if len(blocks) < 10:
        return 0.0
    if len(blocks) > 140:
        # bounded cost: dense pages with 500+ blocks -> <= ~10k pairs * 61
        step = max(1, len(blocks) // 140)
        blocks = blocks[::step][:140]
    hs = sorted(b['h'] for b in blocks)
    tol = max(0.003, 0.35 * hs[len(hs) // 2])
    pts = [(b['x'] + b['w'] / 2.0, b['y'] + b['h'] / 2.0) for b in blocks]
    pairs = []
    for i in range(len(pts)):
        xi, yi = pts[i]
        for j in range(i + 1, len(pts)):
            xj, yj = pts[j]
            dx = xj - xi
            if abs(dx) < 0.12:
                continue
            pairs.append((dx, yj - yi))
    if len(pairs) < 12:
        return 0.0

    def score(m):
        return sum(1 for dx, dy in pairs if abs(dy - m * dx) <= tol)

    base = score(0.0)
    best = (base, 0.0)
    for k in range(-30, 31):
        m = k * 0.002
        if m == 0.0:
            continue
        sc = score(m)
        if sc > best[0] or (sc == best[0] and abs(m) < abs(best[1])):
            best = (sc, m)
    if abs(best[1]) < 0.004 or best[0] - base < max(6, int(0.20 * base)):
        return 0.0
    return best[1]


def _deskew_blocks(blocks, slope):
    out = []
    for b in blocks:
        nb = dict(b)
        xc = b['x'] + b['w'] / 2.0
        nb['y'] = b['y'] - slope * (xc - 0.5)
        out.append(nb)
    return out


def looks_rotated(blocks):
    """True when most blocks are taller than wide — the page is sideways.

    Vision recognises rotated text but keeps bboxes in the unrotated image
    space, so line grouping by y would shred a sideways page into nonsense.
    """
    if not blocks:
        return False
    tall = sum(1 for b in blocks if b['h'] > 1.6 * b['w'])
    return tall / float(len(blocks)) > 0.6


_COMPLETE_AMOUNT_RE = re.compile(r'^\d{1,3}(?:[ \u00a0]\d{3})*[.,]\d{2}$')
_NUM_FRAG_RE = re.compile(r'^[\d \u00a0.,]+$')
_DEC_FRAG_RE = re.compile(r'^[.,]\d{2}$')
_INT_FRAG_RE = re.compile(r'^[\d \u00a0]+$')


def _fmt_amount(digits_sep):
    """'2281797,32' → '2 281 797,32'; None when not a valid money amount."""
    m = re.match(r'^(\d{1,12})([,.])(\d{2})$', digits_sep)
    if not m:
        return None
    whole, sep, frac = m.groups()
    if whole == '0':
        return None
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return ' '.join(groups) + sep + frac


def _digits_compact(t):
    return t.strip().replace(' ', '').replace('\u00a0', '')


def _has_digit(t):
    return any(ch.isdigit() for ch in t)


def _merge_split_amount_blocks(blocks):
    """Geometry-aware gluing of amounts torn by layout/OCR.

    Real forms: narrow cells wrap an amount onto adjacent lines (blocks
    «6 931» above «148,97», same x-column, tiny vertical gap), and PDF text
    layers emit separate spans inside one cell («228» «1797» «,32», tiny x-gap).
    Gluing is done on block geometry, never on bare `\t` text: two separate
    numeric cells are only merged when their boxes touch (gap <= 0.35 line
    height) and at least one fragment already carries a space grouping or a
    4+ digit group (impossible inside one 3-digit thousand group); vertical
    chains require same-column boxes with a line-size gap and a fragment that
    already carries a space grouping, and the result must be a valid amount.
    Complete amounts (`0,00`, `1 234,56`) are never absorbed into each other.
    """
    working = [dict(b) for b in blocks]

    # 1) within one visual line: tight x-gap spans/pieces of one number
    def hpass(items):
        # group lines the same way reading_order does
        lines = []
        for b in sorted(items, key=lambda b: (-(b['y'] + b['h'] / 2.0), b['x'])):
            for line in lines:
                if _same_line(line[0], b):
                    line.append(b)
                    break
            else:
                lines.append([b])
        out = []
        for line in lines:
            line.sort(key=lambda b: b['x'])
            i = 0
            while i < len(line):
                a = line[i]
                ta = a['text'].strip()
                if (_INT_FRAG_RE.fullmatch(ta or 'x')
                        and not _COMPLETE_AMOUNT_RE.fullmatch(ta)
                        and len(_digits_compact(ta)) >= 2
                        and _has_digit(ta) and i + 1 < len(line)):
                    parts = [ta]
                    x_end = a['x'] + a['w']
                    k = i + 1
                    merged = None
                    while k < len(line):
                        b = line[k]
                        gap = b['x'] - x_end
                        tol = max(0.003, 0.35 * min(a['h'], b['h']))
                        if gap > tol:
                            break
                        tb = b['text'].strip()
                        if _DEC_FRAG_RE.fullmatch(tb or 'x'):
                            combined = ''.join(_digits_compact(p) for p in parts) + tb
                            fmt = _fmt_amount(combined)
                            strong = any(' ' in p or '\u00a0' in p or
                                         len(_digits_compact(p)) >= 4 for p in parts)
                            if fmt and strong:
                                x0 = min(line[q]['x'] for q in range(i, k + 1))
                                x1 = max(line[q]['x'] + line[q]['w'] for q in range(i, k + 1))
                                ya = min(line[q]['y'] for q in range(i, k + 1))
                                yb = max(line[q]['y'] + line[q]['h'] for q in range(i, k + 1))
                                merged = {
                                    'text': fmt,
                                    'confidence': min(line[q]['confidence'] for q in range(i, k + 1)),
                                    'x': x0, 'y': ya, 'w': x1 - x0, 'h': yb - ya,
                                }
                            break
                        if (_INT_FRAG_RE.fullmatch(tb or 'x')
                                and not _COMPLETE_AMOUNT_RE.fullmatch(tb)
                                and _has_digit(tb)):
                            parts.append(tb)
                            x_end = b['x'] + b['w']
                            k += 1
                            continue
                        break
                    if merged is not None:
                        line[i:k + 1] = [merged]
                i += 1
            out.extend(line)
        return out

    working = hpass(working)

    # 2) across adjacent lines: wrapped amount inside one narrow column
    def vpass(items):
        items = sorted(items, key=lambda b: (-(b['y'] + b['h'] / 2.0), b['x']))
        used = [False] * len(items)
        out = []
        for i, a in enumerate(items):
            if used[i]:
                continue
            ta = a['text'].strip()
            groups = ta.replace('\u00a0', ' ').split()
            grouped_thousands = (len(groups) >= 2 and len(groups[-1]) == 3 and
                                 all(g.isdigit() for g in groups))
            can_start = (_INT_FRAG_RE.fullmatch(ta or 'x')
                         and not _COMPLETE_AMOUNT_RE.fullmatch(ta)
                         and _has_digit(ta)
                         and (grouped_thousands or len(_digits_compact(ta)) >= 4))
            if not can_start:
                out.append(a)
                continue
            chain = [i]
            combined = _digits_compact(ta)
            cur = a
            fmt = None
            j = i + 1
            while j < len(items) and j <= i + 4:
                if used[j]:
                    j += 1
                    continue
                b = items[j]
                # same column: significant x-interval overlap
                ov = min(cur['x'] + cur['w'], b['x'] + b['w']) - max(cur['x'], b['x'])
                if ov < 0.5 * min(cur['w'], b['w']):
                    j += 1
                    continue
                gap = cur['y'] - (b['y'] + b['h'])
                if gap < -0.006 or gap > max(0.008, 0.65 * min(cur['h'], b['h'])):
                    j += 1
                    continue
                tb = b['text'].strip()
                if not _NUM_FRAG_RE.fullmatch(tb or 'x') or not _has_digit(tb):
                    j += 1
                    continue
                if _COMPLETE_AMOUNT_RE.fullmatch(tb):
                    # wrapped total line ('148,97') may finish a split number;
                    # never absorb zero cells or another row's amounts
                    if tb.startswith('0') and tb.replace(' ', '').startswith('0,'):
                        j += 1
                        continue
                    fmt = _fmt_amount(combined + _digits_compact(tb))
                    if fmt:
                        chain.append(j)
                        break
                    j += 1
                    continue
                combined += _digits_compact(tb)
                chain.append(j)
                cur = b
                if re.search(r'[,.]\d{2}$', combined):
                    fmt = _fmt_amount(combined)
                    if fmt:
                        break
                j += 1
            if fmt and len(chain) > 1:
                for k in chain:
                    used[k] = True
                xs = [items[k]['x'] for k in chain]
                xe = [items[k]['x'] + items[k]['w'] for k in chain]
                out.append({
                    'text': fmt,
                    'confidence': min(items[k]['confidence'] for k in chain),
                    'x': min(xs), 'y': a['y'], 'w': max(xe) - min(xs), 'h': a['h'],
                })
            else:
                # tentative chain rejected: all its blocks must still be emitted
                out.append(a)
        return out

    return vpass(working)


def reading_order(blocks, sep='\t', _repair=True, _fix_company=True):
    """Group blocks into visual lines and join them with `sep`.

    Vision returns blocks in no useful order — column-major output of a table
    is the default. Upright text: lines top→bottom, cells left→right, joined
    with a tab. Sideways text (a photo rotated 90°): columns are the original
    lines, read left→right, each column bottom→top. Amount fragments split by
    PDF text spans or wrapped cells are glued by `_merge_split_amount_blocks`
    using block geometry; pass `_repair=False` for the raw grouping.
    """
    rotated = looks_rotated(blocks)
    if not rotated:
        slope = _estimate_row_slope(blocks)
        if slope:
            blocks = _deskew_blocks(blocks, slope)
    if _repair:
        blocks = _merge_split_amount_blocks(blocks)
    if rotated:
        columns = []
        for b in sorted(blocks, key=lambda b: (b['x'], b['y'])):
            for column in columns:
                if _same_column(column[0], b):
                    column.append(b)
                    break
            else:
                columns.append([b])
        out = []
        for column in columns:
            column.sort(key=lambda b: -b['y'])
            out.append(sep.join(b['text'] for b in column))
        if _fix_company:
            out = [fix_company_prefixes(x) for x in out]
        return out

    lines = []
    for b in sorted(blocks, key=lambda b: (-(b['y'] + b['h'] / 2.0), b['x'])):
        for line in lines:
            if _same_line(line[0], b):
                line.append(b)
                break
        else:
            lines.append([b])
    out = []
    for line in lines:
        line.sort(key=lambda b: b['x'])
        out.append(sep.join(b['text'] for b in line))
    if _fix_company:
        out = [fix_company_prefixes(x) for x in out]
    return out
