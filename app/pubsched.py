"""Равномерная выкладка: у каждого канала своя норма «роликов в сутки», ролики выходят через равные
промежутки круглые сутки, каналы сдвинуты на половину промежутка. Здесь только расчёты (без Telegram и
файлов), чтобы их можно было проверить тестами."""
from __future__ import annotations

RATES = (5, 8, 10, 12, 15)
DEFAULT_RATE = 10
QUIET = (1, 7)   # тихие часы по местному времени: [с, до) — промежуток вдвое больше


def interval(rate: int, quiet: bool = False, hour: int = 12) -> float:
    """Секунд между роликами одного канала."""
    rate = max(1, int(rate or DEFAULT_RATE))
    gap = 86400 / rate
    if quiet and QUIET[0] <= hour < QUIET[1]:
        gap *= 2
    return gap


def first_slot(chan: str, now: float, others: dict, rate: int) -> float:
    """Когда выпустить первый ролик канала, у которого ещё нет расписания: сразу, но не ближе
    половины промежутка к ближайшему слоту другого канала — чтобы не выходили одновременно."""
    gap = interval(rate)
    half = gap / 2
    t = now
    for c, ts in others.items():
        if c == chan or not ts:
            continue
        # у другого канала есть следующий слот ts и прошлый (ts − промежуток) — встаём посередине
        for slot in (ts - gap, ts):
            if abs(slot - t) < half:
                t = slot + half
    return t


def order(items: list, meta_of) -> list:
    """Порядок выхода: сначала клипы кампаний (пока идёт учёт просмотров), потом остальные —
    в порядке очереди. Сортировка устойчивая: части одной сцены фильма не перемешиваются."""
    return sorted(items, key=lambda it: 0 if meta_of(it[0]).get("camp") else 1)


def due(chan: str, now: float, nxt: dict, paused: bool, limit_until: float, busy: bool) -> bool:
    """Пора ли выпускать ролик этого канала."""
    if paused or busy or (limit_until and limit_until > now):
        return False
    return nxt.get(chan, 0) <= now


def stock_days(count: int, rate: int) -> float:
    return count / max(1, int(rate or DEFAULT_RATE))
