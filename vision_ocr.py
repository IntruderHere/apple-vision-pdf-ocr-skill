#!/usr/bin/env python3
"""Apple Vision OCR for PDFs and images on macOS (pyobjc required).

Usage:
    python3 vision_ocr.py FILE [FILE...] [--workers N] [--dpi 250]
                               [--force-ocr] [--pages 1-5,9] [--raw] [--json]
                               [--normalize] [--custom-words "КС-2,СМР"]
                               [--auto-lang] [--timeout 180] [--version]

- PDF: a page goes to Vision unless it has a *readable* text layer: the layer
  must be visible (not render-mode-3 / white watermark text, as EDMS and
  signature services add) and cover a non-trivial share of the page.
- Images: PNG, JPEG, TIFF (multi-page), HEIC/HEIF, GIF, BMP, ICO/ICNS (largest
  frame), WebP, JP2, PSD, TGA... decoded by ImageIO by content, Pillow fallback;
  EXIF orientation is applied via a Vision orientation hint (no resampling).
  `--pages` selects frames of a multi-page TIFF/GIF (1-based).
- `--pages` is 1-based for PDF pages and image frames.
- Output: text in reading order — blocks of one visual line are joined by a
  tab, lines run top to bottom. '--- page N ---' markers for PDFs, per-page
  '[OCR ERROR ...]' markers on failure.
- Default render is 250 dpi (DEFAULT_DPI); eval_accuracy.py can compare
  scan/render dpi on fixtures (the scan is built at the same dpi it is read).
- Text output fixes decimal dots to commas by default (746 703.08 → 746 703,08);
  [--normalize] also fixes NBSP, № and ООО-prefix artifacts; [--raw] disables both.
  Checksum helpers (check_inn, check_ogrn, check_snils, repair_requisites)
  validate requisites without ground truth.
"""
import argparse
import collections
import functools
import html
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

__version__ = '1.10.1'

import fitz

# MuPDF prints parse warnings to C-level stdout, which breaks `--json`
# (stdout must be pure JSON). Collect them via API instead of letting them
# leak into the stream.
try:
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
except Exception:  # pragma: no cover - older PyMuPDF
    pass

from vision_text import (  # noqa: F401 — public API re-exports
    _SPACE_VARIANTS, fix_company_prefixes, fix_decimal_commas,
    normalize_ocr_text, fix_number_token, check_inn, check_ogrn,
    check_snils, check_requisite,
)
from vision_layout import (  # noqa: F401 — public API re-exports
    _same_line, _same_column, _estimate_row_slope, _deskew_blocks,
    looks_rotated, _COMPLETE_AMOUNT_RE, _NUM_FRAG_RE, _DEC_FRAG_RE,
    _INT_FRAG_RE, _fmt_amount, _merge_split_amount_blocks, reading_order,
)

try:
    from objc import autorelease_pool as _autorelease_pool
except Exception:  # pragma: no cover - pyobjc is required at runtime only
    _autorelease_pool = None

# A page is treated as a scan when its *visible* text layer is thinner than
# this, or when the layer covers almost nothing while the page carries images.
_TEXT_MIN_CHARS = 40
_TEXT_MIN_AREA_SHARE = 0.01

# Default render resolution for OCR. Measured on 8-9 pt numeric tables: 150 dpi
# misses ~1-2 % of amounts (and misreads ',08' as '.08' with confidence 1.0),
# 250 dpi reads them exactly; the Vision call dominates, so the cost is the same.
DEFAULT_DPI = 250
DEFAULT_LANGUAGES = ("ru-RU", "en-US")


# ---------------------------------------------------------------- pools ---
@contextmanager
def _pool_scope():
    """Fresh autorelease pool for one unit of work, released on this thread.

    Use `objc.autorelease_pool()` — never create an NSAutoreleasePool and call
    drain() by hand: the python wrapper still owns the drained pool, and the
    later dealloc releases it a second time ("pool has already been drained")
    or frees CoreFoundation images from another thread. Both end in SIGSEGV
    after a few dozen pages, and in between Vision starts returning empty
    results for whole pages.
    """
    if _autorelease_pool is None:  # pragma: no cover
        yield
        return
    with _autorelease_pool():
        yield


def _scoped(func):
    """Run a public entry point inside one autorelease pool."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _pool_scope():
            return func(*args, **kwargs)
    return wrapper


# -------------------------------------------------- text-layer detection ---


def _clean_text_layer(text):
    """Text-layer text: NBSP → space, CRLF → LF.

    PyMuPDF keeps U+00A0/U+202F between words, so `'Всего к оплате' in text`
    fails on a perfectly good text layer while the same page OCR'd from an
    image matches. Normalising here keeps both branches consistent.
    """
    text = _SPACE_VARIANTS.sub(' ', text.replace('\r\n', '\n').replace('\r', '\n'))
    return '\n'.join(line.rstrip() for line in text.split('\n')).strip()


def _span_is_visible(span):
    """A text span a human can actually read.

    Three ways PDFs carry non-content text: render mode 3 (invisible),
    fill opacity 0, and white-on-white fill. `color` comes as an RGB(A) tuple
    of floats from `get_texttrace()` (an int only in some builds), and
    `opacity` is 0.0 — plain truthiness on either value reads it as visible,
    which is how a scanned page with an EDMS stamp ends up with no OCR.
    """
    if span.get('type') == 3:
        return False
    opacity = span.get('opacity')
    if opacity is not None and float(opacity) <= 0.05:
        return False
    color = span.get('color')
    if isinstance(color, (tuple, list)) and color:
        rgb = [float(c) for c in color[:3]]
        if rgb and all(c >= 0.97 for c in rgb):
            return False
    elif isinstance(color, int) and (color & 0xFFFFFF) == 0xFFFFFF:
        return False
    return True


def _text_layer_status(page):
    """(visible_chars, area_share) of the page's text layer.

    Only spans `_span_is_visible` accepts count: invisible/white text is how a
    scanned page with a "Сформировано в системе ..." stamp gets silently
    skipped instead of OCR'd.
    """
    try:
        spans = page.get_texttrace()
    except Exception:
        spans = None
    if not spans:
        # Cannot inspect visibility (old PyMuPDF / broken page): do not trust
        # the layer — OCR will run, preserving the stamp filter.
        return 0, 0.0
    visible_chars = 0
    area = 0.0
    for sp in spans:
        if not _span_is_visible(sp):
            continue
        visible_chars += len(sp.get('chars') or ())
        bb = sp.get('bbox')
        if bb:
            area += max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1])
    page_area = max(1.0, float(page.rect.width) * float(page.rect.height))
    return visible_chars, area / page_area


def text_layer_lines(page):
    """The page's own text layer as reading-order lines.

    Returns dicts shaped like `vision_blocks` entries (text, confidence, x, y,
    w, h — normalised, origin bottom-left) so a text page and an OCR page come
    out in the same order with the same tab-joined rows. Built from
    `get_texttrace()` spans, because that is the only source that says whether
    a span is visible (opacity / colour / render mode); spans without it fall
    back to `get_text('dict')`.
    """
    width = max(1.0, float(page.rect.width))
    height = max(1.0, float(page.rect.height))
    out = []
    try:
        spans = page.get_texttrace()
    except Exception:
        spans = None
    if spans:
        for sp in spans:
            if not _span_is_visible(sp):
                continue
            chars = sp.get('chars') or ()
            raw = ''.join(chr(ch[0]) for ch in chars
                          if isinstance(ch, (tuple, list)) and ch)
            text = _clean_text_layer(raw)
            bbox = sp.get('bbox')
            if not text or not bbox:
                continue
            x0, y0, x1, y1 = [float(v) for v in bbox]
            out.append({
                'text': text,
                'confidence': 1.0,
                'x': max(0.0, x0) / width,
                'y': max(0.0, 1.0 - y1 / height),
                'w': max(0.0, x1 - x0) / width,
                'h': max(0.0, y1 - y0) / height,
            })
        return out
    try:
        data = page.get_text('dict')
    except Exception:
        return out
    for block in data.get('blocks') or []:
        if block.get('type') != 0:
            continue
        for line in block.get('lines') or []:
            bbox = line.get('bbox')
            if not bbox:
                continue
            text = _clean_text_layer(''.join(
                sp.get('text', '') for sp in (line.get('spans') or [])))
            if not text:
                continue
            x0, y0, x1, y1 = [float(v) for v in bbox]
            out.append({
                'text': text,
                'confidence': 1.0,
                'x': max(0.0, x0) / width,
                'y': max(0.0, 1.0 - y1 / height),
                'w': max(0.0, x1 - x0) / width,
                'h': max(0.0, y1 - y0) / height,
            })
    return out


def _page_needs_ocr(page):
    """True when the page's own text layer cannot be trusted as page text."""
    chars, share = _text_layer_status(page)
    if chars < _TEXT_MIN_CHARS:
        return True
    if share < _TEXT_MIN_AREA_SHARE and page.get_images():
        return True
    return False


