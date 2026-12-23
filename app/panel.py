"""Тихая лента: живая «Главная» (закреплена и обновляется сама) и одно сообщение за день о вышедших клипах."""
import asyncio
import html
import logging
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat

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
INFLIGHT: set[tuple] = set()          # Главные, которые правятся прямо сейчас
MAX_TEXT = 3800


def sig(text: str, markup=None) -> str:
    """Что сейчас в сообщении: текст и кнопки (адрес приложения на кнопке меняется и без текста)."""
    return text + "\0" + (markup.model_dump_json(exclude_none=True) if hasattr(markup, "model_dump_json") else "")


def for_chat(chat: int, markup):
    """Кнопки, открывающие приложение, Telegram принимает только в личке — в группе убираем их."""
    if chat > 0 or not hasattr(markup, "inline_keyboard"):
        return markup
    rows = [[b for b in r if not b.web_app] for r in markup.inline_keyboard]
    return markup.model_copy(update={"inline_keyboard": [r for r in rows if r]})


def _load(path) -> dict:
    return store.read_json(path, {}) or {}


def _gone(e: Exception) -> bool:
    t = str(e).lower()
    return any(x in t for x in ("not found", "can't be edited", "message_id_invalid", "no text in the message"))


def _mine(chat: int, owner: int = 0) -> bool:
    """Живая Главная — только в личке владельца: там заработок и очередь. Группа и бывший доступ — мимо."""
    return chat > 0 and (chat == owner or chat in cfg.ALLOWED_USERS)


async def nav(handler, event, data):
    """Нажатие под Главной: открыли другой раздел в том же сообщении — пока не затираем его обновлением."""
    msg = getattr(event, "message", None)
    if not msg:
        return await handler(event, data)
    key = (msg.chat.id, msg.message_id)
    home, known = event.data == "ui:home", key[1] in (_load(PANEL).get(str(key[0])) or {}).values()
    if known:
        if home:
            AWAY.pop(key, None)
        else:
            AWAY[key] = time.time()
        for _ in range(30):   # правка Главной уже в пути — пусть дойдёт первой, иначе затрёт раздел
            if key not in INFLIGHT:
                break
            await asyncio.sleep(0.1)
        LAST.pop(key, None)
    res = await handler(event, data)
    if home and not known and _mine(key[0]):   # «Назад» привёл на Главную в другом сообщении — теперь живое оно
        await _set_top(event.bot, *key)
    return res


async def _set_top(bot, chat: int, mid: int):
    """Открытая Главная одна: запомнить новую, прошлую убрать."""
    d = _load(PANEL)
    st = d.setdefault(str(chat), {})
    old, st["top"] = st.get("top"), mid
    store.write_json(PANEL, d)
    if not old or old == mid:
        return
    for x in (AWAY, LAST):
        x.pop((chat, old), None)
    try:
        await bot.delete_message(chat, old)
    except Exception:   # старше 48 часов Telegram удалить не даёт — хотя бы не показываем устаревшее
        try:
            await bot.edit_message_text("🏠 Главная — ниже, в последнем сообщении.", chat_id=chat, message_id=old)
        except Exception:
            pass


async def open_home(m, view):
    """Главная по кнопке: новая внизу чата, прошлая открытая убирается, закреплённая остаётся."""
    text, markup = await asyncio.to_thread(view)
    if getattr(getattr(m, "chat", None), "id", 1) < 0:
        markup = for_chat(m.chat.id, markup)
    msg = await m.answer(text, reply_markup=markup, disable_web_page_preview=True)
    if _mine(msg.chat.id):
        LAST[(msg.chat.id, msg.message_id)] = sig(text, markup)
        await _set_top(m.bot, msg.chat.id, msg.message_id)


async def refresh(bot, view, owner: int = 0):
    """Один проход: закрепить Главную владельцу, если её нет, и обновить все живые Главные."""
    d = _load(PANEL)
    text, markup = await asyncio.to_thread(view)   # один раз на проход: читает файлы всей очереди
    now = sig(text, markup)
    if _mine(owner, owner) and not (d.get(str(owner)) or {}).get("pin") and RETRY_PIN.get(owner, 0) <= time.time():
        RETRY_PIN[owner] = time.time() + 3600   # не вышло отправить или записать — следующая попытка через час
        try:
            msg = await bot.send_message(owner, text, reply_markup=markup, disable_web_page_preview=True,
                                         disable_notification=True)
        except Exception as e:   # чат закрыт или бот заблокирован
            log.warning("Главная не закрепилась: %s", e)
        else:
            d = _load(PANEL)
            d.setdefault(str(owner), {})["pin"] = msg.message_id
            store.write_json(PANEL, d)
            RETRY_PIN.pop(owner, None)
            LAST[(owner, msg.message_id)] = now
            try:
                await bot.pin_chat_message(owner, msg.message_id, disable_notification=True)
            except Exception as e:
                log.warning("закрепить Главную: %s", e)
    for chat, st in _load(PANEL).items():
        if not _mine(int(chat), owner):   # доступ убрали — больше ничего не показываем
            _forget(chat)
            continue
        for kind, mid in list(st.items()):
            key = (int(chat), mid)
            if time.time() - AWAY.get(key, 0) < AWAY_BACK:
                continue
            AWAY.pop(key, None)
            if LAST.get(key) == now:
                continue
            INFLIGHT.add(key)
            try:
                await bot.edit_message_text(text, chat_id=key[0], message_id=mid, reply_markup=markup,
                                            disable_web_page_preview=True)
                if key not in AWAY:   # пока правка шла, могли открыть раздел
                    LAST[key] = now
            except (TelegramForbiddenError, TelegramMigrateToChat) as e:
                log.warning("Главная в чате %s больше не нужна: %s", chat, e)
                RETRY_PIN[key[0]] = time.time() + 3600
                _forget(chat)
                break
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    LAST[key] = now
                elif _gone(e):   # сообщение удалили: закреплённое появится заново, открытое — забываем
                    d = _load(PANEL)
                    if (d.get(chat) or {}).get(kind) == mid:
                        d[chat].pop(kind)
                        store.write_json(PANEL, d)
                    LAST.pop(key, None)
                else:
                    log.warning("Главная: %s", e)
            except Exception as e:   # сбой в одном чате не мешает остальным
                log.warning("Главная: %s", e)
            finally:
                INFLIGHT.discard(key)


def _forget(chat: str):
    d = _load(PANEL)
    if d.pop(chat, None) is not None:
        store.write_json(PANEL, d)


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
    same = next((i for i in x["items"] if i.get("id") == item["id"]), None)
    if same:   # тот же клип дошёл до второй площадки — дополняем его строку
        same["plats"] += [p for p in item["plats"] if p not in same["plats"]]
        same["marks"] += [m for m in item["marks"] if m not in same["marks"]]
        same["url"] = same["url"] or item["url"]
    else:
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
