"""Решения по клипам и план выхода: одна логика для мини-приложения и для чата."""
import asyncio
import html
import logging
import time
from datetime import timedelta

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardButton as Btn, WebAppInfo

from . import config as cfg
from . import panel, pieces, pubsched, store, tunnel, ui, verdict, ytupload

log = logging.getLogger(__name__)
FEED = cfg.DATA_DIR / "cards.json"   # одно сообщение «Ждут решения»: {"chat", "mid", "sig"}
HOLD_S = 10                          # столько секунд решение можно отменить; файл до этого цел
HOLD: dict = {}                      # клип → {"act", "task"}: решение принято, но ещё не выполнено
DIRTY: dict = {}                     # чат → когда туда пришёл новый клип, о котором ещё не сказали


FIXING: set = set()                  # клипы, перерезку которых прямо сейчас ставим в очередь
RECUTTING = "Клип перерезается: новый придёт на место этого"
FIX = {"tags": "Исправить: дописать теги", "recut": "Исправить: перерезать"}


class Refuse(Exception):
    """Действие невозможно; текст — причина для владельца."""


def on() -> bool:
    return ui.B.get_global().get("cards", "on") == "on"


def for_chat(chat: int) -> bool:
    """Клипы на решение идут карточками только владельцу в личку: в группе и у гостя всё как раньше."""
    return on() and panel._mine(chat)


def _save(cid: str, meta: dict):
    (ui.B.OUTBOX / f"{cid}.json").write_text(ui.json.dumps(meta, ensure_ascii=False))


# ---------- решения ----------

def pending() -> list[tuple[str, dict]]:
    """Клипы, ждущие решения, свежие первыми. Те, что могли уже выйти, решаются в чате: там ссылка на канал."""
    out = [(cid, m) for cid, m, state in ui.ready_clips()
           if state in ("wait", "ask", "adult") and not m.get("approved") and not m.get("yt_sent") and cid not in HOLD]
    return out[::-1]


def why_not(meta: dict) -> str:
    """Почему клип нельзя выложить; пусто — можно."""
    if meta.get("rights") == "block":
        return "YouTube заблокирует этот ролик: авторские права"
    if ui.ig_campaign(meta):
        return "Кампания разрешает только Instagram, а игры туда не идут"
    if ui.nowhere(meta):
        return ui.NO_GAME_IG
    if meta.get("content") == "movie" and (ban := ui.B.film_banned(ui.clip_film(meta.get("title", "")))):
        return f"«{ban}» в списке /banfilm"
    return ""


def _recutting(cid: str, meta: dict) -> str:
    return RECUTTING if cid in FIXING or ui.B.recutting(meta, cid) else ""


def info(cid: str, meta: dict) -> dict:
    ch = ui.B.meta_chan(meta)
    stop, v = why_not(meta) or _recutting(cid, meta), verdict.of(cid, meta)
    q = ui._q() + [[cid, 0]]
    pos = next((k for k, x in enumerate(ui.chan_queue(ch, q), 1) if x[0] == cid), 0)
    when = "" if stop or not pos else (_hold(ch) or f"выйдет {ui.eta(ch, pos)}")
    return {"id": cid, "title": ui._no_tags(meta.get("title") or "Клип"), "chan": ch, "name": ui.B.chan_name(ch),
            "when": when, "level": v["level"], "why": v["why"], "key": v["key"], "stop": stop,
            "hints": (["ИИ не отвечал — проверь название"] if meta.get("ai_lost") else []) + v["hints"], "fix": verdict.fixable(meta, cid), "longer": not stop and bool(ui.B.clip_room(cid, meta)),
            "cover": (ui.B.OUTBOX / f"{cid}.jpg").exists()}