# --------------------------------------------------------- rasterisation ---
def _cgimage_from_png(tmp_path):
    """PNG → CGImage via in-memory data.

    NOT via CGImageSourceCreateWithURL: that decodes lazily, so deleting the
    temporary file right after creation leaves an image Vision reads as blank
    (0 blocks, no error).
    """
    import Quartz
    with open(tmp_path, 'rb') as fh:
        data = fh.read()
    cfdata = Quartz.CFDataCreate(None, data, len(data))
    src = Quartz.CGImageSourceCreateWithData(cfdata, None)
    if not src:
        raise RuntimeError('cannot load image via CGImageSource')
    return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)


def _page_rotation(page):
    """Page /Rotate in degrees (0/90/180/270, clockwise for display)."""
    import Quartz
    return int(Quartz.CGPDFPageGetRotationAngle(page)) % 360


def _display_to_raw_box(box, rot):
    """Normalised box in the displayed page → same box in the unrotated render.

    The displayed page is the raw Quartz render rotated clockwise by /Rotate
    (verified against fitz by pixel match). Quartz `CGContextDrawPDFPage`
    ignores /Rotate, so a page stored portrait with /Rotate 270 came out
    sideways: Vision still read the text, but the line geometry was vertical
    and `ocr_upright()` could rotate a correct page the wrong way (garbage
    `00°0` in numeric cells). Mapping lets the region renderer crop from the
    raw canvas and rotate the crop afterwards.
    """
    x0, y0, x1, y1 = box
    corners = [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]
    if rot == 90:
        mapped = [(1 - y, x) for x, y in corners]
    elif rot == 180:
        mapped = [(1 - x, 1 - y) for x, y in corners]
    elif rot == 270:
        mapped = [(y, 1 - x) for x, y in corners]
    else:
        mapped = corners
    xs = [p[0] for p in mapped]
    ys = [p[1] for p in mapped]
    return min(xs), min(ys), max(xs), max(ys)


_PDF_CACHE = collections.OrderedDict()
_PDF_CACHE_LOCK = threading.Lock()
_PDF_CACHE_LIMIT = 4


def _open_cgpdf(path):
    """CGPDFDocument for `path`, LRU-cached by (mtime, size).

    crop_ocr/repair_requisites render dozens of crops from one file; opening
    and parsing the PDF on every call was the dominant fixed cost. Thread-safe;
    a replaced file gets a new cache key.
    """
    import Quartz
    ap = os.path.abspath(path)
    try:
        st = os.stat(ap)
        key = (ap, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None:
        with _PDF_CACHE_LOCK:
            doc = _PDF_CACHE.get(key)
            if doc is not None:
                _PDF_CACHE.move_to_end(key)
                return doc
    url = Quartz.CFURLCreateWithFileSystemPath(
        None, ap, Quartz.kCFURLPOSIXPathStyle, False)
    doc = Quartz.CGPDFDocumentCreateWithURL(url)
    if doc is not None and key is not None:
        with _PDF_CACHE_LOCK:
            old = _PDF_CACHE.get(key)
            if old is not None:
                _PDF_CACHE.move_to_end(key)
                return old
            _PDF_CACHE[key] = doc
            while len(_PDF_CACHE) > _PDF_CACHE_LIMIT:
                _PDF_CACHE.popitem(last=False)
    return doc


@_scoped
def pdf_page_cgimage(path, page_index, dpi=DEFAULT_DPI, tmpdir=None):
    """CGImage of one PDF page: Quartz render, PyMuPDF+PNG fallback.

    NOTE: no manual CFRelease/CGContextRelease/CGPDFDocumentClose calls —
    manual release of CGBitmapContextCreateImage results double-frees and
    crashes (SIGSEGV) in this pyobjc build: pyobjc owns the returned image
    (metadata says already_cfretained) and releases it on wrapper dealloc.
    The caller keeps the reference alive; the public entry points hold one
    autorelease pool per call.

    Returns the RAW CGImage of the unrotated page: `/Rotate` is NOT applied
    here (Quartz `CGContextDrawPDFPage` ignores it). Orientation is handled
    downstream by `page_blocks()` via a Vision orientation hint, without
    resampling the bitmap: rotating the bitmap blurs thin zeros into `00°0` on
    scanned forms stored as portrait + /Rotate 270. The fitz fallback below is
    likewise the raw page (fitz does apply /Rotate by default, so its pixmap
    is only a fallback when Quartz cannot even parse the page).
    """
    import Quartz
    try:
        doc = _open_cgpdf(path)
        page = Quartz.CGPDFDocumentGetPage(doc, page_index + 1) if doc else None  # 1-based!
        if not page:
            raise RuntimeError('Quartz: page unreadable')
        media = Quartz.CGPDFPageGetBoxRect(page, Quartz.kCGPDFMediaBox)
        scale = dpi / 72.0
        w_px = max(1, int(float(media.size.width) * scale))
        h_px = max(1, int(float(media.size.height) * scale))
        cs = Quartz.CGColorSpaceCreateDeviceRGB()
        ctx = Quartz.CGBitmapContextCreate(
            None, w_px, h_px, 8, 0, cs, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w_px, h_px))
        Quartz.CGContextScaleCTM(ctx, scale, scale)
        Quartz.CGContextDrawPDFPage(ctx, page)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        if not img:
            raise RuntimeError('Quartz: no CGImage')
        return img
    except Exception:
        # rare: Quartz cannot parse the page (e.g. corrupt xref) — use PyMuPDF
        return _pdf_page_cgimage_fitz(path, page_index, dpi, tmpdir)


@_scoped
def pdf_region_cgimage(path, page_index, box, dpi=800, pad_px=0, raw=False):
    """Render just `box` (normalised, origin bottom-left) of a PDF page.

    A full-page 800-dpi render of A4 is ~250 MB; cropping a rendered full page
    is the biggest memory driver in `crop_ocr`, so the region is drawn straight
    into a context sized to it. `box` is in the *displayed* page coordinates
    (same space as Vision bboxes from `page_blocks`); on a rotated page the box
    is mapped to the raw canvas. `raw=True` returns the strip in the raw scan
    orientation (no pixel resampling — OCR of rotated bitmaps loses thin
    zeros); the default rotates it to the displayed orientation for viewing.
    """
    import Quartz
    try:
        doc = _open_cgpdf(path)
        page = Quartz.CGPDFDocumentGetPage(doc, page_index + 1) if doc else None
        if not page:
            raise RuntimeError('Quartz: page unreadable')
        media = Quartz.CGPDFPageGetBoxRect(page, Quartz.kCGPDFMediaBox)
        mw = float(media.size.width)
        mh = float(media.size.height)
        rot = _page_rotation(page)
        rx0, ry0, rx1, ry1 = _display_to_raw_box(box, rot)
        scale = dpi / 72.0
        px0 = max(0.0, rx0 * mw * scale - pad_px)
        px1 = min(mw * scale, rx1 * mw * scale + pad_px)
        py0 = max(0.0, ry0 * mh * scale - pad_px)
        py1 = min(mh * scale, ry1 * mh * scale + pad_px)
        w_px = max(1, int(round(px1 - px0)))
        h_px = max(1, int(round(py1 - py0)))
        cs = Quartz.CGColorSpaceCreateDeviceRGB()
        ctx = Quartz.CGBitmapContextCreate(
            None, w_px, h_px, 8, 0, cs, Quartz.kCGImageAlphaPremultipliedLast)
        if not ctx:
            raise RuntimeError('Quartz: no bitmap context')
        Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w_px, h_px))
        Quartz.CGContextScaleCTM(ctx, scale, scale)
        Quartz.CGContextTranslateCTM(ctx, -px0 / scale, -py0 / scale)
        Quartz.CGContextDrawPDFPage(ctx, page)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        if not img:
            raise RuntimeError('Quartz: no CGImage')
        if rot and not raw:
            turned = rotated_cgimage(img, (360 - rot) % 360)
            if turned:
                return turned
        return img
    except Exception as exc:
        print(f'note: Quartz region render failed ({exc}); using PyMuPDF fallback',
              file=sys.stderr)
        return _pdf_region_cgimage_fitz(path, page_index, box, dpi, pad_px,
                                        raw=raw)


