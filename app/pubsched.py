"""Выкладка волнами: в заданное время (по умолчанию 12:00 и 19:00) у каждого канала выходит пачка из N роликов
(по умолчанию 5) через равный шаг (20 мин). Между волнами — тишина. Здесь только расчёты (без Telegram и
файлов), чтобы их можно было проверить тестами."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

DEFAULT_TIMES = "1200-1900"
DEFAULT_N = 5
DEFAULT_GAP = 20                 # минут между роликами внутри волны
GRACE = 60 * 60                  # сколько ещё можно доложить ролики волны после её последнего слота
N_STEPS = (3, 4, 5, 6, 8, 10)
GAP_STEPS = (10, 15, 20, 30, 45)
TIME_PRESETS = ("1200-1900", "1100-1800", "1300-2000", "1000-1500-2000", "1800")


def parse_times(s) -> list:
    """«1200-1900», «12:00,19:00» или «12 19» → [(12, 0), (19, 0)]; мусор отбрасывается."""
    out = set()
    for part in re.split(r"[,;\s\-]+", str(s or "")):
        p = part.strip()
        try:
            if ":" in p:
                h, m = (int(x) for x in p.split(":"))
            elif p.isdigit() and len(p) in (3, 4):
                h, m = int(p[:-2]), int(p[-2:])
            elif p.isdigit():
                h, m = int(p), 0
            else:
                continue
        except ValueError:
            continue
        if 0 <= h < 24 and 0 <= m < 60:
            out.add((h, m))
    return sorted(out) or [(12, 0), (19, 0)]


def enc_times(times: list) -> str:
    """Для настроек и кнопок (в callback_data нельзя двоеточие): [(12, 0), (19, 0)] → «1200-1900»."""
    return "-".join(f"{h:02d}{m:02d}" for h, m in times)


def fmt_times(times: list) -> str:
    return ", ".join(f"{h:02d}:{m:02d}" for h, m in times)


def _starts(now: datetime, times: list, back: int = 1, ahead: int = 3) -> list:
    base = now.replace(second=0, microsecond=0)
    return sorted(base.replace(hour=h, minute=m) + timedelta(days=d)
                  for d in range(-back, ahead) for h, m in times)


def current_wave(now: datetime, times: list, n: int, gap: int):
    """Волна, в окне которой мы сейчас: от её начала до последнего слота + GRACE. Иначе None."""
    for w in reversed(_starts(now, times)):
        if w <= now:
            return w if now < w + timedelta(minutes=(n - 1) * gap, seconds=GRACE) else None
    return None


def wave_key(w: datetime) -> str:
    return w.strftime("%Y-%m-%d %H:%M")


def sent_in(state: dict, w) -> int:
    return int((state or {}).get("sent", 0)) if w is not None and (state or {}).get("wave") == wave_key(w) else 0


def due(now: datetime, state: dict, times: list, n: int, gap: int):
    """Пора ли выпускать следующий ролик канала. Возвращает ключ волны или None.
    Слоты привязаны к началу волны (12:00, 12:20, …): опоздание не сдвигает остальные, но два ролика
    подряд не выходят ближе половины шага."""
    w = current_wave(now, times, n, gap)
    if w is None:
        return None
    k = sent_in(state, w)
    if k >= n or now < w + timedelta(minutes=k * gap):
        return None
    last = float((state or {}).get("last", 0)) if k else 0
    if last and now.timestamp() < last + gap * 30:
        return None
    return wave_key(w)


def after_send(state: dict, key: str, ts: float) -> dict:
    k = int(state.get("sent", 0)) if state.get("wave") == key else 0
    return {"wave": key, "sent": k + 1, "last": ts}


def give_back(state: dict) -> dict:
    """Ролик волны не вышел (лимит, не прошёл проверку) — слот возвращается волне."""
    s = dict(state or {})
    if s.get("sent"):
        s["sent"] = int(s["sent"]) - 1
        s["last"] = 0
    return s


def upcoming(now: datetime, state: dict, times: list, n: int, gap: int, count: int, not_before: float = 0,
             day: int = 0, today: int = 0) -> list:
    """Примерно когда выйдут следующие count роликов канала (datetime каждого).
    day — не больше стольких в сутки (0 — без предела), today — сколько из них сегодня уже вышло."""
    out, went = [], {now.date(): today}
    cursor = datetime.fromtimestamp(max(now.timestamp(), not_before), now.tzinfo)
    ahead = count // per_day(times, n, day) + 3
    for w in _starts(now, times, back=1, ahead=ahead):
        end = w + timedelta(minutes=(n - 1) * gap, seconds=GRACE)
        if end <= cursor:
            continue
        for i in range(sent_in(state, w), n):
            t = max(w + timedelta(minutes=i * gap), cursor)
            if t > end or day and went.get(t.date(), 0) >= day:
                break
            went[t.date()] = went.get(t.date(), 0) + 1
            out.append(t)
            cursor = t + timedelta(minutes=gap / 2)
            if len(out) >= count:
                return out
    return out


def sort_keys(items: list, meta_of, made_of) -> dict:
    """Ключ порядка каждого клипа. «ord» в данных клипа — место, которое владелец выбрал вручную."""
    metas = {it[0]: meta_of(it[0]) for it in items}
    made = {it[0]: made_of(it[0]) for it in items}
    group: dict = {}
    for c, m in metas.items():
        if m.get("series"):
            group[m["series"]] = min(group.get(m["series"], made[c]), made[c])
    out = {}
    for c, m in metas.items():
        t = group[m["series"]] if m.get("series") else made[c]
        out[c] = tuple(m.get("ord") or (0 if m.get("camp") else 1, -t, m.get("series") or "", m.get("part", 0)))
    for s in group:   # места сцены раздаём её частям по порядку: вторая часть никогда не выйдет раньше первой
        ids = sorted((c for c, m in metas.items() if m.get("series") == s), key=lambda c: (metas[c].get("part", 0), out[c]))
        out.update(zip(ids, sorted(out[c] for c in ids)))
    return out


def order(items: list, meta_of, made_of=None) -> list:
    """Порядок выхода: сначала клипы кампаний (пока идёт учёт просмотров), потом остальные.
    С made_of (время создания клипа) — от свежих к старым: новая нарезка не ждёт неделями за завалом.
    Части одной сцены фильма идут подряд и по порядку частей (время серии — по самой ранней части)."""
    if made_of is None:
        return sorted(items, key=lambda it: 0 if meta_of(it[0]).get("camp") else 1)
    keys = sort_keys(items, meta_of, made_of)
    return sorted(items, key=lambda it: keys[it[0]])


def per_day(times: list, n: int, day: int = 0) -> int:
    n = max(1, len(times) * n)
    return min(n, day) if day else n


def stock_days(count: int, daily: int) -> float:
    return count / max(1, int(daily))