def decide(bot, cid: str, act: str, chat: int, seen: str = ""):
    """Решение принято. Выполнится через HOLD_S секунд, до этого его можно отменить.
    seen — ключ оценки, которую владелец видел: с «Нельзя» выкладываем, только если он видел именно её."""
    meta = dict(pending()).get(cid)
    if meta is None:
        raise Refuse("Этот клип уже вышел, удалён или стоит в очереди")
    if act == "yes" and (stop := why_not(meta) or _recutting(cid, meta)):
        raise Refuse(stop)
    v = verdict.of(cid, meta)
    if act == "yes" and v["level"] == "red" and seen != v["key"]:
        raise Refuse("Оценка изменилась — «Нельзя»: " + "; ".join(v["why"][:2]))
    known = seen == v["key"] and ("all" if v["qa"] else "rights" if meta.get("rights") == "claim" else "")
    HOLD[cid] = {"act": act, "task": asyncio.create_task(_later(bot, cid, act, chat, known or ""))}


async def fix(bot, cid: str, chat: int) -> str:
    """Кнопка «Исправить». Возвращает, что сделано."""
    meta = dict(pending()).get(cid)
    if meta is None:
        raise Refuse("Этот клип уже вышел, удалён или стоит в очереди")
    if _recutting(cid, meta):
        raise Refuse(RECUTTING)
    what = verdict.fixable(meta, cid)
    if what == "tags" and verdict.own_tags(meta, sure=False):
        meta.pop("_ts", None)
        verdict.save_fixed(cid, meta)
        return "Теги стримера дописаны"
    if what != "recut":
        raise Refuse("Исправить это бот уже не может")
    if pieces.has(cid, meta):
        if not await recut(bot, cid, chat, meta, "Перережу этот момент заново"):
            raise Refuse("Не получилось поставить в очередь, попробуй ещё раз")
        return "Перережу заново, новый клип придёт на место этого"
    over = ui.B.recut_over(meta, meta["content"])
    uid, camp = _camp_owner(meta, chat)
    if uid:
        over["camp_force"] = camp
    FIXING.add(cid)   # задание встаёт в очередь не сразу: сначала сообщение в чат
    try:
        await ui.B.queue_recut(bot, chat, uid or meta.get("uid") or chat, meta, over, "этот кусок заново")
    finally:
        FIXING.discard(cid)
    return "Перережу заново, новый клип придёт на место этого"


def _camp_owner(meta: dict, chat: int) -> tuple[int, str]:
    """Режем с настройками того, у кого есть эта кампания; кампании больше нет — (0, …), стримера определит нарезка."""
    main, camp = next(iter(ui.cfg.ALLOWED_USERS), 0), meta.get("camp")
    return next((u for u in (meta.get("uid"), main, chat) if u and camp and camp in ui.B.get_camps(u)), 0), camp


async def recut(bot, cid: str, chat: int, meta: dict, why: str, add: float = 0) -> bool:
    """Поставить клип на перерезку из его куска."""
    # в мете кампании нет, а надпись на видео должна быть стримера — режем с его кампанией
    camp = meta.get("camp") or verdict._camp_by_label(meta, (meta.get("expect") or {}).get("label") or "")
    uid, camp = _camp_owner({**meta, "camp": camp}, chat)
    FIXING.add(cid)
    try:
        return await ui.B.queue_piece(bot, chat, uid or meta.get("uid") or chat, cid,
                                      {**meta, "camp": camp} if uid else meta, camp if uid else "", add, why)
    finally:
        FIXING.discard(cid)


async def longer(bot, cid: str, chat: int) -> str:
    """Кнопка «Длиннее»: тот же момент, но секунд на пятнадцать больше."""
    meta = dict(pending()).get(cid)
    if meta is None:
        raise Refuse("Этот клип уже вышел, удалён или стоит в очереди")
    if _recutting(cid, meta):
        raise Refuse(RECUTTING)
    if not ui.B.clip_room(cid, meta):
        raise Refuse("Длиннее уже не сделать: запаса записи больше нет")
    meta.pop("_ts", None)
    if not await recut(bot, cid, chat, meta, "Сделаю длиннее", pieces.STEP):
        raise Refuse("Не получилось поставить в очередь, попробуй ещё раз")
    return "Сделаю длиннее, новый клип придёт на место этого"