def _pdf_region_cgimage_fitz(path, page_index, box, dpi=800, pad_px=0, raw=False):
    """Fallback region render via PyMuPDF (used when Quartz cannot read the page).

    `raw=True` renders from the unrotated page and maps the displayed box to
    the raw canvas (same contract as the Quartz path): callers hand the strip
    to `region_blocks(..., orientation hint for /Rotate)`, so a display-rotated
    bitmap would be rotated twice.
    """
    with fitz.open(path) as doc:
        if doc.needs_pass:
            raise RuntimeError('PDF is encrypted')
        if page_index < 0 or page_index >= doc.page_count:
            raise ValueError(
                f'page {page_index + 1} does not exist: the document has '
                f'{doc.page_count} page(s)')
        page = doc.load_page(page_index)
        rot = int(page.rotation) % 360
        box_use = box
        if raw and rot:
            box_use = _display_to_raw_box(box, rot)
            page.set_rotation(0)
        x0, y0, x1, y1 = box_use
        rect = page.rect
        pad_pt = pad_px * 72.0 / dpi
        clip = fitz.Rect(
            max(rect.x0, rect.x0 + x0 * rect.width - pad_pt),
            max(rect.y0, rect.y0 + (1 - y1) * rect.height - pad_pt),
            min(rect.x1, rect.x0 + x1 * rect.width + pad_pt),
            min(rect.y1, rect.y0 + (1 - y0) * rect.height + pad_pt),
        )
        pix = page.get_pixmap(dpi=dpi, alpha=False, clip=clip)
    return _cgimage_from_pixmap(pix)


def _cgimage_from_pixmap(pix):
    """PyMuPDF pixmap → CGImage without a PNG round-trip."""
    import Quartz
    data = pix.samples
    cfdata = Quartz.CFDataCreate(None, bytes(data), len(data))
    provider = Quartz.CGDataProviderCreateWithCFData(cfdata)
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    return Quartz.CGImageCreate(
        pix.width, pix.height, 8, 24, pix.stride, cs,
        Quartz.kCGBitmapByteOrderDefault, provider, None, False,
        Quartz.kCGRenderingIntentDefault)


def _pdf_page_cgimage_fitz(path, page_index, dpi=DEFAULT_DPI, tmpdir=None):
    """Fallback: render the page with PyMuPDF, straight into a CGImage.

    No PNG on disk: a file-backed image decodes lazily, so the temp file used
    to be deleted before Vision read it (blank pages). `tmpdir` is kept for
    backward compatibility and ignored.
    """
    with fitz.open(path) as doc:
        if doc.needs_pass:
            raise RuntimeError('PDF is encrypted')
        if page_index < 0 or page_index >= doc.page_count:
            raise ValueError(
                f'page {page_index + 1} does not exist: the document has '
                f'{doc.page_count} page(s)')
        pix = doc.load_page(page_index).get_pixmap(dpi=dpi, alpha=False)
    img = _cgimage_from_pixmap(pix)
    if not img:
        raise RuntimeError('cannot create CGImage from rendered page')
    return img


# Vision (VNImageRequestHandler.performRequests) is NOT safe for concurrent
# calls from several threads in one process: on macOS 26 four Python threads
# occasionally deadlock inside Vision's serial com.apple.VN.detectorSyncTasksQueue
# (all threads stuck in performRequests, 0% CPU; native sample shows two
# dispatch_sync/semaphore waits cycling in VNCRImageReaderDetector). All
# Vision reads in this process are serialized; rendering (Quartz) still runs
# in parallel in the worker threads.
_VISION_LOCK = threading.Lock()


# ------------------------------------------------------------------ OCR ---
@_scoped
def vision_blocks(cgimage, min_confidence=0.0, languages=None,
                  custom_words=None, auto_detect_language=False, orientation=1):
    """Vision OCR with geometry: one dict per text block.

    Keys: text, confidence, x, y, w, h — normalised 0..1, origin BOTTOM-left
    (Vision `boundingBox()`). Raises RuntimeError when Vision itself fails:
    an empty list must mean "nothing recognised", not "the request broke".
    `custom_words` biases reading towards document vocabulary (КС-2, СМР,
    counterparty names); `languages` order matters — the first is primary.
    `orientation` is a CGImagePropertyOrientation number (1 up, 3 180°, 6/8
    ±90°): Vision applies it without resampling the pixels, unlike rotating
    the bitmap (which blurs thin digits into `00°0` on real scans).
    """
    import Vision
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLanguages_(list(languages or DEFAULT_LANGUAGES))
    if custom_words:
        req.setCustomWords_(list(custom_words))
    if auto_detect_language:
        req.setAutomaticallyDetectsLanguage_(True)
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setUsesLanguageCorrection_(True)
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_orientation_options_(
        cgimage, int(orientation), None)
    with _VISION_LOCK:
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            raise RuntimeError(f'Vision OCR failed: {err}')
        results = list(req.results() or [])
    out = []
    for obs in results:
        cands = obs.topCandidates_(1)
        if not cands:
            continue
        text = str(cands[0].string()).strip()
        if not text:
            continue
        try:
            conf = float(cands[0].confidence())
        except Exception:
            conf = 0.0          # unknown must not look maximally trustworthy
        if conf < min_confidence:
            continue
        b = obs.boundingBox()
        out.append({
            'text': text,
            'confidence': conf,
            'x': float(b.origin.x),
            'y': float(b.origin.y),
            'w': float(b.size.width),
            'h': float(b.size.height),
        })
    return out


# ------------------------------------------------------------- orientation ---
_GARBAGE_RE = re.compile(r'00°0|0[°ОО]0|0О0|ООО,|(?<!\d)ОО0(?!\d)')
# CGImagePropertyOrientation to rotate the raw scan CCW by a given angle for
# display (8 = left/90°, 3 = down/180°, 6 = right/270°).
_ORI_CCW = {0: 1, 90: 8, 180: 3, 270: 6}
_ORI_CCW_FLIPPED = {0: 3, 90: 6, 180: 1, 270: 8}
def _flip180_blocks(blocks):
    """Bring bboxes from a 180°-flipped orientation frame back to base frame."""
    out = []
    for b in blocks:
        c = dict(b)
        c['x'] = 1.0 - (b['x'] + b['w'])
        c['y'] = 1.0 - (b['y'] + b['h'])
        out.append(c)
    return out


def _blocks_penalty(blocks):
    """Lexicographic score (is better when smaller): garbage, then low confidence.

    Garbage tokens (`00°0` etc.) always outrank confidence: a cleaner read must
    never be traded for one that avoids low-confidence blocks by inventing
    garbage, and low-confidence blocks alone must not trigger a re-read.
    """
    if not blocks:
        return (10 ** 6, 10 ** 6)
    text = '\n'.join(reading_order(blocks, _repair=False, _fix_company=False))
    garbage = len(_GARBAGE_RE.findall(text))
    low = sum(1 for b in blocks if b['confidence'] < 0.5)
    return (garbage, low)


@functools.lru_cache(maxsize=512)
def _read_rotation_cached(path, mtime_ns, size, page_index):
    with fitz.open(path) as doc:
        return int(doc.load_page(page_index).rotation) % 360


def _path_rotation(path, page_index):
    """Page /Rotate (fitz view, same value as Quartz CGPDFPageGetRotationAngle).

    LRU-cached by (path, mtime, size, page): a replaced file or an unlimited
    number of processed documents no longer poisons the cache.
    """
    ap = os.path.abspath(path)
    try:
        st = os.stat(ap)
        return _read_rotation_cached(ap, st.st_mtime_ns, st.st_size, page_index)
    except OSError:
        return 0


def _oriented_best(img, ccw, **kw):
    """OCR a raw scan for a page displayed rotated CCW by `ccw`.

    Vision accepts the orientation as a hint and does not resample pixels. For
    real scanned forms the 180°-flipped hint often reads tiny zeros far better
    (no `00°0` garbage), so both hints are tried and the cleaner result wins;
    flipped bboxes are mapped back to the display frame. Coordinates returned
    are in the display frame.
    """
    base = _ORI_CCW[ccw]
    flip = _ORI_CCW_FLIPPED[ccw]
    b1 = vision_blocks(img, orientation=base, **kw)
    b2 = _flip180_blocks(vision_blocks(img, orientation=flip, **kw))
    if not b1:
        return b2
    if not b2:
        return b1
    return b2 if _blocks_penalty(b2) < _blocks_penalty(b1) else b1


def _upright_rescue(img, blocks, **kw):
    """Re-read an upright page with a 180° hint when the base read has garbage.

    On real scanned forms Vision's default orientation turns rows of `0,00`
    into `00°0`; the flipped hint reads the same cells cleanly. Only garbage
    triggers the extra pass, and the candidate is accepted only when its
    (garbage, low-confidence) score is lexicographically better.
    """
    if not blocks or _blocks_penalty(blocks)[0] == 0:
        return blocks
    alt = _flip180_blocks(vision_blocks(img, orientation=3, **kw))
    if alt and _blocks_penalty(alt) < _blocks_penalty(blocks):
        return alt
    return blocks


