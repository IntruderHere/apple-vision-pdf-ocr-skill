"""Pure-text OCR normalization and Russian requisites checksum helpers.

No Quartz/Vision imports: safe to import anywhere (used by layout and tests).
"""

import re

_SPACE_VARIANTS = re.compile('[\u00a0\u2007\u2009\u202f]')

_COMPANY_PREFIX_RE = re.compile(r'(?<![\wА-Яа-яЁё])[0OОo]{3}(?![\wА-Яа-яЁё])')


def fix_company_prefixes(text):
    """`0O0`, `0О0`, `0ОO` → `ООО` (company prefix misread by OCR).

    Only standalone 3-char tokens mixing zero(s) with letter O/o/О are
    rewritten (at least one of each): pure `000` inside numbers/amounts
    (`8 000 000,00`) and normal codes stay untouched.
    """
    def repl(m):
        token = m.group(0)
        if '0' in token and any(ch in 'ОOо' for ch in token):
            return 'ООО'
        return token
    return _COMPANY_PREFIX_RE.sub(repl, text)


_DECIMAL_DOT_GROUPED = re.compile(
    r'(?<![\d.])(\d{1,3}(?:[ \u00a0]\d{3})+)\.(\d{2})(?![\d.])')
_DECIMAL_DOT_BARE = re.compile(
    r'(?<![\d.])(\d{3,})\.(\d{2})(?![\d.])')
_DOT_LABEL_BEFORE = re.compile(
    r'(?:^|[\s(])(?:п\.?|пункт|разд\.?|раздел|рис\.?|табл\.?|версия|вер\.?|'
    r'ГОСТ|ст\.?|№|вып\.?|прил\.?)\s*$', re.IGNORECASE)
_DOT_MONEY_CONTEXT = re.compile(r'(?:руб|₽|RUB|итого|всего|сумм)', re.IGNORECASE)
_TABLE_DECIMAL = re.compile(r'(?:(?<=^)|(?<=[\n\t|])|(?<= {2}))(\d{1,7})\.(\d{2})(?=\t|\n|$| {2}|\||₽|руб(?![а-яА-Я]))', re.MULTILINE)
_ZERO_DECIMAL = re.compile(r'(?<![\d.])0{1,2}\.00(?![\d.])')


def _fix_table_dots(text):
    """Table-cell decimals (`0.00`, `330319.97`, `1000000.00`) -> comma.

    Only cells bounded by tab/newline/pipe/double-space/currency/dash are
    touched; dates with a year (28.08.2026) and `20.26 г.` stay as dots.
    """
    return _TABLE_DECIMAL.sub(lambda m: f'{m.group(1)},{m.group(2)}', text)


_NO_RE = re.compile(r'(?<![A-Za-zА-Яа-яЁё])N\s*[ºoоO0](?![а-яёa-zА-ЯЁё])')
_CONFUSABLE = str.maketrans({'О': '0', 'о': '0', 'O': '0', 'o': '0',
                             'З': '3', 'з': '3', 'І': '1', 'I': '1', 'l': '1'})


def fix_decimal_commas(text):
    """'746 703.08' → '746 703,08'; versions/clauses/dates stay untouched.

    A dot decimal is rewritten when the number is space-grouped (money form,
    `1 234.56`) or has ≥3 integer digits and is not a clause/figure/version
    reference (`п. 3.10`, `версия 1.10`, `рис. 2.05`) and not a date. Bare
    `N.NN` with 1-2 integer digits is left alone: it is indistinguishable from
    a day.month date without context; pass explicit currency context only.
    """
    text = _DECIMAL_DOT_GROUPED.sub(r'\1,\2', text)

    def bare(m):
        start = m.start()
        before = text[max(0, start - 24):start]
        after = text[m.end():m.end() + 12]
        if _DOT_LABEL_BEFORE.search(before):
            return m.group(0)
        if _DOT_MONEY_CONTEXT.search(before + ' ' + after):
            return f'{m.group(1)},{m.group(2)}'
        return m.group(0)

    text = _DECIMAL_DOT_BARE.sub(bare, text)
    text = _fix_table_dots(text)
    return _ZERO_DECIMAL.sub(lambda m: m.group(0).replace('.', ','), text)


def normalize_ocr_text(text):
    """Numeric/requisite artifacts of Vision: NBSP, №, decimal dots.

    Applied by `--normalize`; do not rewrite the original digits otherwise.
    """
    text = _SPACE_VARIANTS.sub(' ', text.replace('\r\n', '\n').replace('\r', '\n'))
    text = fix_company_prefixes(text)
    text = _NO_RE.sub('№ ', text)
    text = re.sub(r'№ {2,}', '№ ', text)
    return fix_decimal_commas(text)


def fix_number_token(token):
    """Digits of a numeric token with О/З/I misreads: '17О1' → '1701'.

    Only tokens that already contain a digit and consist solely of digits and
    confusable glyphs (plus spaces, dashes, decimal separators) are rewritten;
    words are untouched. Returns None when the token is not numeric-like.
    """
    compact = re.sub(r'[\s\u00a0]', '', token)
    if not compact or not any(c.isdigit() for c in compact):
        return None
    allowed = set('0123456789ОоOoЗзІIl-.,')
    if not set(compact) <= allowed:
        return None
    return compact.translate(_CONFUSABLE)


def _digits_only(value):
    return re.sub(r'\D', '', value or '')


def check_inn(value):
    """ИНН 10 (org) or 12 (person) digits: boolean, or None if not an ИНН."""
    d = _digits_only(value)
    if len(d) not in (10, 12):
        return None

    def digit(coeffs):
        return (sum(int(x) * c for x, c in zip(d, coeffs)) % 11) % 10

    if len(d) == 10:
        return digit([2, 4, 10, 3, 5, 9, 4, 6, 8]) == int(d[9])
    # 12-digit: check digits are d[10] and d[11]
    w11 = [7, 2, 4, 10, 3, 5, 9, 4, 6, 8]
    w12 = [3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]
    return digit(w11) == int(d[10]) and digit(w12) == int(d[11])


def check_ogrn(value):
    """ОГРН (13) / ОГРНИП (15): boolean, or None if not one."""
    d = _digits_only(value)
    if len(d) not in (13, 15):
        return None
    mod = 11 if len(d) == 13 else 13
    return (int(d[:-1]) % mod) % 10 == int(d[-1])


def check_snils(value):
    """СНИЛС 11 digits: boolean, or None if not one."""
    d = _digits_only(value)
    if len(d) != 11:
        return None
    s = sum(int(d[i]) * (9 - i) for i in range(9))
    if s < 100:
        return s == int(d[9:])
    if s in (100, 101):
        return int(d[9:]) == 0
    return s % 101 % 100 == int(d[9:])


def check_requisite(value):
    """Try the known checksums; returns (kind, ok) or (None, None)."""
    for kind, fn in (('ИНН', check_inn), ('ОГРН', check_ogrn), ('СНИЛС', check_snils)):
        ok = fn(value)
        if ok is not None:
            return kind, ok
    return None, None