def undo(cid: str):
    x = HOLD.pop(cid, None)
    if not x:
        raise Refuse("Поздно: решение уже выполнено")
    x["task"].cancel()


async def _later(bot, cid: str, act: str, chat: int, known: str = ""):
    await asyncio.sleep(HOLD_S)
    HOLD.pop(cid, None)
    try:
        meta = dict(pending()).get(cid)
        if meta is None or act == "yes" and _recutting(cid, meta):   # за эти секунды клип решили в чате
            return
        if act == "yes":
            if known:   # замечания были на экране; остальное проверка перед выкладкой ещё остановит
                ui.allow(cid, qa=known == "all")
            await ui.pub_enqueue(bot, cid, chat, silent=True)
        else:
            await _delete(cid)
    except Exception:
        log.exception("решение по клипу %s", cid)


async def _delete(cid: str):
    ui._q_save([x for x in ui._q() if x[0] != cid])
    ui.drop_files(cid)


# ---------- план ----------

def _hold(ch: str) -> str:
    """Почему канал сейчас ничего не выкладывает; пусто — работает."""
    if ui.B.get_global().get(f"pause_{ch}") == "on":
        return "канал на паузе"
    return ui.yt_held(ch)


def _slots(ch: str, q: list) -> list:
    """Очереди канала так, как их выпускает расписание: (слот, клипы по порядку, сколько за волну)."""
    side = [x for x in q if ui.B.yt_chan(x[0]) == ch and ui.side_only(ui._meta(x[0]))]
    n = ui.wave_cfg()[1]
    return [(ch, ui.chan_queue(ch, q), n),
            (f"{ch}_side", pubsched.order(side, ui._meta, ui.made_ts), min(n, ui.SIDE_PER_WAVE))]


def _day(t, now) -> str:
    d = (t.date() - now.date()).days
    return "Сегодня" if d <= 0 else "Завтра" if d == 1 else t.strftime("%d.%m")


def _series(cid: str) -> str:
    return ui._meta(cid).get("series") or ""


def _row(cid: str, ch: str, **k) -> dict:
    m = ui._meta(cid)
    return {"id": cid, "title": ui._no_tags(m.get("title") or cid), "chan": ch,
            "cover": (ui.B.OUTBOX / f"{cid}.jpg").exists(), "ts": 0, "day": "", "time": "", "why": "",
            "where": "", "up": False, "down": False, "off": False, **k}


