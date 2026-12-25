#!/usr/bin/env python3
"""Покадровый OCR видеоряда: сбор текста с видео (macOS).

Vision умеет распознавать текст только на изображениях, поэтому видео
раскладывается на кадры с шагом `--every` секунд (ffmpeg, а без него —
нативный AVAssetImageGenerator через `video_frames.swift`), каждый кадр
читается `vision_ocr` (Apple Vision, ru-RU + en-US, Accurate). Повторяющиеся
подряд кадры (тот же текст) по умолчанию склеиваются; `--all-frames` печатает
каждый кадр, `--unique-lines` — только новые строки по всему видео.

    python3 video_ocr.py lecture.mp4 --every 2
    python3 video_ocr.py call.mov --every 0.5 --start 10 --end 60 --normalize
    python3 video_ocr.py screen.mp4 --every 1 --json > frames.json
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _SKILL_DIR)

import vision_ocr  # noqa: E402

_SRC = os.path.join(_HERE, 'video_frames.swift')
_CACHE_DIR = os.path.join(os.path.expanduser('~'), '.cache', 'apple-vision-pdf-ocr')
_BIN = os.path.join(_CACHE_DIR, 'video_frames_bin')
VIDEO_EXT = ('.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.mpg', '.mpeg',
             '.3gp', '.ts')


def _hms(seconds):
    cs = int(round(max(0.0, float(seconds)) * 100))
    h = cs // 360000
    m = (cs % 360000) // 6000
    return f'{h:d}:{m:02d}:{(cs % 6000) / 100:05.2f}'


def _flat(text):
    return ' '.join(text.replace('\u00a0', ' ').split())


def ensure_av_binary(rebuild=False):
    """Скомпилировать AVFoundation-извлекатель кадров (fallback без ffmpeg)."""
    if not os.path.exists(_SRC):
        raise RuntimeError('video_frames.swift is missing')
    if (not rebuild and os.path.exists(_BIN)
            and os.path.getmtime(_BIN) >= os.path.getmtime(_SRC)):
        return _BIN
    os.makedirs(_CACHE_DIR, exist_ok=True)
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix='video_frames_bin_', suffix='.tmp',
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


def _ffprobe_duration(video):
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=nw=1:nk=1', video],
            capture_output=True, text=True, timeout=60)
        return float(out.stdout.strip())
    except Exception:
        return None


def _extract_ffmpeg(video, outdir, every, start, end):
    """Кадры через ffmpeg: сетка шага от start; возвращает [(t, path)]."""
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error']
    if start and start > 0:
        cmd += ['-ss', f'{start:.3f}']
    cmd += ['-i', video]
    span = None
    if end is not None:
        span = max(0.05, end - (start or 0))
        cmd += ['-t', f'{span:.3f}']
    cmd += ['-vf', f'fps=1/{every:.6f}',
            os.path.join(outdir, 'frame_%06d.png')]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    files = sorted(f for f in os.listdir(outdir) if f.endswith('.png'))
    if res.returncode != 0 and not files:
        raise RuntimeError('ffmpeg failed: ' + (res.stderr or '').strip()[:300])
    return [((start or 0.0) + i * every, os.path.join(outdir, name))
            for i, name in enumerate(files)]


def _extract_avfoundation(video, outdir, every, start, end):
    binary = ensure_av_binary()
    cmd = [binary, os.path.abspath(video), outdir, f'{start or 0:.3f}',
           f'{end:.3f}' if end is not None else '0', f'{every:.6f}']
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:300] or 'video_frames_bin failed')
    data = json.loads(res.stdout or '{"frames": []}')
    return [(float(fr['t']), os.path.join(outdir, fr['file']))
            for fr in data.get('frames', [])]


def extract_frames(video, outdir, every=1.0, start=0.0, end=None, engine='auto'):
    """Извлечь кадры видео с шагом every секунд → [(t_sec, png_path)]."""
    engine = engine if engine in ('ffmpeg', 'avfoundation') else (
        'ffmpeg' if shutil.which('ffmpeg') else 'avfoundation')
    if engine == 'ffmpeg':
        return _extract_ffmpeg(video, outdir, every, start, end)
    return _extract_avfoundation(video, outdir, every, start, end)


def ocr_video(path, every=1.0, start=0.0, end=None, engine='auto',
              workers=1, languages=None, custom_words=None,
              auto_detect_language=False, normalize=False, keep=False):
    """Покадровый OCR видео → список dict(t, text, blocks?).

    Кадры извлекаются во временную папку (можно сохранить `--keep-frames`),
    читаются Apple Vision; повтор подряд идемпотентен по времени: макс.
    1 кадр на `every` секунд. Если кадров нет (пустое видео/неверный
    диапазон) — RuntimeError, а не тихий пустой результат.
    """
    outdir = tempfile.mkdtemp(prefix='video_ocr_')
    if keep:
        print(f'# frames kept: {outdir}', file=sys.stderr)
    kw = dict(languages=languages, custom_words=custom_words,
              auto_detect_language=auto_detect_language)
    try:
        frames = extract_frames(path, outdir, every, start, end, engine)
        if not frames:
            raise RuntimeError(f'no frames extracted from {path} '
                               f'(start={start}, end={end}, every={every})')
        results = []
        def _one(item):
            t, frame_path = item
            try:
                blocks = vision_ocr.image_blocks(frame_path, **kw)
                text = '\n'.join(vision_ocr.reading_order(blocks))
                if normalize:
                    text = vision_ocr.normalize_ocr_text(text)
                return t, text, blocks
            except Exception as e:                     # noqa: BLE001
                return t, f'[OCR ERROR: {e}]', []
        if workers and workers > 1 and len(frames) > 1:
            from concurrent.futures import ThreadPoolExecutor
            # Vision calls are serialized inside vision_ocr (_VISION_LOCK);
            # threads here only overlap image decoding/encoding of PNG frames.
            with ThreadPoolExecutor(max_workers=min(workers, 16)) as ex:
                done = list(ex.map(_one, frames))
        else:
            done = [_one(fr) for fr in frames]
        for t, text, blocks in done:
            results.append({'t': round(t, 3), 'time': _hms(t),
                            'text': text, 'blocks': blocks})
        return results
    finally:
        if not keep:
            shutil.rmtree(outdir, ignore_errors=True)


def select_output(results, dedupe=True, unique_lines=False, keep_empty=False):
    """Отбор кадров для печати: склейка повторов, только новые строки."""
    out = []
    seen_lines = set()
    last_key = None
    for item in results:
        text = _flat(item['text'])
        if not text and not keep_empty:
            continue
        if dedupe:
            key = text.lower()
            if key == last_key:
                continue
            last_key = key
        if unique_lines:
            new_lines = []
            for line in (l.strip() for l in item['text'].splitlines()):
                if not line:
                    continue
                k = line.lower()
                if k not in seen_lines:
                    seen_lines.add(k)
                    new_lines.append(line)
            if not new_lines:
                continue
            item = dict(item, text='\n'.join(new_lines))
        out.append(item)
    return out


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('videos', nargs='+', help='видеофайлы (mp4/mov/m4v/avi/mkv/...)')
    ap.add_argument('--every', type=float, default=1.0,
                    help='шаг между кадрами, секунд (по умолчанию 1.0)')
    ap.add_argument('--start', type=float, default=0.0, help='начало, секунд')
    ap.add_argument('--end', type=float, default=None, help='конец, секунд')
    ap.add_argument('--workers', type=int, default=1,
                    help='потоков OCR (по умолчанию 1; Vision лучше 2–4)')
    ap.add_argument('--engine', choices=['auto', 'ffmpeg', 'avfoundation'],
                    default='auto',
                    help='извлечение кадров: ffmpeg или AVFoundation (Swift)')
    ap.add_argument('--all-frames', action='store_true',
                    help='печатать каждый кадр, не склеивать повторы подряд')
    ap.add_argument('--unique-lines', action='store_true',
                    help='печатать только новые строки (по всему видео)')
    ap.add_argument('--keep-empty', action='store_true',
                    help='печатать и кадры без текста')
    ap.add_argument('--custom-words', default=None)
    ap.add_argument('--auto-lang', action='store_true')
    ap.add_argument('--normalize', action='store_true')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--keep-frames', action='store_true',
                    help='не удалять извлечённые кадры (напечатает путь)')
    a = ap.parse_args()
    if a.every <= 0:
        ap.error(f'--every must be > 0, got {a.every}')
    if a.start < 0:
        ap.error(f'--start must be >= 0, got {a.start}')
    if a.end is not None and a.end <= a.start:
        ap.error(f'--end ({a.end}) must be greater than --start ({a.start})')
    if a.workers < 1:
        ap.error(f'--workers must be >= 1, got {a.workers}')
    words = [w.strip() for w in (a.custom_words or '').split(',') if w.strip()]
    started = time.time()
    payload = []
    exit_code = 0
    for video in a.videos:
        try:
            results = ocr_video(
                video, every=a.every, start=a.start, end=a.end,
                engine=a.engine, workers=a.workers, custom_words=words or None,
                auto_detect_language=a.auto_lang, normalize=a.normalize,
                keep=a.keep_frames)
            shown = select_output(results, dedupe=not a.all_frames,
                                  unique_lines=a.unique_lines,
                                  keep_empty=a.keep_empty)
            if a.json:
                payload.append({'file': video, 'every': a.every,
                                'frames': [{'t': r['t'], 'time': r['time'],
                                            'text': r['text']}
                                           for r in shown]})
            else:
                if len(a.videos) > 1:
                    print(f'=== FILE: {video} ===')
                for r in shown:
                    print(f"--- t={r['time']} ({r['t']:.2f}s) ---")
                    print(r['text'] if r['text'] else '—')
                print()
        except Exception as e:                         # noqa: BLE001
            message = f'ERROR {video}: {e}'
            print(message, file=sys.stderr)
            exit_code = 1
            if a.json:
                payload.append({'file': video, 'error': str(e)})
    if a.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    print(f'# {time.time() - started:.1f} с', file=sys.stderr)
    sys.exit(exit_code)


if __name__ == '__main__':
    main()
