"""Кэш исходников: скачанное видео (ссылка или файл из Telegram) лежит SRC_KEEP_DAYS дней в DATA_DIR/sources.
Кнопка «🔁 Перерезать» и та же ссылка, присланная ещё раз, берут файл отсюда — без повторного скачивания.
Старше SRC_KEEP_DAYS (считая от последнего использования) и всё, что сверх SRC_CACHE_GB, удаляется само.
SRC_KEEP_DAYS=0 — кэш выключен, как раньше: исходник удаляется вместе с задачей."""
import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path

import numpy as np

from . import config as cfg

log = logging.getLogger(__name__)

ROOT = cfg.DATA_DIR / "sources"
RECUT = cfg.DATA_DIR / "recut"          # что перерезать под клипом, когда кнопки YouTube нет
KEEP_DAYS = cfg._float("SRC_KEEP_DAYS", 3)
MAX_GB = cfg._float("SRC_CACHE_GB", 20)
DONE = "done.txt"                       # есть только у полностью скачанного исходника; внутри — имя файла
PARTIAL_DAYS = 1                        # недокачанное (обрыв, отмена) держим сутки — вдруг пришлют снова
IN_USE: set[str] = set()                # ключи, которые прямо сейчас режутся


def on() -> bool:
    return KEEP_DAYS > 0


def key_for(kind: str, ident: str) -> str:
    return hashlib.sha1(f"{kind}:{ident.strip()}".encode()).hexdigest()[:16]