def plan() -> dict:
    """Что и когда выйдет. Время считает та же функция, по которой бот показывает и выпускает волны."""
    q, now, nxt = ui._q(), ui.now_local(), ui._next_load()
    times, _, gap = ui.wave_cfg()
    waves = ui.sched_mode() == "waves"
    busy = ui._busy_cids() - {None}
    items, free = [_row(c, ui.B.yt_chan(c), why="выкладывается сейчас") for c in busy if ui._meta(c)], []
    for x in ui._retry_load():
        if x[0] not in busy and (m := ui._meta(x[0])):
            items.append(_row(x[0], ui.B.meta_chan(m), why=f"лимит YouTube, повторю {ui._fmt_ts(x[2])}"))
    last = (now + timedelta(days=1)).date()
    for ch in ui.B.CHAN_ICON:
        hold = _hold(ch)
        for slot, mine, per in _slots(ch, q):
            mine = [x for x in mine if x[0] not in busy]
            side = slot != ch
            cap = 0 if side else ui.day_cap(ch)
            spare = 0 if side or not waves else pubsched.per_day(times, per, cap) * 2
            ts = pubsched.upcoming(now, ui._state(nxt, slot), times, per, gap, len(mine) + spare,
                                   0 if side else ytupload.limit_until(ch), cap, ui.day_sent(ch) if cap else 0
                                   ) if waves and (mine or spare) else []
            for i, (cid, _) in enumerate(mine):
                m = ui._meta(cid)
                why = (ui.side_off(m, ch) or ("канал на паузе" if hold == "канал на паузе" else "")) if side else hold
                t = ts[i] if i < len(ts) and not why else None
                items.append(_row(
                    cid, ch, off=True, why=why or ("" if t else "время пока неизвестно"),
                    where="только " + ", ".join(ui.PLAT_NAMES.get(p, p) for p in ui._side_left(m)) if side else "",
                    ts=t.timestamp() if t else 0, day=_day(t, now) if t else "", time=t.strftime("%H:%M") if t else "",
                    up=i > 0 and not _same(cid, mine[i - 1][0]),
                    down=i + 1 < len(mine) and not _same(cid, mine[i + 1][0])))
            if side or hold:
                continue
            prev = None
            for t in ts[len(mine):]:
                if t.date() > last:
                    break
                if prev is not None and t - prev <= timedelta(minutes=gap * 1.5):
                    free[-1]["n"] += 1
                else:
                    free.append({"chan": ch, "n": 1, "ts": t.timestamp(), "day": _day(t, now), "time": t.strftime("%H:%M")})
                prev = t
    items.sort(key=lambda x: (x["ts"] == 0, x["ts"]))
    stops = {ch: _hold(ch) or (f"лимит YouTube до {ui._fmt_ts(t)}" if (t := ytupload.limit_until(ch)) else "")
             for ch in ui.B.CHAN_ICON}
    return {"items": items, "free": free, "waves": waves,
            "hold": [{"chan": ch, "why": h} for ch, h in stops.items() if h]}


def _same(a: str, b: str) -> bool:
    return bool(_series(a)) and _series(a) == _series(b)


def move(cid: str, step: int):
    """Клип меняется местом с соседом: каждый получает ключ порядка другого, остальных это не касается."""
    if cid in ui._busy_cids():
        raise Refuse("Клип уже выкладывается")
    q = ui._q()
    for ch in ui.B.CHAN_ICON:
        for _, mine, _ in _slots(ch, q):
            ids = [x[0] for x in mine]
            if cid not in ids:
                continue
            i = ids.index(cid)
            j = i + (1 if step > 0 else -1)
            if not 0 <= j < len(ids):
                raise Refuse("Дальше двигать некуда")
            other = ids[j]
            if _same(cid, other):
                raise Refuse("Это части одной сцены, они выходят по порядку")
            keys = pubsched.sort_keys(mine, ui._meta, ui.made_ts)
            ids[i], ids[j] = other, cid
            new = {**keys, cid: keys[other], other: keys[cid]}
            if keys[cid] == keys[other]:   # одинаковые ключи: нумеруем всех с таким ключом в новом порядке
                new.update({c: (*keys[c], n) for n, c in enumerate(c for c in ids if keys[c] == keys[cid])})
            mates = {_series(cid), _series(other)} - {""}   # у частей сцены ключи общие — сохраняем их вместе
            for c in ids:
                if new[c] != keys[c] or c in (cid, other) or _series(c) in mates:
                    _save(c, {**ui._meta(c), "ord": list(new[c])})
            return
    raise Refuse("Клипа уже нет в плане")


def take_off(cid: str):
    """Снять с плана: клип возвращается в решения, файл цел."""
    if cid in ui._busy_cids():
        raise Refuse("Клип уже выкладывается")
    q = ui._q()
    if cid not in {x[0] for x in q}:
        raise Refuse("Клипа уже нет в плане")
    ui._q_save([x for x in q if x[0] != cid])
    meta = ui._meta(cid)
    meta.pop("ord", None)
    _save(cid, {**meta, "approved": False})


# ---------- чат ----------

def app_btn(text: str = "🎬 Клипы и план") -> Btn | None:
    url = tunnel.STATE["url"]
    return Btn(text=text, web_app=WebAppInfo(url=url + "/")) if url and on() else None