@_scoped
def page_blocks(path, page_index, dpi=DEFAULT_DPI, rotate=0, **kw):
    """Vision blocks of a PDF page in the displayed (viewer) coordinate space.

    Honors the page's /Rotate via Vision orientation hints (no bitmap
    resampling: OCR of a rotated bitmap turns thin zeros into `00°0`, see the
    real-scan findings). `rotate` adds an extra CCW rotation on top of the
    displayed page (used by `table_columns.py` to try 0/90/180/270 views).
    Upright pages whose base read produced garbage tokens are re-read with the
    180° hint (`_upright_rescue`) and the cleaner result wins.
    """
    if int(rotate or 0) % 90:
        raise ValueError(f'rotate must be a multiple of 90, got {rotate!r}')
    img = pdf_page_cgimage(path, page_index, dpi)
    ccw = ((360 - _path_rotation(path, page_index)) % 360 + int(rotate or 0)) % 360
    if ccw == 0:
        return _upright_rescue(img, ocr_upright(img, **kw), **kw)
    return _oriented_best(img, ccw, **kw)


def region_blocks(sub, path, page_index, **kw):
    """Vision blocks of a raw region crop (from pdf_region_cgimage raw=True)
    in the displayed page frame, honoring the page /Rotate."""
    ccw = (360 - _path_rotation(path, page_index)) % 360
    if ccw == 0:
        return ocr_upright(sub, **kw)
    return _oriented_best(sub, ccw, **kw)


@_scoped
def rotated_cgimage(cgimage, degrees):
    """Rotate a CGImage by any angle (counter-clockwise), expanding the canvas."""
    import math
    import Quartz
    W = float(Quartz.CGImageGetWidth(cgimage))
    H = float(Quartz.CGImageGetHeight(cgimage))
    rad = math.radians(degrees)
    cos, sin = abs(math.cos(rad)), abs(math.sin(rad))
    w = int(math.ceil(W * cos + H * sin))
    h = int(math.ceil(W * sin + H * cos))
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(
        None, max(1, w), max(1, h), 8, 0, cs, Quartz.kCGImageAlphaPremultipliedLast)
    if not ctx:
        return None
    Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, max(1, w), max(1, h)))
    Quartz.CGContextTranslateCTM(ctx, w / 2.0, h / 2.0)
    Quartz.CGContextRotateCTM(ctx, rad)
    Quartz.CGContextTranslateCTM(ctx, -W / 2.0, -H / 2.0)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, W, H), cgimage)
    return Quartz.CGBitmapContextCreateImage(ctx)


def _heading_score(blocks):
    """Vertical position (0 = bottom) of the tallest — then widest — block.

    Used only to choose between two sideways interpretations: the heading of a
    document belongs near the top, so the candidate that puts it higher wins.
    """
    if not blocks:
        return 0.0
    tallest = max(blocks, key=lambda b: (b['h'], b['w']))
    return tallest['y'] + tallest['h'] / 2.0


def ocr_upright(cgimage, min_confidence=0.0, **kw):
    """Vision blocks of an image, turned upright if the page is sideways.

    Vision recognises text at any angle but reports bboxes in the unrotated
    image, so line grouping falls apart on a sideways page. A sideways page is
    re-read with a Vision orientation hint (no bitmap resampling — rotated
    bitmaps lose thin zeros on real scans); candidates include the original
    read, and the variant with fewer garbage tokens / low-confidence blocks
    wins, with ties going to the upright candidate. 180° scans cannot be told
    apart this way; crop/rotate them beforehand.
    Extra keyword arguments go to `vision_blocks` (languages, custom_words,
    auto_detect_language).
    """
    blocks = vision_blocks(cgimage, min_confidence=min_confidence, **kw)
    if not looks_rotated(blocks):
        return blocks
    candidates = [(blocks, False)]
    for orientation in (6, 8):
        alt = vision_blocks(cgimage, min_confidence=min_confidence,
                            orientation=orientation, **kw)
        if alt and not looks_rotated(alt):
            candidates.append((alt, True))
    if len(candidates) == 1:
        return blocks
    return min(candidates, key=lambda item: (_blocks_penalty(item[0]),
                                             0 if item[1] else 1,
                                             -_heading_score(item[0])))[0]


@_scoped
def vision_ocr_lines(cgimage, ordered=True, sep='\t', **kw):
    """OCR a CGImage → list of strings (one per visual line)."""
    blocks = ocr_upright(cgimage, **kw)
    if not ordered:
        return [b['text'] for b in blocks]
    return reading_order(blocks, sep=sep)


@_scoped
def vision_page(path, page_index, dpi=DEFAULT_DPI, ordered=True, **kw):
    """OCR one PDF page: text, one visual line per output line."""
    blocks = page_blocks(path, page_index, dpi, **kw)
    if not ordered:
        return '\n'.join(b['text'] for b in blocks)
    return '\n'.join(reading_order(blocks))


# -------------------------------------------------- high-res re-OCR (crop) ---
def _normalize(s):
    return re.sub(r'\s+', ' ', s.casefold().replace('ё', 'е')).strip()


def _needle_variants(needle):
    base = _normalize(needle)
    variants = {base, base.replace(' ', '')}
    variants.discard('')
    return variants


def _find_hits(blocks, needle):
    """Substring match immune to case, ё/е and spaces lost inside numbers."""
    variants = _needle_variants(needle)
    hits = []
    for b in blocks:
        text = _normalize(b['text'])
        if not text:
            continue
        squash = text.replace(' ', '')
        if any(v in text or v in squash for v in variants):
            hits.append(b)
    return hits


def crop_ocr(path, page_index, needle, det_dpi=300, dpi=800, pad=25,
             row=False, retries=(450,), max_det_dpi=600, **kw):
    """High-res OCR of a line of a PDF page (two-stage, retry-safe).

    Stage 1: Vision at `det_dpi` finds every block containing `needle`
    (case/ё-insensitive, spaces ignored). No hit → retried at each dpi in
    `retries` up to `max_det_dpi`, because Vision drops small text at low
    resolution and a silent `[]` looks like "the line is not there".
    Stage 2: that strip is cropped from a Quartz render at `dpi` (bboxes are
    normalised, so the crop scales linearly; `pad` is scaled too) and only the
    crop is OCR'd. Full-page Vision at 600+ dpi is very slow; this is not.
    `row=True` widens the crop to the whole visual line (every cell of the
    table row, the rest of the formula); `row=False` keeps the matched block.

    Both stages render through Quartz, not "PyMuPDF → PNG → CGImageSource":
    the PNG round-trip wedges Vision after a few dozen calls in one process
    (requests stop returning), while the Quartz path survives hundreds.

    Returns list of (matched_text, [lines_of_the_crop]); [] if nothing matched.
    """
    def _detect(dpi_det):
        # bboxes stay in the displayed page frame, the same space the crop
        # is taken from (pdf_region_cgimage maps the box to the raw canvas)
        return page_blocks(path, page_index, dpi_det, **kw)

    with _pool_scope():
        det_used = det_dpi
        blocks = _detect(det_used)
        hits = _find_hits(blocks, needle)
        for next_dpi in retries:
            if hits or next_dpi > max_det_dpi:
                break
            det_used = next_dpi
            blocks = _detect(det_used)
            hits = _find_hits(blocks, needle)
        if not hits:
            return []

        if row:
            # on a sideways page a text line is a vertical column, not a row
            same = _same_column if looks_rotated(blocks) else _same_line
            boxes = []
            for hit in hits:
                line = [b for b in blocks if same(b, hit)]
                boxes.append((
                    hit['text'],
                    (min(b['x'] for b in line),
                     min(b['y'] for b in line),
                     max(b['x'] + b['w'] for b in line),
                     max(b['y'] + b['h'] for b in line)),
                ))
        else:
            boxes = [(h['text'], (h['x'], h['y'], h['x'] + h['w'], h['y'] + h['h']))
                     for h in hits]

        pad_px = int(round(pad * dpi / float(det_used)))
        results = []
        for matched_text, (x0, y0, x1, y1) in boxes:
            with _pool_scope():
                sub = pdf_region_cgimage(path, page_index, (x0, y0, x1, y1), dpi,
                                         pad_px, raw=True)
                if sub:
                    sub_blocks = region_blocks(sub, path, page_index, **kw)
                    lines = reading_order(sub_blocks)
                else:
                    lines = []
            results.append((matched_text, lines))
        return results


