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


def mark_done(key: str, src: Path):
    (ROOT / key / DONE).write_text(src.name, encoding="utf-8")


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