def new_clip(chat: int):
    DIRTY.setdefault(chat, time.time())


def feed_view(n: int, levels: str = ""):
    app = app_btn("🎬 Открыть")
    text = f"🎬 <b>Ждут решения: {n}</b>" + (f"\n{levels}" if levels else "")
    if not app and tunnel.STATE["why"]:
        text += "\nПриложение сейчас не открывается, решай здесь."
    return text, ui.kb(*([[app]] if app else []), [Btn(text="Показать в чате", callback_data="ui:card")])


async def _drop(bot, chat, mid):
    try:
        await bot.delete_message(chat, mid)
    except TelegramBadRequest:   # уже удалено или старше 48 часов: хотя бы убираем старое число и кнопки
        try:
            await bot.edit_message_text("Это сообщение устарело.", chat_id=chat, message_id=mid)
        except TelegramBadRequest:
            pass


async def feed_once(bot, owner: int = 0):
    """Одно сообщение «Ждут решения: N»: новое — когда нарезка закончена, прошлое удаляется."""
    d = store.read_json(FEED, {}) or {}
    n = len(pending()) if on() else 0
    if not n:
        DIRTY.clear()
        if d.get("mid"):
            store.write_json(FEED, {})
            await _drop(bot, d["chat"], d["mid"])
        return
    text, markup = feed_view(n, await asyncio.to_thread(verdict.counts))
    sig = panel.sig(text, markup)
    ready = [c for c, t in DIRTY.items() if not ui.B.STATE.get("job") or time.time() - t > 600]
    chat = ready[0] if ready else owner if not d else 0
    if chat and panel._mine(chat, owner):
        DIRTY.clear()
        msg = await bot.send_message(chat, text, reply_markup=markup, disable_notification=not ready)
        store.write_json(FEED, {"chat": chat, "mid": msg.message_id, "sig": sig})
        if d.get("mid"):
            await _drop(bot, d["chat"], d["mid"])
    elif d.get("mid") and d.get("sig") != sig:
        try:
            await bot.edit_message_text(text, chat_id=d["chat"], message_id=d["mid"], reply_markup=markup)
        except TelegramBadRequest as e:
            if panel._gone(e):   # владелец удалил сам — до новых клипов не повторяем
                d["mid"] = 0
        store.write_json(FEED, {**d, "sig": sig})


async def feed(bot, owner):
    while True:
        await asyncio.sleep(10)
        try:
            await feed_once(bot, owner())
        except Exception:
            log.exception("ждут решения")


def card_kb(cid: str, x: dict, sure: bool = False):
    """Кнопки карточки в чате. sure — владелец нажал «Выложить» на клипе с оценкой «Нельзя», переспрашиваем."""
    if sure:
        return ui.kb([Btn(text="⚠️ Выложить всё равно", callback_data=f"ui:card:yes:{cid}:{x['key']}")],
                     [Btn(text="Отмена", callback_data=f"ui:card:back:{cid}")])
    row = [Btn(text="🗑 Удалить", callback_data=f"ui:card:no:{cid}")]
    if not x["stop"]:
        row.insert(0, Btn(text="📤 Выложить", callback_data=f"ui:card:{'sure' if x['level'] == 'red' else 'yes'}:{cid}:{x['key']}"))
    fixes = [[Btn(text=f"🔧 {FIX[x['fix']]}", callback_data=f"ui:card:fix:{cid}")]] if x["fix"] else []
    if x.get("longer"):
        fixes.append([Btn(text="↔️ Длиннее", callback_data=f"ui:card:longer:{cid}")])
    return ui.kb(*fixes, row, [Btn(text="Позже ▸", callback_data=f"ui:card:next:{cid}")])