# ------------------------------------------- numeric cleanup and checksums ---
# Vision misreads Russian amounts with a decimal point ("746 703.08" instead of
# "746 703,08") with confidence 1.0, so confidence cannot flag it. These helpers
# clean the frequent artifacts and validate requisites by their checksums — a
# checksum failure is the only signal of a wrong read that needs no ground truth.
@_scoped
def repair_requisites(path, page_index, dpi=DEFAULT_DPI, reread_dpi=800, **kw):
    """Validate ИНН/ОГРН/СНИЛС blocks on a page and re-read the failing ones.

    OCR misreads are often invisible (confidence stays high); a failed checksum
    is the tell. Each suspicious block is re-OCR'd from its own high-resolution
    crop; the result is 'fixed' when the new digits pass the checksum.
    Returns a list of dicts: kind, original, reread, ok, fixed.
    """
    out = []
    with _pool_scope():
        for b in page_blocks(path, page_index, dpi):
            kind, ok = check_requisite(b['text'])
            if kind is None or ok:
                if kind and ok:
                    out.append({'kind': kind, 'original': b['text'],
                                'reread': None, 'ok': True, 'fixed': False,
                                'corrected': b['text']})
                continue
            box = (b['x'], b['y'], b['x'] + b['w'], b['y'] + b['h'])
            with _pool_scope():
                sub = pdf_region_cgimage(path, page_index, box, reread_dpi,
                                         pad_px=12, raw=True)
                candidates = (reading_order(region_blocks(sub, path, page_index, **kw))
                              if sub else [])
            fixed = None
            for cand in candidates:
                for token in re.findall(r'[\d\s\-]{10,}', cand):
                    k2, ok2 = check_requisite(token)
                    if k2 == kind and ok2:
                        fixed = token
                        break
                if fixed:
                    break
            out.append({'kind': kind, 'original': b['text'],
                        'reread': candidates,
                        'ok': False, 'fixed': bool(fixed), 'corrected': fixed})
    return out


# ------------------------------------------------------------- documents ---
def _default_workers():
    return max(1, min(4, os.cpu_count() or 1))


def _parse_pages(spec, page_count):
    """'1-5,9' → {1,2,3,4,5,9} (1-based, clamped to the document).

    `spec` may also be any iterable of 1-based ints (as promised by
    `ocr_pdf_pages`). An empty spec means "all pages"; negatives and malformed
    chunks raise a readable ValueError instead of the int() internals.
    """
    if not isinstance(spec, str):
        try:
            wanted = {int(p) for p in spec}
        except (TypeError, ValueError) as exc:
            raise ValueError(f'bad --pages iterable: {spec!r}') from exc
        if not wanted:
            return set(range(1, page_count + 1))
        bad = sorted(p for p in wanted if p < 1 or p > page_count)
        if bad:
            raise ValueError(f'pages out of range: {bad} (document has '
                             f'{page_count} page(s))')
        return wanted
    wanted = set()
    for chunk in str(spec).replace(' ', '').split(','):
        if not chunk:
            continue
        try:
            if chunk.startswith('-') or '--' in chunk:
                raise ValueError
            if '-' in chunk:
                first, _, last = chunk.partition('-')
                start = max(1, min(int(first or 1), page_count))
                stop = max(1, min(int(last) if last else page_count, page_count))
                if stop < start:
                    raise ValueError
                wanted.update(range(start, stop + 1))
            else:
                wanted.add(int(chunk))
        except ValueError as exc:
            raise ValueError(f'bad --pages chunk {chunk!r}; expected e.g. "1-5,9"') from exc
    if not wanted:
        return set(range(1, page_count + 1))
    return {p for p in wanted if 1 <= p <= page_count}


@contextmanager
def _decrypted_pdf(path, password=None):
    """Yield a readable path for a PDF; decrypts to a temp file if needed."""
    try:
        doc = fitz.open(path)
    except Exception:
        yield path
        return
    tmp = None
    try:
        if not doc.needs_pass:
            yield path
            return
        if not password:
            raise RuntimeError('PDF is encrypted; pass --password or password=')
        if not doc.authenticate(password):
            raise RuntimeError('PDF password is incorrect')
        fd, tmp = tempfile.mkstemp(prefix='avocr_dec_', suffix='.pdf')
        os.close(fd)
        doc.save(tmp, encryption=fitz.PDF_ENCRYPT_NONE)
        yield tmp
        return
    finally:
        doc.close()
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


_PDF_FONTS = (
    '/System/Library/Fonts/Supplemental/Arial.ttf',
    '/Library/Fonts/Arial.ttf',
    '/System/Library/Fonts/Supplemental/Times New Roman.ttf',
    '/System/Library/Fonts/Helvetica.ttc',
)


def _pick_pdf_font():
    for f in _PDF_FONTS:
        if os.path.exists(f):
            return f
    return None


def make_searchable_pdf(src_pdf, out_pdf, dpi=DEFAULT_DPI, workers=None,
                        force_ocr=False, pages=None, languages=None,
                        custom_words=None, auto_detect_language=False,
                        password=None, hocr_path=None):
    """Overlay invisible Vision text on scanned pages; return summary dict.

    Text-layer pages are left untouched (already searchable). Blocks are placed
    at Vision bboxes with render_mode=3 and an embedded Cyrillic-capable font.
    """
    if not _looks_like_pdf(src_pdf):
        raise ValueError('--searchable-pdf supports PDF input only')
    if os.path.abspath(src_pdf) == os.path.abspath(out_pdf):
        raise ValueError('--searchable-pdf output must differ from the input file')
    font = _pick_pdf_font()
    if not font:
        raise RuntimeError('no Cyrillic-capable system font found for PDF overlay')
    summary = {'file': os.path.abspath(src_pdf), 'output': os.path.abspath(out_pdf),
               'font': font, 'pages': [], 'inserted_blocks': 0}
    with _decrypted_pdf(src_pdf, password) as work:
        pages_data = _ocr_pdf_pages_impl(
            work, dpi=dpi, workers=workers, force_ocr=force_ocr, pages=pages,
            languages=languages, custom_words=custom_words,
            auto_detect_language=auto_detect_language)
        with fitz.open(work) as doc:
            hocr_parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                          '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
                          '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">',
                          '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                          '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8"/>'
                          '<title>av-ocr</title></head><body>']
            for page_no, kind, payload in pages_data:
                page = doc.load_page(page_no - 1)
                rec = {'page': page_no, 'kind': kind, 'blocks': 0}
                if hocr_path:
                    hocr_parts.append(
                        f'<div class="ocr_page" id="page_{page_no}" '
                        f'title="bbox 0 0 {int(page.rect.width)} {int(page.rect.height)}">')
                if kind == 'blocks':
                    W, H = page.rect.width, page.rect.height
                    for b in payload:
                        text = fix_decimal_commas((b.get('text') or '').strip())
                        if not text:
                            continue
                        x0 = max(0.0, float(b.get('x', 0))) * W
                        y0 = max(0.0, float(b.get('y', 0))) * H
                        w = max(0.0, float(b.get('w', 0))) * W
                        h = max(0.0, float(b.get('h', 0))) * H
                        x1 = min(W, x0 + w)
                        ytop = max(0.0, H - (y0 + h))
                        ybot = min(H, H - y0)
                        rect = fitz.Rect(max(0.0, x0), ytop, max(x0 + 1.0, x1), max(ytop + 1.0, ybot))
                        fs = max(4.0, min(24.0, max(1.0, rect.height) * 0.75))
                        est_w = len(text) * fs * 0.55
                        if est_w > rect.width and rect.width > 1.0:
                            fs = max(2.5, fs * rect.width / est_w)
                        # insert_text (not textbox) never clips lines: a textbox
                        # may silently drop wrapped words, losing searchable text.
                        try:
                            page.insert_text((rect.x0, rect.y1), text, fontsize=fs,
                                             fontname='ocrfont', fontfile=font,
                                             render_mode=3, overlay=True)
                        except Exception:
                            pass
                        rec['blocks'] += 1
                        summary['inserted_blocks'] += 1
                        if hocr_path:
                            hocr_parts.append(
                                f'<span class="ocrx_word" title="bbox {int(rect.x0)} {int(rect.y0)} '
                                f'{int(rect.x1)} {int(rect.y1)}; x_wconf {int(round(100*float(b.get("confidence", 0))))}">'
                                f'{html.escape(text)}</span> ')
                elif kind == 'text':
                    # already has a real text layer
                    pass
                elif kind == 'error':
                    rec['error'] = str(payload)
                summary['pages'].append(rec)
                if hocr_path:
                    hocr_parts.append('</div>')
            out_dir = os.path.dirname(os.path.abspath(out_pdf))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            doc.save(out_pdf, garbage=3, deflate=True)
            if hocr_path:
                hocr_parts.append('</body></html>')
                with open(hocr_path, 'w', encoding='utf-8') as fh:
                    fh.write('\n'.join(hocr_parts))
    return summary


