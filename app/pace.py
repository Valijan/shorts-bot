"""Темп киноканала: через неделю после включения дневного предела — одно сравнение просмотров владельцу.
Новые ролики меряем через 48 часов после выхода. Прежние так мерить уже поздно — у них просмотры на сейчас."""
import asyncio
import json
import logging
import re
import statistics
import time

from . import config as cfg
from . import earn, store, ui

log = logging.getLogger(__name__)
STATE = cfg.DATA_DIR / "kino-pace.json"   # {"start", "views": {id: [просмотры, через сколько часов]}, "done"}
AGE, LATE = 48, 60        # замер через столько часов после выхода; позже LATE — в сравнение не идёт
DAYS, NEED, BEFORE = 7, 5, 10


def published() -> list[tuple[str, float]]:
    """(id, когда вышел) кинороликов YouTube по журналу бота, от старых к новым."""
    out = {}
    try:
        lines = ui.PUBLOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for ln in lines:
        try:
            x = json.loads(ln)
        except ValueError:
            continue
        m = re.search(r"/shorts/([\w-]{6,})", x.get("url") or "")
        if m and x.get("ok") and x.get("plat") == "yt" and ui.pub_chan(x) == "kino":
            out.setdefault(m[1], float(x.get("ts") or 0))
    return sorted(out.items(), key=lambda v: v[1])


def _views(vid: str) -> int | None:
    try:
        v = earn._info(vid).get("views")
        return None if v is None else int(v)
    except Exception as e:
        log.warning("темп кино: просмотры %s: %s", vid, e)
        return None


def measure(now: float | None = None) -> dict:
    """Снять просмотры роликов, которым исполнилось 48 часов. Первый вызов запоминает начало недели."""
    now = now or time.time()
    st = store.read_json(STATE, {}) or {}
    st.setdefault("start", now)
    st.setdefault("views", {})
    if not st.get("done"):
        for vid, ts in published():
            age = (now - ts) / 3600
            if ts >= st["start"] and vid not in st["views"] and age >= AGE and (v := _views(vid)) is not None:
                st["views"][vid] = [v, round(age, 1)]
    store.write_json(STATE, st)
    return st


def report(st: dict) -> str:
    new = [v for v, age in st["views"].values() if age <= LATE]
    before = [vid for vid, ts in published() if ts < st["start"]][-BEFORE:]
    old = [v for vid in before if (v := _views(vid)) is not None]
    lines = ["🎥 <b>Киноканал: итог недели</b>", ""]
    if new:
        lines.append(f"Новые ролики через 48 часов после выхода: обычно {statistics.median(new):.0f} просмотров "
                     f"({len(new)} шт.)")
    else:
        lines.append("Новых роликов с замером пока нет.")
    if old:
        lines.append(f"{len(old)} роликов до изменения, просмотры на сейчас: обычно {statistics.median(old):.0f}")
    lines.append("")
    if len(new) < NEED:
        lines.append("Роликов с замером мало, вывод делать рано.")
    lines.append("Сравнение приблизительное: вместе с темпом поменялись монтаж и сами сцены, "
                 "поэтому доказать, что дело в темпе, оно не может.")
    cap = ui.day_cap("kino")
    lines.append(f"\nСейчас: {f'{cap} в день' if cap else 'без предела'}. Как дальше?")
    return "\n".join(lines)


async def tick(bot, now: float | None = None) -> bool:
    """Замеры и, когда прошла неделя, один отчёт. True — отчёт ушёл."""
    now = now or time.time()
    st = await asyncio.to_thread(measure, now)
    chat = ui.B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    if st.get("done") or now - st["start"] < DAYS * 86400 or not chat:
        return False
    text = await asyncio.to_thread(report, st)
    await bot.send_message(chat, text, reply_markup=ui.kb(
        [ui.Btn(text="Оставить 1", callback_data="ui:pace:1"), ui.Btn(text="2 в день", callback_data="ui:pace:2")]))
    store.write_json(STATE, {**st, "done": now})   # после отправки: не ушло — попробуем через час
    return True


async def loop(bot):
    while True:
        try:
            if (store.read_json(STATE, {}) or {}).get("done"):
                return
            await tick(bot)
        except Exception:
            log.exception("темп кино")
        await asyncio.sleep(3600)
