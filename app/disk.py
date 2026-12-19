"""Место на диске перед скачиванием: файл до 2 ГБ плюс промежуточные файлы монтажа могут заполнить диск ПК.
Чистые расчёты отдельно от диска — их легко проверить тестами."""
import shutil
from pathlib import Path

from . import config as cfg

GB = 2 ** 30
MIN_FREE_GB = cfg._float("DISK_MIN_FREE_GB", 5.0)   # запас, который всегда оставляем свободным
FACTOR = 3   # исходник + промежуточные файлы монтажа + готовые клипы
FACTOR_HAVE = 2   # исходник уже на диске (кэш, локальный Bot API): только монтаж и клипы


def need(size: int, min_free_gb: float = MIN_FREE_GB, factor: int = FACTOR) -> int:
    """Сколько байт должно быть свободно, чтобы взяться за видео размером size (0 — размер неизвестен)."""
    return int(max(0, size or 0) * factor + min_free_gb * GB)


def shortage(free: int, size: int, min_free_gb: float = MIN_FREE_GB, factor: int = FACTOR) -> int:
    """Сколько байт не хватает (0 — хватает)."""
    return max(0, need(size, min_free_gb, factor) - free)


def _free(path: Path) -> int:
    p = Path(path)
    while not p.exists() and p != p.parent:   # папки задачи может ещё не быть — меряем ближайшую существующую
        p = p.parent
    return shutil.disk_usage(p).free


def ensure(path: Path, size: int = 0, cleanup=None, free_fn=_free, factor: int = FACTOR):
    """Хватит ли места под видео; если нет — один раз чистим кэш исходников и меряем снова.
    Не хватает и после чистки — RuntimeError с понятным текстом (свободно и нужно)."""
    if not shortage(free_fn(path), size, factor=factor):
        return
    if cleanup:
        try:
            cleanup()
        except Exception:
            pass
    free = free_fn(path)
    if shortage(free, size, factor=factor):
        raise RuntimeError(f"Мало места на диске: свободно {free / GB:.1f} ГБ, а для этого видео нужно около "
                           f"{need(size, factor=factor) / GB:.1f} ГБ. Удали лишнее (💾 Хранилище) и пришли видео снова.")