@_scoped
def _ocr_pdf_pages_impl(path, dpi=DEFAULT_DPI, workers=None, progress=None,
                  force_ocr=False, pages=None, languages=None,
                  custom_words=None, auto_detect_language=False):
    """Per-page OCR result of a PDF.

    Returns a list of (page_no_1based, kind, payload) sorted by page, where
    kind is 'text' (trusted text layer), 'blocks' (Vision blocks) or 'error'
    (message string). `pages` is 1-based (a spec string like "1-5,9" or any
    iterable of ints); `force_ocr` OCRs every selected page regardless of its
    text layer. `progress(page_index, text)` currently fires after all OCR
    pages complete (in page order), not as each worker finishes.
    `languages`, `custom_words`, `auto_detect_language` go to `vision_blocks`.
    """
    results = {}
    with fitz.open(path) as doc:
        if doc.needs_pass:
            raise RuntimeError('PDF is encrypted')
        count = doc.page_count
        if count == 0:
            raise ValueError('PDF has no pages')
        selected = (_parse_pages(pages, count) if pages is not None
                    else set(range(1, count + 1)))
        if not selected:
            raise ValueError(f'--pages selects no pages (document has {count})')
        text_pages = []
        job_pages = []
        for i in range(count):
            if (i + 1) not in selected:
                continue
            page = doc.load_page(i)
            if not force_ocr and not _page_needs_ocr(page):
                lines = reading_order(text_layer_lines(page))
                text_pages.append((i + 1, '\n'.join(lines)))
            else:
                job_pages.append(i)

    for page_no, text in text_pages:
        results[page_no] = ('text', text)
        if progress:
            progress(page_no - 1, text)

    if job_pages:
        # Pre-import pyobjc framework modules on the current thread BEFORE
        # spawning workers: concurrent first import of Quartz/Vision from
        # several threads can race during module init.
        import Quartz  # noqa
        import Vision  # noqa
        workers = int(workers) if workers else _default_workers()
        workers = max(1, min(workers, 32))

        vision_kw = dict(languages=languages, custom_words=custom_words,
                         auto_detect_language=auto_detect_language)

        def _job(page_index):
            # Every worker thread needs its own autorelease pool for the page
            # it renders and OCRs: the outer pool lives on the calling thread,
            # so autoreleased Quartz/Vision objects made here would accumulate
            # until the whole batch ends (the same leak that ends in SIGSEGV
            # and empty pages on long runs).
            with _pool_scope():
                try:
                    return page_index, 'blocks', page_blocks(path, page_index,
                                                             dpi, **vision_kw)
                except Exception as e:
                    return page_index, 'error', f'[OCR ERROR p{page_index + 1}: {e}]'

        if workers > 1 and len(job_pages) > 1:
            # Vision initialises its recogniser lazily. The first concurrent
            # batch races and some pages come back with zero blocks — one cheap
            # warm-up call on this thread (72 dpi) removes that failure mode.
            try:
                ocr_upright(pdf_page_cgimage(path, job_pages[0], 72))
            except Exception as exc:       # noqa: BLE001 — warm-up is best effort
                print(f'note: Vision warm-up OCR failed ({exc})',
                      file=sys.stderr)
            with ThreadPoolExecutor(max_workers=workers) as ex:
                done = list(ex.map(_job, job_pages))
        else:
            done = [_job(i) for i in job_pages]
        try:
            mwarn = fitz.TOOLS.mupdf_warnings() or ''
        except Exception:
            mwarn = ''
        corrupt_stream = ('cannot load content' in mwarn or
                          'object is not a stream' in mwarn)
        for page_index, kind, payload in done:
            if kind == 'blocks' and not payload and corrupt_stream:
                kind = 'error'
                payload = (f'[OCR ERROR p{page_index + 1}: corrupt PDF content '
                           f'stream, page is unreadable]')
            results[page_index + 1] = (kind, payload)
            if progress:
                text = ('\n'.join(reading_order(payload))
                        if kind == 'blocks' else payload)
                progress(page_index, text)

    return [(page_no, results[page_no][0], results[page_no][1])
            for page_no in sorted(results)]



def ocr_pdf_pages(path, dpi=DEFAULT_DPI, workers=None, progress=None,
                  force_ocr=False, pages=None, languages=None,
                  custom_words=None, auto_detect_language=False,
                  password=None):
    """Public per-page OCR entry point; decrypts password-protected PDFs."""
    with _decrypted_pdf(path, password) as work:
        return _ocr_pdf_pages_impl(
            work, dpi=dpi, workers=workers, progress=progress,
            force_ocr=force_ocr, pages=pages, languages=languages,
            custom_words=custom_words,
            auto_detect_language=auto_detect_language)


def ocr_pdf(path, dpi=DEFAULT_DPI, workers=None, progress=None, force_ocr=False,
            pages=None, languages=None, custom_words=None,
            auto_detect_language=False, password=None):
    """Return full text of a PDF: text layer where trustworthy, OCR elsewhere."""
    out = []
    for page_no, kind, payload in ocr_pdf_pages(
            path, dpi=dpi, workers=workers, progress=progress,
            force_ocr=force_ocr, pages=pages, languages=languages,
            custom_words=custom_words, auto_detect_language=auto_detect_language,
            password=password):
        body = '\n'.join(reading_order(payload)) if kind == 'blocks' else payload
        body = fix_decimal_commas(body)
        out.append(f'--- page {page_no} ---\n{body}')
    return '\n\n'.join(out)


_ICON_UTIS = ('com.microsoft.ico', 'com.apple.icns', 'public.icns')
_EXIF_TO_CCW = {1: 0, 5: 90, 8: 90, 3: 180, 7: 270, 6: 270}


def _image_frames_via_pil(path):
    """Frames of an image via Pillow (fallback): [(cgimage, exif_orientation)]."""
    from PIL import Image, ImageSequence
    import tempfile
    frames = []
    with Image.open(path) as im:
        ori = 1
        try:
            ori = int(im.getexif().get(0x0112, 1) or 1)
        except Exception:
            pass
        if im.format == 'ICO':
            try:
                sizes = im.ico.sizes()
                im.size = max(sizes, key=lambda s: s[0] * s[1])
            except Exception:
                pass
        for frame in ImageSequence.Iterator(im):
            rgb = frame.convert('RGB')
            fd, tmp = tempfile.mkstemp(suffix='.png')
            os.close(fd)
            rgb.save(tmp, 'PNG')
            try:
                img = _cgimage_from_png(tmp)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if img is not None:
                frames.append((img, ori))
    return frames


def _image_frames(path):
    """Frames of an image file: [(cgimage, exif_orientation)].

    Anything ImageIO decodes works by content, not extension: PNG, JPEG, TIFF
    (multi-page), HEIC/HEIF, GIF, BMP, ICO/ICNS, WebP, JP2, PSD, TGA... For
    icons (.ico/.icns) the largest-size frame is chosen (small 16x16 icons read
    nothing); multi-page TIFF/GIF keep every frame. Formats ImageIO refuses
    (e.g. exotic PSD/TGA, CUR) fall back to Pillow.
    """
    import Quartz
    frames = []
    with _pool_scope():
        url = Quartz.CFURLCreateWithFileSystemPath(
            None, os.path.abspath(path), Quartz.kCFURLPOSIXPathStyle, False)
        src = Quartz.CGImageSourceCreateWithURL(url, None)
        if src:
            uti = str(Quartz.CGImageSourceGetType(src) or '')
            count = int(Quartz.CGImageSourceGetCount(src))
            entries = []
            for i in range(count):
                img = Quartz.CGImageSourceCreateImageAtIndex(src, i, None)
                if img is None:
                    continue
                ori = 1
                try:
                    props = Quartz.CGImageSourceCopyPropertiesAtIndex(src, i, None)
                    if props:
                        ori = int(props.get('Orientation', 1) or 1)
                except Exception:
                    ori = 1
                area = int(Quartz.CGImageGetWidth(img)) * int(Quartz.CGImageGetHeight(img))
                entries.append((area, img, ori))
            if entries:
                if uti in _ICON_UTIS or (len(entries) > 1 and
                                         path.lower().endswith(('.ico', '.icns', '.cur'))):
                    best = max(entries, key=lambda e: e[0])
                    frames = [(best[1], best[2])]
                else:
                    frames = [(img, ori) for _, img, ori in entries]
    if not frames:
        frames = _image_frames_via_pil(path)
    return frames


def _frame_blocks(img, orientation, min_confidence=0.0, **kw):
    """OCR one image frame, honoring its EXIF orientation via a Vision hint."""
    ccw = _EXIF_TO_CCW.get(orientation, 0)
    if ccw:
        return _oriented_best(img, ccw, min_confidence=min_confidence, **kw)
    base = ocr_upright(img, min_confidence=min_confidence, **kw)
    return _upright_rescue(img, base, min_confidence=min_confidence, **kw)