def dir_for(key: str) -> Path:
    d = ROOT / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def lookup(key: str) -> Path | None:
    """Готовый исходник из кэша или None. Использование продлевает ему жизнь."""
    if not on():
        return None
    d = ROOT / key
    try:
        src = d / (d / DONE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not src.is_file() or src.stat().st_size == 0:
        return None
    os.utime(d / DONE)
    return src


ORIGIN = "origin.json"


def mark_done(key: str, src: Path, origin: dict | None = None):
    """origin — откуда видео ({"url": …} или {"tg": file_id, "name": …}): для «ещё клипов» из 💾 Хранилища."""
    (ROOT / key / DONE).write_text(src.name, encoding="utf-8")
    if origin:
        (ROOT / key / ORIGIN).write_text(json.dumps(origin, ensure_ascii=False), encoding="utf-8")


def _size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def cleanup(protect: set[str] = frozenset()):
    """Удаляет старое и лишнее. protect — папки (полный путь), которые сейчас нужны сессиям."""
    now = time.time()
    if RECUT.is_dir():
        for f in RECUT.glob("*.json"):
            if now - f.stat().st_mtime > max(KEEP_DAYS, 1) * 86400:
                f.unlink(missing_ok=True)
    if not ROOT.is_dir():
        return
    # IN_USE меняет бот в своём потоке, а чистка идёт в отдельном — берём снимок (tuple копирует атомарно)
    busy = set(protect) | {str((ROOT / k).resolve()) for k in tuple(IN_USE)}
    alive = []
    for d in ROOT.iterdir():
        try:
            if not d.is_dir() or str(d.resolve()) in busy:
                continue
            done = d / DONE
            age = now - (done.stat().st_mtime if done.exists() else d.stat().st_mtime)
            limit = (KEEP_DAYS if done.exists() else PARTIAL_DAYS) * 86400
            if not on() or age > limit:
                if d.name in IN_USE:   # задача взяла его, пока шла чистка
                    continue
                shutil.rmtree(d, ignore_errors=True)
                log.info("кэш исходников: удалил %s", d.name)
            else:
                alive.append((age, _size(d), d))
        except Exception as e:
            log.warning("кэш исходников %s: %s", d, e)
    total = sum(s for _, s, _ in alive)
    for age, size, d in sorted(alive, key=lambda x: -x[0]):   # сначала самые давние
        if total <= MAX_GB * 2 ** 30:
            break
        if d.name in IN_USE:
            continue
        shutil.rmtree(d, ignore_errors=True)
        total -= size
        log.info("кэш исходников больше %.0f ГБ — удалил %s", MAX_GB, d.name)


def save_recut(rid: str, info: dict):
    RECUT.mkdir(parents=True, exist_ok=True)
    (RECUT / f"{rid}.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")


def load_recut(rid: str) -> dict | None:
    try:
        return json.loads((RECUT / f"{rid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------- результаты анализа и использованные моменты (рядом с исходником) ----------
ANALYSIS = "analysis.json"
USED = "used.json"
_ARRAYS = ("loud", "motion", "score")


def cached_dir(src: Path) -> Path | None:
    """Папка кэша, если исходник лежит в кэше (иначе анализ и учёт моментов не храним)."""
    try:
        d = Path(src).resolve().parent
        return d if on() and d.parent == ROOT.resolve() else None
    except OSError:
        return None


def _sig(src: Path, extra: dict) -> dict:
    stt = Path(src).stat()
    return {"size": stt.st_size, "mtime": int(stt.st_mtime), **extra}


def _jsonable(x):
    if isinstance(x, np.ndarray):
        return x.tolist()
    if isinstance(x, (np.floating, np.integer)):
        return x.item()
    if isinstance(x, tuple):
        return list(x)
    raise TypeError(type(x))


def save_analysis(src: Path, extra: dict, A: dict):
    d = cached_dir(src)
    if not d:
        return
    try:
        (d / ANALYSIS).write_text(json.dumps({"sig": _sig(src, extra), "A": A}, default=_jsonable,
                                             ensure_ascii=False), encoding="utf-8")
    except Exception as e:   # кэш — не обязателен
        log.warning("анализ не сохранён: %s", e)


def load_analysis(src: Path, extra: dict) -> dict | None:
    """Готовый анализ, если исходник тот же и настройки, влияющие на анализ, те же."""
    d = cached_dir(src)
    if not d:
        return None
    try:
        data = json.loads((d / ANALYSIS).read_text(encoding="utf-8"))
        if data.get("sig") != json.loads(json.dumps(_sig(src, extra), default=_jsonable)):
            return None
        A = data["A"]
    except (OSError, ValueError, KeyError):
        return None
    for k in _ARRAYS:
        if k in A:
            A[k] = np.asarray(A[k], dtype=float)
    if isinstance(A.get("letterbox"), list):
        A["letterbox"] = tuple(A["letterbox"])
    return A


def used_spans(src: Path) -> list[tuple[float, float]]:
    d = cached_dir(src)
    if not d:
        return []
    try:
        return [(float(a), float(b)) for a, b in json.loads((d / USED).read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return []


def add_used(src: Path, spans):
    d = cached_dir(src)
    if not d or not spans:
        return
    cur = used_spans(src)
    cur += [(float(a), float(b)) for a, b in spans if (float(a), float(b)) not in cur]
    (d / USED).write_text(json.dumps(cur), encoding="utf-8")


def overlap_share(a: float, b: float, spans) -> float:
    """Какая доля отрезка [a, b] уже занята отрезками spans (0..1)."""
    if b <= a:
        return 0.0
    hit = sorted((max(a, s), min(b, e)) for s, e in spans if e > a and s < b)
    total, end = 0.0, a
    for s, e in hit:
        s = max(s, end)
        if e > s:
            total += e - s
            end = e
    return total / (b - a)


def listing() -> list[dict]:
    """Что лежит в кэше: ключ, название, размер, когда трогали, сколько кусков уже нарезано, откуда."""
    out = []
    if not ROOT.is_dir():
        return out
    for d in ROOT.iterdir():
        done = d / DONE
        if not d.is_dir() or not done.exists():
            continue
        try:
            title = (d / "title.txt").read_text(encoding="utf-8").strip() if (d / "title.txt").exists() else ""
            origin = json.loads((d / ORIGIN).read_text(encoding="utf-8")) if (d / ORIGIN).exists() else {}
            src = d / done.read_text(encoding="utf-8").strip()
            out.append({"key": d.name, "title": title or origin.get("name") or origin.get("url") or d.name,
                        "bytes": _size(d), "ts": done.stat().st_mtime, "origin": origin,
                        "used": len(used_spans(src)) if src.exists() else 0})
        except Exception as e:
            log.warning("кэш %s: %s", d, e)
    return sorted(out, key=lambda x: -x["ts"])


def remove(key: str) -> bool:
    d = ROOT / key
    if not d.is_dir() or key in IN_USE or "/" in key or ".." in key:
        return False
    shutil.rmtree(d, ignore_errors=True)
    return True


def patch_analysis(src: Path, **upd):
    """Поправить сохранённый анализ (например, «это не тот фильм»), не трогая подпись."""
    d = cached_dir(src)
    if not d or not (d / ANALYSIS).exists():
        return
    try:
        data = json.loads((d / ANALYSIS).read_text(encoding="utf-8"))
        data["A"].update(upd)
        (d / ANALYSIS).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError, KeyError) as e:
        log.warning("анализ не поправлен: %s", e)
