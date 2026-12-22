"""Тихая лента: живая «Главная» (закреплена и обновляется сама) и одно сообщение за день о вышедших клипах."""
import asyncio
import html
import logging
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from . import config as cfg
from . import store

log = logging.getLogger(__name__)

PANEL = cfg.DATA_DIR / "panel.json"   # {чат: {"pin": закреплённая Главная, "top": последняя открытая}}
DAY = cfg.DATA_DIR / "pubday.json"    # {чат: {"day", "mid", "items": [...], "warn": [...]}}
EVERY_BUSY, EVERY_IDLE = 15, 60       # как часто обновлять, с: пока режу или выкладываю / когда тихо
AWAY_BACK = 600                       # ушли с Главной в другой раздел — через столько секунд вернуть её на место
AWAY: dict[tuple, float] = {}         # (чат, сообщение) → когда там открыли другой раздел
LAST: dict[tuple, str] = {}           # (чат, сообщение) → что там сейчас написано
RETRY_PIN: dict[int, float] = {}      # чат, куда закрепить не вышло → когда пробовать снова
MAX_TEXT = 3800


def _load(path) -> dict:
    return store.read_json(path, {}) or {}


def _gone(e: Exception) -> bool:
    t = str(e).lower()
    return "not found" in t or "can't be edited" in t or "message_id_invalid" in t


async def nav(handler, event, data):
    """Нажатие под Главной: открыли другой раздел в том же сообщении — пока не затираем его обновлением."""
    msg = getattr(event, "message", None)
    if msg:
        key = (msg.chat.id, msg.message_id)
        if key[1] in (_load(PANEL).get(str(key[0])) or {}).values():
            LAST.pop(key, None)
            if event.data == "ui:home":
                AWAY.pop(key, None)
            else:
                AWAY[key] = time.time()
    return await handler(event, data)


async def open_home(m, view):
    """Главная по кнопке: новая внизу чата, прошлая открытая убирается, закреплённая остаётся."""
    text, markup = view()
    msg = await m.answer(text, reply_markup=markup, disable_web_page_preview=True)
    chat, d = msg.chat.id, _load(PANEL)
    st = d.setdefault(str(chat), {})
    old, st["top"] = st.get("top"), msg.message_id
    store.write_json(PANEL, d)
    LAST[(chat, msg.message_id)] = text
    if old:
        for x in (AWAY, LAST):
            x.pop((chat, old), None)
        try:
            await m.bot.delete_message(chat, old)
        except Exception:   # старше 48 часов Telegram удалить не даёт — хотя бы не показываем устаревшее
            try:
                await m.bot.edit_message_text("🏠 Главная — ниже, в последнем сообщении.", chat_id=chat, message_id=old)
            except Exception:
                pass


async def refresh(bot, view, owner: int = 0):
    """Один проход: закрепить Главную владельцу, если её нет, и обновить все живые Главные."""
    d = _load(PANEL)
    if owner and not (d.get(str(owner)) or {}).get("pin") and RETRY_PIN.get(owner, 0) <= time.time():
        text, markup = view()
        try:
            msg = await bot.send_message(owner, text, reply_markup=markup, disable_web_page_preview=True,
                                         disable_notification=True)
        except Exception as e:   # чат закрыт или бот заблокирован — не долбим каждую минуту
            RETRY_PIN[owner] = time.time() + 3600
            log.warning("Главная не закрепилась: %s", e)
        else:
            d = _load(PANEL)
            d.setdefault(str(owner), {})["pin"] = msg.message_id
            store.write_json(PANEL, d)
            LAST[(owner, msg.message_id)] = text
            try:
                await bot.pin_chat_message(owner, msg.message_id, disable_notification=True)
            except Exception as e:
                log.warning("закрепить Главную: %s", e)
    for chat, st in _load(PANEL).items():
        for kind, mid in list(st.items()):
            key = (int(chat), mid)
            if time.time() - AWAY.get(key, 0) < AWAY_BACK:
                continue
            AWAY.pop(key, None)
            text, markup = view()
            if LAST.get(key) == text:
                continue
            try:
                await bot.edit_message_text(text, chat_id=key[0], message_id=mid, reply_markup=markup,
                                            disable_web_page_preview=True)
                LAST[key] = text
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                if "not modified" in str(e):
                    LAST[key] = text
                elif _gone(e):   # сообщение удалили: закреплённое появится заново, открытое — забываем
                    d = _load(PANEL)
                    if (d.get(chat) or {}).get(kind) == mid:
                        d[chat].pop(kind)
                        store.write_json(PANEL, d)
                    LAST.pop(key, None)
                else:
                    log.warning("Главная: %s", e)


async def loop(bot, view, owner, busy):
    while True:
        try:
            await refresh(bot, view, owner())
        except Exception:
            log.exception("panel")
        await asyncio.sleep(EVERY_BUSY if busy() else EVERY_IDLE)


# ---------- одно сообщение за день: что вышло ----------

def day_text(x: dict) -> str:
    items = x["items"]
    head = f"📤 <b>Вышло сегодня: {len(items)}</b>"
    tail = ("\n\n" + "\n".join(x["warn"])) if x.get("warn") else ""
    rows, size = [], len(head) + len(tail)
    for it in reversed(items):   # свежие важнее: не влезли в сообщение — прячем ранние
        name = html.escape(it["title"][:60])
        if it.get("url"):
            name = f'<a href="{html.escape(it["url"])}">{name}</a>'
        row = f"{it['t']} {it['icon']} {name} · {', '.join(it['plats'])}" + "".join(f" · ⚠️ {m}" for m in it["marks"])
        if size + len(row) > MAX_TEXT:
            rows.append(f"…и ещё {len(items) - len(rows)} раньше")
            break
        rows.append(row)
        size += len(row) + 1
    return head + "\n" + "\n".join(reversed(rows)) + tail


async def published(bot, chat: int, day: str, item: dict, warn: list | None = None):
    """Клип вышел: дописываем строку в сообщение дня. Новый день — новое сообщение, без звука."""
    d = _load(DAY)
    x = d.get(str(chat)) or {}
    if x.get("day") != day:
        x = {"day": day, "mid": 0, "items": [], "warn": []}
    x["items"].append(item)
    x["warn"] += [w for w in warn or [] if w not in x["warn"]][:max(0, 5 - len(x["warn"]))]
    d[str(chat)] = x
    store.write_json(DAY, d)   # сначала на диск: строка не потеряется, даже если Telegram недоступен
    text = day_text(x)
    if x["mid"]:
        try:
            await bot.edit_message_text(text, chat_id=chat, message_id=x["mid"], disable_web_page_preview=True)
            return
        except TelegramBadRequest as e:
            if not _gone(e):
                log.warning("сообщение дня: %s", e)
                return
    msg = await bot.send_message(chat, text, disable_web_page_preview=True, disable_notification=True)
    x["mid"] = msg.message_id
    store.write_json(DAY, d)