def _image_frame_count_fast(path):
    """Count OCR-able frames from metadata without decoding pixels."""
    try:
        import Quartz
        with _pool_scope():
            url = Quartz.CFURLCreateWithFileSystemPath(
                None, os.path.abspath(path), Quartz.kCFURLPOSIXPathStyle, False)
            src = Quartz.CGImageSourceCreateWithURL(url, None)
            if src:
                uti = str(Quartz.CGImageSourceGetType(src) or '')
                n = int(Quartz.CGImageSourceGetCount(src))
                if n > 0:
                    if (uti in _ICON_UTIS or
                            (n > 1 and path.lower().endswith(('.ico', '.icns', '.cur')))):
                        return 1
                    return n
    except Exception:
        pass
    try:
        from PIL import Image
        with Image.open(path) as im:
            return 1 if im.format == 'ICO' else int(getattr(im, 'n_frames', 1))
    except Exception:
        return len(_image_frames(path))


def image_frame_count(path):
    """Number of OCR-able frames in an image file (metadata only, no decode)."""
    return _image_frame_count_fast(path)


def image_blocks_batch(path, pages=None, min_confidence=0.0, **kw):
    """OCR selected image frames, decoding the file once.

    Returns [(page_no_1based, blocks)]; `pages` is 1-based (`'1-2'` or an
    iterable of ints like `ocr_pdf_pages`).
    """
    frames = _image_frames(path)
    if not frames:
        raise RuntimeError(f'cannot read image: {path}')
    selected = (_parse_pages(pages, len(frames)) if pages is not None
                else set(range(1, len(frames) + 1)))
    if not selected:
        raise ValueError(f'--pages selects no frames (image has {len(frames)})')
    out = []
    with _pool_scope():
        for idx in sorted(selected):
            img, ori = frames[idx - 1]
            out.append((idx, _frame_blocks(img, ori,
                                           min_confidence=min_confidence, **kw)))
    return out


def image_blocks(path, min_confidence=0.0, page=0, **kw):
    """Vision blocks of one raster-image frame (png/jpg/tiff/heic/ico/webp...).

    `page` is a 0-based frame index for multi-page TIFF/GIF (first by default).
    Decodes the file; for several frames call `image_blocks_batch` once.
    """
    frames = _image_frames(path)
    if not frames:
        raise RuntimeError(f'cannot read image: {path}')
    if page < 0 or page >= len(frames):
        raise ValueError(f'frame {page + 1} does not exist: the image has '
                         f'{len(frames)} frame(s)')
    img, ori = frames[page]
    with _pool_scope():
        return _frame_blocks(img, ori, min_confidence=min_confidence, **kw)


def ocr_image(path, pages=None, min_confidence=0.0, **kw):
    """OCR a raster image file (png/jpg/tiff/heic/ico/webp/gif/...).

    All frames of a multi-page TIFF/GIF are read (1-based `pages` spec like
    PDFs, e.g. '1-2'); a single-frame image returns plain text. Icons pick the
    largest frame, EXIF orientation is honored via Vision orientation hints.
    """
    frames_count = image_frame_count(path)
    if frames_count < 1:
        raise RuntimeError(f'cannot read image: {path}')
    batches = image_blocks_batch(path, pages=pages,
                                 min_confidence=min_confidence, **kw)
    multi = frames_count > 1
    out = []
    for idx, blocks in batches:
        body = '\n'.join(reading_order(blocks))
        out.append(f'--- page {idx} ---\n{body}' if multi else body)
    return '\n\n'.join(out)


# ------------------------------------------------------------------- CLI ---
def _positive_int(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f'not an integer: {value!r}') from exc
    if number <= 0:
        raise argparse.ArgumentTypeError(f'must be > 0, got {number}')
    return number


def _nonnegative_float(value):
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f'not a number: {value!r}') from exc
    if number < 0:
        raise argparse.ArgumentTypeError(f'must be >= 0, got {number}')
    return number


def _child_command(args, path):
    cmd = [sys.executable, os.path.abspath(__file__)]
    if args.workers is not None:
        cmd += ['--workers', str(args.workers)]
    if args.dpi != DEFAULT_DPI:
        cmd += ['--dpi', str(args.dpi)]
    if args.force_ocr:
        cmd += ['--force-ocr']
    if args.pages is not None:
        cmd += ['--pages', str(args.pages)]
    if args.custom_words:
        cmd += ['--custom-words', args.custom_words]
    if args.auto_lang:
        cmd += ['--auto-lang']
    if args.normalize:
        cmd += ['--normalize']
    if args.raw:
        cmd += ['--raw']
    if args.json:
        cmd += ['--json']
    cmd += ['--', path]
    return cmd


def _main_pages(args):
    """Per-page isolation: each PDF page runs in its own child with --page-timeout.

    A hung Vision page is killed and reported as an error page while the rest
    of the document still completes. Images fall back to one child.
    """
    payload = []
    exit_code = 0
    env = dict(os.environ, VISION_OCR_CHILD='1')
    if getattr(args, 'password', None):
        env['VISION_OCR_PASSWORD'] = args.password
    for path in args.files:
        if len(args.files) > 1 and not args.json:
            print(f'=== FILE: {path} ===')
        if not _looks_like_pdf(path):
            jobs = [None]
        else:
            with _decrypted_pdf(path, args.password) as work:
                with fitz.open(work) as doc:
                    total = doc.page_count
            jobs = sorted(_parse_pages(args.pages, total)) if args.pages else list(range(1, total + 1))
        pages_all = []
        text_all = []
        file_error = None
        for page_no in jobs:
            child_args = argparse.Namespace(**vars(args))
            child_args.files = [path]
            child_args.pages = str(page_no) if page_no is not None else args.pages
            child_args.timeout = 0
            child_args.page_timeout = 0
            child_args.searchable_pdf = None
            child_args.hocr = None
            accepted = False
            stdout = ''
            for attempt in (1, 2):
                try:
                    proc = subprocess.run(_child_command(child_args, path),
                                          capture_output=True, text=True,
                                          timeout=args.page_timeout, env=env)
                except subprocess.TimeoutExpired:
                    print(f'warning: {path} p{page_no}: OCR timed out after '
                          f'{args.page_timeout:g}s (attempt {attempt}/2)', file=sys.stderr)
                    continue
                if proc.stderr:
                    sys.stderr.write(proc.stderr)
                stdout = proc.stdout
                if proc.returncode == 0:
                    accepted = True
                    break
                if proc.returncode > 0:
                    accepted = True
                    exit_code = 1
                    break
            if not accepted:
                exit_code = 1
                msg = f'[OCR ERROR p{page_no}: timed out after {args.page_timeout:g}s]'
                if args.json:
                    pages_all.append({'page': page_no, 'error': msg})
                else:
                    text_all.append(f'--- page {page_no} ---\n{msg}')
                continue
            if args.json:
                try:
                    chunk = json.loads(stdout)
                    for item in chunk:
                        if item.get('error') and not pages_all:
                            file_error = item['error']
                        pages_all.extend(item.get('pages') or [])
                        if any('error' in pg for pg in item.get('pages') or []):
                            exit_code = max(exit_code, 1)
                except Exception as exc:             # noqa: BLE001
                    exit_code = 1
                    pages_all.append({'page': page_no, 'error': f'invalid child JSON: {exc}'})
            else:
                text_all.append(stdout.rstrip('\n'))
        if args.json:
            item = {'schema_version': '1.0', 'file': path}
            if file_error:
                item['error'] = file_error
            else:
                item['pages'] = pages_all
            payload.append(item)
        else:
            body = '\n\n'.join(x for x in text_all if x is not None)
            if body:
                print(body)
                print()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.exit(exit_code)