def card_text(x: dict, left: int) -> str:
    why = [f"• {html.escape(s[:95])}" for s in x["why"][:6]]
    if len(x["why"]) > 6:
        why.append(f"…и ещё {len(x['why']) - 6}")
    return "\n".join([f"<b>{html.escape(x['title'][:120])}</b>", html.escape(" · ".join(filter(None, [x["name"], x["when"]]))),
                      f"<b>{verdict.NAMES[x['level']]}</b>" + (": замечаний нет" if x["level"] == "green" else ""),
                      *why, *(f"💡 {html.escape(s[:110])}" for s in x["hints"][:1]),
                      *([RECUTTING] if x["stop"] == RECUTTING else []), f"Осталось: {left}"])


async def _redraw(msg, cid: str, sure: bool = False):
    """Карточка на том же месте, но с нынешней оценкой и кнопками под неё."""
    todo = pending()
    at = next((i for i, (c, _) in enumerate(todo) if c == cid), None)
    if at is None:
        return
    x = info(cid, todo[at][1])
    edit = {"caption": card_text(x, len(todo) - at)} if msg.caption is not None else {"text": card_text(x, len(todo) - at)}
    try:
        await (msg.edit_caption if "caption" in edit else msg.edit_text)(**edit, reply_markup=card_kb(cid, x, sure))
    except TelegramBadRequest:   # ничего не изменилось
        pass


async def chat_card(bot, chat: int, old: int = 0, start: str | None = None):
    """То же самое без приложения: один клип в чате, после решения на его месте следующий."""
    todo = pending()
    ids = [c for c, _ in todo]
    at = len(ids) if start == "" else ids.index(start) if start in ids else 0   # "" — дошли до конца
    if old:
        await _drop(bot, chat, old)
    if at >= len(todo):
        await bot.send_message(chat, "Решать больше нечего." if not todo else "Это все клипы, остальные ты отложил.",
                               disable_notification=True)
        return
    cid, meta = todo[at]
    x = info(cid, meta)
    cap = card_text(x, len(todo) - at)
    markup = card_kb(cid, x)
    try:
        await bot.send_video(chat, FSInputFile(ui.B.OUTBOX / f"{cid}.mp4"), caption=cap, supports_streaming=True,
                             request_timeout=600, reply_markup=markup, disable_notification=True)
    except (TelegramBadRequest, OSError) as e:   # великоват для Telegram — решить можно и по названию
        log.warning("карточка %s без видео: %s", cid, e)
        await bot.send_message(chat, cap, reply_markup=markup, disable_notification=True)


async def on_card(c, bot, parts: list):
    """Кнопки ui:card…"""
    act, cid = (parts[2], parts[3]) if len(parts) > 3 else ("", "")
    chat = c.message.chat.id
    if act in ("sure", "back") and (meta := dict(pending()).get(cid)):
        same = act == "back" or parts[4:5] == [verdict.of(cid, meta)["key"]]
        if same:
            await c.answer()
        else:   # подтверждают только то, что было на экране
            await c.answer("Оценка изменилась, посмотри причины ещё раз", show_alert=True)
        return await _redraw(c.message, cid, act == "sure" and same)
    if act in ("fix", "longer"):
        try:
            await c.answer(await (fix if act == "fix" else longer)(bot, cid, chat), show_alert=True)
        except Refuse as e:
            await c.answer(str(e)[:190], show_alert=True)
        return await _redraw(c.message, cid)
    ids = [x for x, _ in pending()]
    start = ([*ids, ""][ids.index(cid) + 1]) if cid in ids else None   # после решения — следующий, а не первый
    if act in ("yes", "no"):
        try:
            decide(bot, cid, act, chat, parts[4] if len(parts) > 4 else "")
        except Refuse as e:
            await c.answer(str(e)[:190], show_alert=True)
            if cid in ids:   # выложить нельзя, но удалить можно — клип остаётся на месте
                return await _redraw(c.message, cid)
        else:
            await c.answer("Поставлю в очередь" if act == "yes" else "Удалю")
    else:
        await c.answer()
    await chat_card(bot, chat, c.message.message_id if act else 0, start if act else None)
