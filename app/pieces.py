"""Кусок исходника рядом с клипом: тот же момент с запасом до и после, чтобы перерезать клип без новой ссылки."""
import logging
import shutil
import subprocess
from pathlib import Path

from . import config as cfg
from . import disk, media

log = logging.getLogger(__name__)
DIR = cfg.DATA_DIR / "pieces"
MARGIN = 30.0    # запас с каждой стороны, с
STEP = 15.0      # на столько «Длиннее» удлиняет клип
MIN_ROOM = 5.0   # меньше этого удлинять незачем — кнопки нет
MAX_LEN = 90.0   # предел без условия кампании
FREE_GB = 20.0   # свободно меньше — куски не копим: место нужнее новым видео
PAUSE = 0.35     # тишина между словами, на которой можно начать или закончить


def path(cid: str) -> Path:
    return DIR / f"{cid}.mp4"


def around(a: float, b: float, dur: float) -> tuple[float, float, tuple[float, float]]:
    """Что вырезать из записи под момент [a, b]: (начало, конец, где момент внутри куска)."""
    lo, hi = max(0.0, a - MARGIN), max(b, min(dur, b + MARGIN))
    return lo, hi, (a - lo, b - lo)


def _key_before(src: Path, t: float) -> float:
    """Ключевой кадр, с которого начнётся копия без перекодирования, если резать с t."""
    r = media.quiet(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                     "-show_entries", "frame=best_effort_timestamp_time", "-of", "csv=p=0",
                     "-read_intervals", f"{max(0.0, t - 15):.2f}%{t + 0.1:.2f}", str(src)], text=True)
    ks = []
    for ln in (r.stdout or "").splitlines():
        try:
            ks.append(float(ln.strip().strip(",")))
        except ValueError:
            continue
    ks = [k for k in ks if k <= t + 0.01]
    if not ks:
        raise RuntimeError("не нашёл ключевой кадр")
    return ks[-1]


def save(cid: str, src: Path, a: float, b: float) -> list | None:
    """Кладёт рядом с клипом [a, b] его кусок. Возвращает [начало, конец, откуда, докуда можно расширять]
    во времени куска; None — не сохранился, клип живёт без него."""
    out = path(cid)
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        if disk._free(DIR) < max(FREE_GB, disk.MIN_FREE_GB) * disk.GB:
            log.warning("кусок %s не сохраняю: мало места", cid)
            return None
        dur = media.probe(src)["duration"]
        lo, hi, _ = around(a, b, dur)
        off = 0.0
        if lo <= 0.5 and hi >= dur - 0.5:
            shutil.copy(src, out)
        else:
            off = _key_before(src, lo) if lo > 0 else 0.0
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{off:.3f}", "-i", str(src),
                            "-t", f"{hi - off:.2f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                            "-movflags", "+faststart", str(out)], check=True, capture_output=True, timeout=300)
        a, b, end = a - off, b - off, media.probe(out)["duration"]
        lo, hi = 0.0, max(b, end)
        for s, e in media.silent_spans(out):   # на вырезанный звук не расширяем
            if e <= a + 0.5:
                lo = max(lo, min(a, e))
            elif s >= b - 0.5:
                hi = min(hi, max(b, s))
        return [round(x, 2) for x in (a, b, lo, hi)]
    except Exception as e:
        log.warning("кусок %s не сохранился: %s", cid, e)
        drop(cid)
        return None


def drop(cid: str):
    try:
        path(cid).unlink(missing_ok=True)
    except OSError as e:   # занят — уберём при следующем старте
        log.warning("кусок %s не удалён: %s", cid, e)


def sweep(outbox: Path):
    """Куски, у которых больше нет клипа."""
    for f in DIR.glob("*.mp4") if DIR.exists() else []:
        if not (outbox / f"{f.stem}.json").exists():
            drop(f.stem)


def has(cid: str, meta: dict) -> bool:
    return bool(cid) and len(meta.get("piece") or []) == 4 and path(cid).exists()


def room(cid: str, meta: dict, limit: float) -> float:
    """На сколько секунд клип ещё можно удлинить; 0 — некуда."""
    if not has(cid, meta):
        return 0.0
    a, b, lo, hi = meta["piece"]
    left = min((a - lo) + (hi - b), limit - (b - a))
    return left if left >= MIN_ROOM else 0.0


def _pauses(segments: list, dur: float) -> list[tuple[float, float]]:
    ws = sorted((w["s"], w["e"]) for s in segments or [] for w in (s.get("words") or [{"s": s["s"], "e": s["e"]}]))
    out, end = [], 0.0
    for a, b in ws:
        if a - end >= PAUSE:
            out.append((end, a))
        end = max(end, b)
    return out + ([(end, dur)] if dur > end else [])


def _snap(t: float, lo: float, hi: float, pauses: list, start: bool) -> float:
    """Ближайшее к t место в паузе между lo и hi; паузы рядом нет — t."""
    best = None
    for a, b in pauses:
        if a <= t <= b:
            return t
        x = b - 0.15 if start else a + 0.15   # начать прямо перед словом, закончить сразу после слова
        less = x - t if start else t - x   # насколько клип станет короче задуманного
        if lo <= x <= hi and -4 <= less <= 1.5 and (best is None or abs(x - t) < abs(best - t)):
            best = x
    return t if best is None else best


def longer(piece: list, segments: list, limit: float, add: float = STEP) -> tuple[float, float]:
    """Новые границы: прежний момент целиком и около add секунд сверху, поровну с двух сторон."""
    a, b, lo, hi = piece
    left, right = a - lo, hi - b
    add = max(0.0, min(add, left + right, limit - (b - a)))
    before = min(left, max(add / 2, add - right))
    pauses = _pauses(segments, hi)
    s = _snap(a - before, max(lo, b - limit), a, pauses, True)
    end = min(hi, s + limit)
    e = _snap(min(end, b + add - before), b, end, pauses, False)
    return s, max(b, e)