def _main_isolated(args):
    """Run each file in a child process with a hard timeout (Vision can hang).

    A semaphore deadlock inside VNRecognizeTextRequest cannot be interrupted in
    Python; the parent kills the stuck child after --timeout seconds, retries
    once, and either reports the file as error (JSON) or exits non-zero.
    """
    payload = []
    exit_code = 0
    env = dict(os.environ, VISION_OCR_CHILD='1')
    if getattr(args, 'password', None):
        env['VISION_OCR_PASSWORD'] = args.password
    for path in args.files:
        if len(args.files) > 1 and not args.json:
            print(f'=== FILE: {path} ===')
        accepted = False
        stdout = ''
        for attempt in (1, 2):
            try:
                proc = subprocess.run(_child_command(args, path),
                                      capture_output=True, text=True,
                                      timeout=args.timeout, env=env)
            except subprocess.TimeoutExpired:
                print(f'warning: {path}: OCR timed out after {args.timeout:g}s '
                      f'(attempt {attempt}/2); killing hung worker',
                      file=sys.stderr)
                continue
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            stdout = proc.stdout
            if proc.returncode == 0:
                exit_code = max(exit_code, 0)
                accepted = True
                break
            if proc.returncode > 0:
                # normal error (bad PDF, page errors with valid JSON output)
                exit_code = 1
                accepted = True
                break
            # killed by a signal (crash): retry once
        if not accepted:
            msg = (f'ERROR {path}: OCR timed out after {args.timeout:g}s '
                   f'(retried; Vision worker appears hung)')
            print(msg, file=sys.stderr)
            exit_code = 1
            if args.json:
                payload.append({'schema_version': '1.0', 'file': path, 'error': msg})
            continue
        if args.json:
            try:
                payload.extend(json.loads(stdout))
            except Exception as exc:                    # noqa: BLE001
                msg = f'ERROR {path}: child produced invalid JSON: {exc}'
                print(msg, file=sys.stderr)
                payload.append({'file': path, 'error': str(exc)})
                exit_code = 1
        else:
            sys.stdout.write(stdout)
            if stdout and not stdout.endswith('\n'):
                sys.stdout.write('\n')
            sys.stdout.flush()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.exit(exit_code)


def _looks_like_pdf(path):
    """PDF by content, not by extension: a PNG named .pdf is still an image."""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(1024)
            return head.lstrip().startswith(b'%PDF-')
    except OSError:
        return path.lower().endswith('.pdf')


def main():
    ap = argparse.ArgumentParser(
        description='Apple Vision OCR for PDFs and images (macOS).',
        epilog='Reading order: blocks of one visual line are joined by a tab.')
    ap.add_argument('files', nargs='+', help='PDF or image files')
    ap.add_argument('--workers', type=_positive_int, default=None,
                    help='parallel rendering threads for PDFs (default: min(4, CPUs); '
                         'Vision calls themselves are serialized)')
    ap.add_argument('--dpi', type=_positive_int, default=DEFAULT_DPI)
    ap.add_argument('--force-ocr', action='store_true',
                    help='OCR every selected page, ignore its text layer')
    ap.add_argument('--pages', default=None,
                    help="pages/frames to process, 1-based, e.g. '1-5,9'")
    ap.add_argument('--custom-words', default=None,
                    help='comma-separated vocabulary for Vision (КС-2, СМР, names)')
    ap.add_argument('--auto-lang', action='store_true',
                    help='let Vision detect the page language itself')
    ap.add_argument('--normalize', action='store_true',
                    help='additionally clean NBSP, №/Nº and ООО-prefix (decimal commas are already default)')
    ap.add_argument('--raw', action='store_true',
                    help='disable reading order and text fixes (raw Vision blocks/text)')
    ap.add_argument('--json', action='store_true',
                    help='emit JSON: per-page text or blocks with bboxes')
    ap.add_argument('--password', default=os.environ.get('VISION_OCR_PASSWORD'),
                    help='password for encrypted PDFs (prefer the VISION_OCR_PASSWORD env var)')
    ap.add_argument('--searchable-pdf', metavar='OUT.pdf',
                    help='write a searchable PDF with invisible Vision text and exit')
    ap.add_argument('--hocr', metavar='OUT.hocr',
                    help='with --searchable-pdf: also write hOCR HTML')
    ap.add_argument('--page-timeout', type=_nonnegative_float, default=0.0,
                    help='per-page watchdog for PDFs (seconds; 0=off): each page runs in its own child, hung page is isolated')
    ap.add_argument('--timeout', type=_nonnegative_float, default=180.0,
                    help='per-file watchdog timeout in seconds (default 180; 0 disables); '
                         'a hung Vision worker is killed and retried once')
    ap.add_argument('--version', action='version',
                    version=f'%(prog)s {__version__}')
    args = ap.parse_args()
    words = [w.strip() for w in (args.custom_words or '').split(',') if w.strip()]
    vkw = dict(custom_words=words or None, auto_detect_language=args.auto_lang)
    if args.hocr and not args.searchable_pdf:
        ap.error('--hocr requires --searchable-pdf OUT.pdf')
    if args.searchable_pdf:
        if args.page_timeout > 0:
            ap.error('--page-timeout applies to text/--json mode, not --searchable-pdf')
        if len(args.files) != 1:
            ap.error('--searchable-pdf requires exactly one PDF input')
        try:
            res = make_searchable_pdf(
                args.files[0], args.searchable_pdf, dpi=args.dpi,
                workers=args.workers, force_ocr=args.force_ocr, pages=args.pages,
                languages=None, custom_words=words or None,
                auto_detect_language=args.auto_lang, password=args.password,
                hocr_path=args.hocr)
        except Exception as exc:  # noqa: BLE001
            msg = f'ERROR {args.files[0]}: {exc}'
            print(msg, file=sys.stderr)
            if args.json:
                print(json.dumps([{'schema_version': '1.0', 'file': args.files[0],
                                   'error': str(exc)}], ensure_ascii=False, indent=2))
            sys.exit(1)
        if args.json:
            print(json.dumps([{'schema_version': '1.0', 'file': res['file'],
                               'searchable_pdf': res}], ensure_ascii=False, indent=2))
        else:
            print(res['output'])
        if args.hocr:
            print(res.get('hocr', args.hocr), file=sys.stderr)
        sys.exit(0)

    if platform.system() != 'Darwin':
        sys.exit('Apple Vision is available on macOS only.')

    if (args.json and (args.normalize or args.raw)
            and os.environ.get('VISION_OCR_CHILD') != '1'):
        print('note: --normalize/--raw apply to text output only; '
              'ignored with --json (use the CLI text mode or normalize blocks yourself)',
              file=sys.stderr)
    if args.page_timeout > 0 and os.environ.get('VISION_OCR_CHILD') != '1':
        _main_pages(args)
    if args.timeout > 0 and os.environ.get('VISION_OCR_CHILD') != '1':
        _main_isolated(args)

    payload = []
    errors = []
    for f in args.files:
        is_pdf = _looks_like_pdf(f)
        try:
            if is_pdf:
                pages = ocr_pdf_pages(f, dpi=args.dpi, workers=args.workers,
                                      force_ocr=args.force_ocr, pages=args.pages,
                                      password=args.password, **vkw)
                rendered = []
                for page_no, kind, body in pages:
                    if kind == 'blocks':
                        if args.json:
                            rendered.append({'page': page_no, 'blocks': body})
                        else:
                            lines = ([b['text'] for b in body] if args.raw
                                     else reading_order(body))
                            text = '\n'.join(lines)
                            if args.normalize:
                                text = normalize_ocr_text(text)
                            elif not args.raw:
                                text = fix_decimal_commas(text)
                            rendered.append(f'--- page {page_no} ---\n' + text)
                    elif args.json:
                        key = 'error' if kind == 'error' else 'text'
                        rendered.append({'page': page_no, key: body})
                    else:
                        if args.normalize:
                            text = normalize_ocr_text(body)
                        elif not args.raw:
                            text = fix_decimal_commas(body)
                        else:
                            text = body
                        rendered.append(f'--- page {page_no} ---\n{text}')
                if args.json:
                    payload.append({'schema_version': '1.0', 'file': f, 'pages': rendered})
                else:
                    if len(args.files) > 1:
                        print(f'=== FILE: {f} ===')
                    print('\n\n'.join(rendered))
                    print()
            else:
                n_frames = image_frame_count(f)
                all_blocks = image_blocks_batch(f, pages=args.pages, **vkw)
                if args.json:
                    payload.append({'schema_version': '1.0', 'file': f, 'pages': [
                        {'page': idx, 'blocks': blocks}
                        for idx, blocks in all_blocks]})
                else:
                    multi = n_frames > 1
                    parts = []
                    for idx, blocks in all_blocks:
                        text = '\n'.join([b['text'] for b in blocks] if args.raw
                                         else reading_order(blocks))
                        if args.normalize:
                            text = normalize_ocr_text(text)
                        elif not args.raw:
                            text = fix_decimal_commas(text)
                        parts.append(f'--- page {idx} ---\n{text}' if multi else text)
                    if len(args.files) > 1:
                        print(f'=== FILE: {f} ===')
                    print('\n\n'.join(parts))
                    print()
        except Exception as e:  # keep going: one bad file must not kill the batch
            message = f'ERROR {f}: {e}'
            print(message, file=sys.stderr)
            errors.append(message)
            if args.json:
                payload.append({'schema_version': '1.0', 'file': f, 'error': str(e)})

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    has_page_error = any('error' in p or
                         any('error' in pg for pg in p.get('pages', []))
                         for p in payload)
    if errors or has_page_error:
        sys.exit(1)


if __name__ == '__main__':
    main()
