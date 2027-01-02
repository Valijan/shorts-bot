"""Telegram-бот: принимает видео/ссылку, находит моменты, монтирует шортсы, присылает обратно."""
import asyncio
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)
from aiogram.methods import GetUpdates
from magic_filter import RegexpMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, Message)

from . import ai, chatmood, digest, disk, fx, guest, live, night, pieces, pipeline, safety, srccache, ytupload, ytvod, outro
from . import panel, pcapps, season, testrun
from . import rights
from . import config as cfg
from . import store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

LOCAL = bool(cfg.BOT_API_URL)
UPLOAD_LIMIT = (2000 if LOCAL else 50) * 1024 * 1024
DOWNLOAD_LIMIT = (2000 if LOCAL else 20) * 1024 * 1024
URL_RE = re.compile(r"https?://\S+")


def fix_url(url: str) -> str:
    """Телефон «умной пунктуацией» превращает «--» в ссылке в тире (sIFLGfV—I0) — YouTube такую не открывает."""
    return url.replace("\u2014", "--").replace("\u2013", "-").replace("%E2%80%94", "--").replace("%E2%80%93", "-")
TC = r"\d{1,2}:\d{2}(?::\d{2})?"
RANGE_RE = re.compile(rf"({TC})\s*[-–—]\s*({TC})")

router = Router()
queue: asyncio.Queue = asyncio.Queue()
STATE = {"busy": False, "cancel": False, "job": None, "last": time.time(), "warned": False}
SELFTEST = {"on": False}   # идёт самопроверка — нарезка ждёт её конца (вдвоём на слабом ПК не хватает памяти)
SESSIONS: dict[str, dict] = {}

# ---------- очередь видео переживает перезапуск ----------
# Видео из ссылок/файлов, ждущие и режущееся сейчас, лежат в data/jobs.json. После /update или
# падения бот поднимает их и продолжает; у прерванного видео уже отправленные клипы не повторяются.
JOBS_FILE = cfg.DATA_DIR / "jobs.json"
JOB_KEYS = ("type", "src", "url", "file_id", "label", "over", "chat_id", "uid", "status_id", "lowq_ok",
            "qid", "sent", "added", "resumed", "last_sent", "file_name", "_replaced", "sent_len", "sent_spans", "film_risk", "film_probe")
# клип эфира, ночного разбора или перерезка: его кусок видео лежит в workdir и второй раз сам не скачается
LIVE_KEYS = ("type", "src", "workdir", "chat_id", "uid", "status_id", "channel", "label", "live_key", "mood", "span",
             "swap", "old", "camp", "add", "resumed")


RESTORING: list[dict] = []   # подняты из файла, но в очередь ещё не встали: второй перезапуск их не теряет
PLANNED = {"exit": False}   # перезапуск по команде владельца — видео на нём не «оборвалось»


def jobs_sync():
    run = STATE.get("job")
    jobs = [j for j in [*([run] if run else []), *list(queue._queue)]
            if j.get("type") in ("new", "live") and not j.get("ready")] + list(RESTORING)
    data = [{k: j[k] for k in (LIVE_KEYS if j["type"] == "live" else JOB_KEYS) if k in j}
            | {"running": j is run and not PLANNED["exit"]} for j in jobs]
    try:
        tmp = JOBS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(JOBS_FILE)
    except OSError as e:
        log.warning("jobs.json: %s", e)


def jobs_load() -> list[dict]:
    try:
        return json.loads(JOBS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def saved_workdirs() -> set[str]:
    """Папки клипов эфира, которые ждут в сохранённой очереди: при уборке их не трогаем."""
    return {str(Path(j["workdir"]).resolve()) for j in [*jobs_load(), *RESTORING] if j.get("workdir")}


# ---------- Настройки ----------

SETTINGS_FILE = cfg.DATA_DIR / "settings.json"
DEFAULTS = {"content": "auto", "pick": "best", "clips": 5, "length": "auto", "confirm": "off",
            "subs": "orig", "mode": "auto", "sub_color": "yellow", "sub_size": "m",
            "sub_pos": "bottom", "title": "hook", "sub_words": "auto", "fx": "auto", "music": "off", "review": "off",
            "pubtext": "on", "mark": "", "mark_kino": "", "director": "on", "jumpcut": "auto", "teaser": "auto", "pbar": "auto",
            "loop": "auto", "censor": "games", "sub_anim": "pop", "vision": "on",
            "camp_label": "", "camp_tags": "", "camp_id": "", "camp_min": 0, "camp_req": {}, "asr": "fast", "kino_cap": 5, "kino_rights": "smart", "kino_review": "off", "kino_outro": "auto", "edit_style": "whip", "kino_frame": "square", "cover": "on", "subfix": "on",
            "quality": "auto"}
GLOBAL_DEFAULTS = {"autostop": 30, "yt_mode": "off", "yt_vis": "PUBLIC", "digest_auto": "off",
                   "digest_chat": 0, "digest_last": "", "auto_on": "off", "auto_list": ["oneshotmlbb"],
                   "auto_chat": 0, "platforms": ["yt"], "platforms_kino": ["yt"], "sched": "waves", "yt_channel": "",
                   "waves": "1200-1900", "wave_n": 5, "wave_gap": 20, "pause_game": "off", "pause_kino": "off",
                   "vod_auto": "on", "vod_chat": 0, "cards": "on", "kino_day": 1}
OPTIONS = {
    "content": [("🎬 Обычное", "auto"), ("🎥 Фильм", "movie"), ("⚔️ MLBB", "mlbb"), ("🔫 PUBG M", "pubg")],
    "pick": [("🔥 Лучшие", "best"), ("📼 По порядку", "seq"), ("🏆 Топ-5", "top")],
    "clips": [("3", 3), ("5", 5), ("10", 10), ("20", 20), ("Все", 0)],
    "length": [("Авто", "auto"), ("15–30с", "short"), ("30–45с", "mid"), ("45–60с", "long"),
               ("🎬 Сцена 1–2 мин", "scene")],
    "confirm": [("Сразу монтаж", "off"), ("👀 Сначала выбор", "on")],
    "subs": [("Оригинал", "orig"), ("RU", "ru"), ("UZ", "uz"), ("EN", "en"), ("Нет", "none")],
    "subfix": [("✍️ ИИ правит", "on"), ("Как распознал", "off")],
    "mode": [("Авто", "auto"), ("Лицо", "crop"), ("Размытый фон", "blur"), ("🎮 Игра", "game"),
             ("Сплит", "split")],
    "director": [("🤖 ИИ-монтажник", "on"), ("Только алгоритм", "off")],
    "sub_color": [("🟡", "yellow"), ("🟢", "green"), ("🔵", "cyan"), ("🩷", "pink")],
    "sub_size": [("S", "s"), ("M", "m"), ("L", "l")],
    "sub_pos": [("Низ", "bottom"), ("Центр", "center"), ("Верх", "top")],
    "title": [("🪝 Крючок 4с", "hook"), ("Весь клип", "on"), ("Выкл", "off")],
    "sub_words": [("Авто", "auto"), ("1 слово", "1"), ("2–3 слова", "3")],
    "fx": [("Авто (игры)", "auto"), ("💥 Всегда", "on"), ("Выкл", "off")],
    "music": [("Без музыки", "off"), ("🎵 С музыкой", "on")],
    "review": [("Выкл", "off"), ("🎙 Вкл", "on")],
    "pubtext": [("📋 Вкл", "on"), ("Выкл", "off")],
    "jumpcut": [("Авто", "auto"), ("✂️ Всегда", "on"), ("Выкл", "off")],
    "teaser": [("Авто (игры)", "auto"), ("🎯 Всегда", "on"), ("Выкл", "off")],
    "pbar": [("Авто (игры)", "auto"), ("▬ Всегда", "on"), ("Выкл", "off")],
    "loop": [("Авто (игры)", "auto"), ("🔁 Всегда", "on"), ("Выкл", "off")],
    "censor": [("🎮 Только игры и стримы", "games"), ("🤐 Везде", "on"), ("Без цензуры", "off")],
    "sub_anim": [("💥 Выпрыгивают", "pop"), ("Без анимации", "none")],
    "vision": [("👁 ИИ видит килы", "on"), ("Выкл", "off")],
    "asr": [("⚡ Быстро: только яркие места", "fast"), ("Всё видео (медленно)", "full")],
    "quality": [("Авто: эфир быстро, остальное максимум", "auto"), ("💎 Максимум", "max"), ("⚡ Быстро", "fast")],
    "autostop": [("Выкл", 0), ("15 мин", 15), ("30 мин", 30), ("60 мин", 60)],
}
TITLES = {"content": "Что за видео", "pick": "Как резать", "clips": "Сколько клипов",
          "length": "Длина клипа", "confirm": "Перед монтажом", "subs": "Субтитры", "subfix": "Исправление субтитров ИИ",
          "mode": "Кадр 9:16", "sub_color": "Цвет слова", "sub_size": "Размер субтитров",
          "sub_pos": "Где субтитры", "title": "Заголовок",
          "sub_words": "Слов в субтитре", "fx": "Эффекты на килах",
          "music": "Фоновая музыка (/music)", "review": "Обзор: ИИ-комментарий с озвучкой",
          "pubtext": "Текст для публикации",
          "jumpcut": "Убирать паузы в речи", "teaser": "Тизер: яркий момент в начале",
          "pbar": "Полоска прогресса внизу", "loop": "Петля (конец → начало)",
          "censor": "Мат (для монетизации)", "sub_anim": "Анимация субтитров",
          "vision": "Поиск килов по кадрам (нужен ключ ИИ — /aikey)",
          "director": "Камера в играх (нужен ключ ИИ — /aikey)", "asr": "Распознавание речи",
          "quality": "Качество видео", "autostop": "Автостоп pod'а без дела"}
MENUS = {
    "cut": ("✂️ Нарезка", ["content", "pick", "clips", "length", "confirm", "asr", "vision"]),
    "look": ("🎨 Оформление", ["mode", "director", "title", "subs", "subfix", "sub_words", "sub_anim", "sub_color", "sub_size", "sub_pos", "censor", "quality"]),
    "fx": ("✨ Эффекты и звук", ["fx", "jumpcut", "teaser", "loop", "pbar", "music", "review", "pubtext"]),
    "srv": ("🖥 Сервер", ["autostop"]),
}
GLOBAL_KEYS = {"kino_day", "ig_autoclean", "ig_nick_kino", "ig_nick_game", "platforms_kino", "autostop", "yt_mode", "yt_vis", "digest_auto", "digest_chat", "digest_last", "auto_on",
               "auto_list", "auto_chat", "platforms", "sched", "yt_channel", "campfix_auto",
               "waves", "wave_n", "wave_gap", "pause_game", "pause_kino", "vod_auto", "vod_chat",
               "q_ttl_days", "q_keep", "q_since", "cards"}
PRESETS = {   # оформление игр/фильмов — общее с автоопределением типа (pipeline.TYPE_STYLE)
    "mlbb": ("⚔️ MLBB-стрим", pipeline.TYPE_STYLE["mlbb"]),
    "pubg": ("🔫 PUBG-стрим", pipeline.TYPE_STYLE["pubg"]),
    # одна законченная сцена; эдит про героя — только после сильного момента (OpenSpec reference-editing)
    "movie": ("🎥 Фильм / сериал", {**pipeline.TYPE_STYLE["movie"], "kino_outro": "auto", "movie_music": "off"}),
    "talk": ("🎙 Разговорное", {"content": "auto", "pick": "best", "length": "mid", "mode": "auto",
                               "title": "hook", "sub_words": "3", "fx": "off", "jumpcut": "on",
                               "teaser": "off"}),
}


PRESET_KEYS = sorted(set().union(*(set(v) for _, v in PRESETS.values())))


def preset_values(key: str) -> dict:
    """Полный набор пресета: чего в нём нет — по умолчанию. Иначе после «🎥 Фильм» в «🎙 Разговорное»
    оставались киношные «ИИ-монтажник выкл», а после MLBB — игровые настройки."""
    vals = PRESETS[key][1]
    return {k: vals.get(k, DEFAULTS.get(k)) for k in PRESET_KEYS if k in vals or k in DEFAULTS}


def apply_preset(uid: int, key: str):
    for k, v in preset_values(key).items():
        set_setting(uid, k, v)


def load_all() -> dict:
    return store.read_json(SETTINGS_FILE, {}) or {}


def get_global() -> dict:
    return {**GLOBAL_DEFAULTS, **load_all().get("_global", {})}


def get_settings(uid: int) -> dict:
    return {**DEFAULTS, **load_all().get(str(uid), {}), **get_global()}


def set_setting(uid, key: str, value):
    data = load_all()
    owner = "_global" if key in GLOBAL_KEYS else str(uid)
    data.setdefault(owner, {})[key] = value
    if key in ("review", "kino_review"):   # озвучка ИИ — один переключатель, где бы его ни нажали
        data[owner]["review"] = data[owner]["kino_review"] = value
    store.write_json(SETTINGS_FILE, data)


def _label(key, val):
    return dict((v, l) for l, v in OPTIONS[key]).get(val, str(val))


def menu_kb(uid: int | None = None) -> InlineKeyboardMarkup:
    presets = [InlineKeyboardButton(text=t, callback_data=f"preset:{k}") for k, (t, _) in PRESETS.items()]
    if is_guest(uid):   # гостю — только его разделы нарезки, без кампаний, «Сервера» и меню владельца
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="— 🎛 Пресет в одну кнопку —", callback_data="noop")],
            presets[:2], presets[2:],
            *[[InlineKeyboardButton(text=MENUS[k][0], callback_data=f"menu:{k}")] for k in guest.SECTIONS],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="— 🎛 Пресет в одну кнопку —", callback_data="noop")],
        presets[:2], presets[2:],
        [InlineKeyboardButton(text="💰 Кампании (условия блогеров)", callback_data="camp:list:-")],
        *[[InlineKeyboardButton(text=title, callback_data=f"menu:{k}")] for k, (title, _) in MENUS.items()],
        [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="ui:home")],
    ])


def section_kb(uid: int, sec: str) -> InlineKeyboardMarkup:
    st = get_settings(uid)
    rows = []
    for key in MENUS[sec][1]:
        rows.append([InlineKeyboardButton(text=f"— {TITLES[key]} —", callback_data="noop")])
        opts = OPTIONS[key]
        for i in range(0, len(opts), 4):
            rows.append([InlineKeyboardButton(text=("✅ " if st[key] == val else "") + label,
                                              callback_data=f"set:{sec}:{key}:{val}")
                         for label, val in opts[i:i + 4]])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_text(uid: int) -> str:
    st = get_settings(uid)
    clips = "все" if st["clips"] == 0 else st["clips"]
    stop = f"{st['autostop']} мин" if st["autostop"] else "выкл"
    return ("⚙️ <b>Настройки</b>\n"
            f"Видео: {_label('content', st['content'])} · {_label('pick', st['pick'])}\n"
            f"Клипов: {clips} · Длина: {_label('length', st['length'])} · "
            f"{_label('confirm', st['confirm'])}\n"
            f"Субтитры: {_label('subs', st['subs'])} {_label('sub_color', st['sub_color'])} "
            f"{st['sub_size'].upper()} · Кадр: {_label('mode', st['mode'])}\n"
            f"Эффекты: {_label('fx', st['fx'])} · Музыка: {_label('music', st['music'])}\n"
            f"Ник на играх: {html.escape(st['mark']) or 'название канала'} · "
            f"знак на фильмах: {html.escape(st.get('mark_kino') or '') or 'название канала'}"
            + ("\n<i>Это твои настройки — на настройки владельца они не влияют.</i>" if is_guest(uid) else
               f" · Автостоп: {stop}\n💰 Стримеры: "
               + (", ".join(html.escape(c["name"]) for c in get_camps(uid).values()) or "нет (/campaigns)")
               + " — ник и теги ставятся по видео автоматически"))


# ---------- Кампании (клиппинг у разных блогеров) ----------

ONESHOT = {
    "name": "Oneshot", "label": "TWITCH: Oneshotmlbb", "tags": "#oneshotmlbb #ваншотмлбб",
    "min_len": 15, "game": "mlbb", "contact": "@rozhok_23", "window": "2 недели",
    "rates": "50 000 — 1 000 ₽\n100 000 — 3 000 ₽\n150 000 — 5 000 ₽\n200 000 — 8 000 ₽\n"
             "300 000 — 15 000 ₽\n400 000 — 20 000 ₽",
    "rules": "Канал Twitch крупным шрифтом в видео. Без накрутки, без чужого контента и повторов.",
    "raw": ("Плачу за TikTok/Shorts видео, связанные со мной со стримов. 50.000 просмотров - 1.000 ₽ … "
            "400.000 - 20.000 ₽. Длина видео: от 15 секунд. Обязательные теги под видео: #oneshotmlbb #ваншотмлбб. "
            "В самом видео нужно указать мой Twitch-канал Oneshotmlbb крупным шрифтом. Просмотры принимаются "
            "в течение 2 недель с даты выпуска. Без ботов, без кражи чужого контента и повторов. "
            "Оплата и модерация: @rozhok_23"),
    # условия разобраны вручную по объявлению — не зависят от ИИ
    "req": {"nick": "oneshotmlbb", "min_len": 15, "max_len": 0, "nick_in_title": False, "tags_in_title": False,
            "desc_line": "", "no_swear": False, "watermark": True, "platforms": ["youtube", "tiktok"],
            "other": "просмотры засчитываются 2 недели с выпуска; без накрутки и повторов"},
}


def camp_check(meta: dict, st: dict) -> list[str]:
    """Перед публикацией клипа кампании: чего не хватает по условиям. Пусто — всё выполнено."""
    miss = []
    desc = (meta.get("desc") or "").lower()
    title = (meta.get("title") or "").lower()
    for t in (st.get("camp_tags") or "").split():
        if t.lower() not in desc:
            miss.append(f"тег {t} в описании")
        if t.lower() not in title:
            miss.append(f"тег {t} в названии")
    return miss


def get_camps(uid) -> dict:
    data = load_all()
    camps = data.get(f"camps:{uid}")
    if camps is None:  # первый запуск — сразу кладём Oneshot
        camps = {"oneshot": ONESHOT}
        data[f"camps:{uid}"] = camps
        store.write_json(SETTINGS_FILE, data)
    return camps


def camp_uids() -> set[int]:
    """У кого есть свои кампании (ключи camps:<uid> в настройках), кроме гостей."""
    out = set()
    for k in load_all():
        m = re.fullmatch(r"camps:(-?\d+)", k)
        if m and int(m.group(1)) not in GUESTS:
            out.add(int(m.group(1)))
    return out


def camps_by_user(owner: int) -> list[tuple[int, str, dict]]:
    """(uid, id кампании, кампания) по всем пользователям; одинаковый id — один раз, приоритет у владельца."""
    seen, out = set(), []
    for u in [owner] + sorted(camp_uids() - {owner}):
        for cid, c in (get_camps(u) if u == owner else load_all().get(f"camps:{u}") or {}).items():
            if cid not in seen:
                seen.add(cid)
                out.append((u, cid, c))
    return out


def camps_all(owner: int) -> dict:
    """Кампании всех пользователей и владельца (для замера просмотров). Одинаковый id — берём владельца."""
    return {cid: c for _, cid, c in camps_by_user(owner)}


def save_camps(uid, camps: dict):
    data = load_all()
    data[f"camps:{uid}"] = camps
    store.write_json(SETTINGS_FILE, data)


def parse_campaign(text: str) -> dict:
    """Достаёт условия из объявления блогера или из строк «Ключ: значение»."""
    t = text or ""
    c = {}
    kv = dict((k.strip().lower(), v.strip()) for k, v in re.findall(r"^\s*([^:\n]{2,20}):\s*(.+)$", t, re.M))
    c["name"] = kv.get("имя") or kv.get("name") or ""
    tags = re.findall(r"#[\wа-яё]+", t, re.I)
    c["tags"] = " ".join(dict.fromkeys(tags))
    m = re.search(r"(twitch|kick|youtube|тви[тч]\w*)[^\n]{0,30}?\b([A-Za-z0-9_]{3,25})\b", t, re.I)
    chan = kv.get("канал") or (m.group(2) if m else "")
    if chan and not chan.lower().startswith(("twitch", "kick", "youtube")):
        plat = "KICK" if m and "kick" in m.group(1).lower() else "TWITCH"
        chan = f"{plat}: {chan}"
    c["label"] = chan
    mn = re.search(r"от\s*(\d{1,3})\s*сек", t, re.I) or re.search(r"мин\w*\.? длин\w*:\s*(\d+)", t, re.I)
    c["min_len"] = int(mn.group(1)) if mn else 15
    contacts = [x for x in re.findall(r"@[A-Za-z0-9_]{4,32}", t)]
    c["contact"] = kv.get("контакт") or (contacts[-1] if contacts else "")
    rates = [ln.strip("•-– ").strip() for ln in t.splitlines() if re.search(r"\d[\d .]*\s*(₽|руб|\$|сум)", ln)]
    c["rates"] = kv.get("оплата") or "\n".join(rates[:10])
    w = re.search(r"в течени[еи]\s+(\d+\s+[а-яёa-z]+|[а-яё]+\s+[а-яё]+)", t, re.I)
    c["window"] = kv.get("срок") or (w.group(1).strip() if w else "")
    g = re.search(r"mlbb|млбб|mobile legends|pubg|пабг", t, re.I)
    c["game"] = ("pubg" if g and re.search(r"pubg|пабг", g.group(0), re.I) else "mlbb") if g else ""
    if not c["name"]:
        base = c["label"].split(":")[-1].strip() if c["label"] else (c["tags"].split()[0][1:] if c["tags"] else "")
        c["name"] = base[:20] or "Кампания"
    c["rules"] = kv.get("правила", "")
    c["raw"] = t[:4000]
    c["req"] = ai.campaign_rules(t)   # требования к нарезкам — бот выполняет их сам
    if c["req"].get("min_len") and not mn:
        c["min_len"] = c["req"]["min_len"]
    return c


def camp_dress(title: str, desc: str, st: dict) -> tuple[str, str]:
    """Требования кампании к тексту публикации: ник в названии, тег в названии, строка в описании."""
    req = st.get("camp_req") or {}
    if not st.get("camp_id"):
        return title, desc
    nick = req.get("nick") or (st.get("camp_label") or "").split(":")[-1].strip()
    core = re.sub(r"\s*#shorts\b", "", title, flags=re.I).strip()
    if req.get("nick_in_title") and nick and nick.lower() not in core.lower():
        core = f"{core} | {nick}"
    # теги кампании — в НАЗВАНИИ: в плеере Shorts описание не видно, «под видео» зритель (и модератор
    # стримера) видит только название. Описание дублирует их ниже. Не влезает — укорачиваем текст, не теги.
    tags = [t for t in (st.get("camp_tags") or "").split() if t.lower() not in core.lower()]
    tail = " ".join(tags + ["#shorts"])
    room = 100 - len(tail) - 1
    if len(core) > room:
        core = core[:max(10, room - 1)].rstrip(" |,.") + "…"
    title = f"{core} {tail}"[:100]
    line = req.get("desc_line")
    if line and line not in desc:
        desc = f"{line}\n\n{desc}"
    return title, desc


def _req_text(req: dict) -> str:
    if not req:
        return ""
    bits = []
    if req.get("max_len"):
        bits.append(f"не длиннее {req['max_len']} с")
    if req.get("nick_in_title"):
        bits.append("ник в названии")
    if req.get("tags_in_title"):
        bits.append("тег в названии")
    if req.get("desc_line"):
        bits.append(f"в описании: «{req['desc_line'][:60]}»")
    if req.get("no_swear"):
        bits.append("мат запикивается")
    if req.get("platforms"):
        bits.append("только " + ", ".join(req["platforms"]))
    out = ("\n🤖 Бот выполняет сам: " + "; ".join(bits)) if bits else ""
    if req.get("other"):
        out += f"\n✋ Проверь сам: {req['other']}"
    return out


def camp_card(c: dict, active: bool = False) -> str:
    return (f"{'✅ ' if active else ''}<b>{html.escape(c['name'])}</b>\n"
            f"📺 На видео: {html.escape(c.get('label') or '—')}\n"
            f"🏷 Теги: {html.escape(c.get('tags') or '—')}\n"
            f"⏱ От {c.get('min_len', 15)} с · просмотры в течение: {html.escape(c.get('window') or '—')}\n"
            f"💰 Оплата:\n{html.escape(c.get('rates') or '—')}\n"
            f"💸 Модерация/выплаты: {html.escape(c.get('contact') or '—')}"
            + (f"\n📌 {html.escape(c['rules'])}" if c.get("rules") else "")
            + html.escape(_req_text(c.get("req") or {})))


def camps_kb(uid) -> InlineKeyboardMarkup:
    camps, active = get_camps(uid), get_settings(uid).get("camp_id", "")
    rows = []
    for cid, c in camps.items():
        rows.append([InlineKeyboardButton(text=("✅ " if cid == active else "▶️ ") + c["name"],
                                          callback_data=f"camp:on:{cid}"),
                     InlineKeyboardButton(text="ℹ️", callback_data=f"camp:info:{cid}"),
                     InlineKeyboardButton(text="📄", callback_data=f"camp:rep:{cid}"),
                     InlineKeyboardButton(text="🗑", callback_data=f"camp:del:{cid}")])
    rows.append([InlineKeyboardButton(text="💵 Сколько заработал", callback_data="camp:earn:-")])
    rows.append([InlineKeyboardButton(text="➕ Добавить блогера", callback_data="camp:add:-"),
                 InlineKeyboardButton(text="⏹ Без кампании", callback_data="camp:off:-")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def activate_camp(uid, cid: str | None):
    if not cid:
        for k in ("camp_id", "camp_label", "camp_tags"):
            set_setting(uid, k, "")
        set_setting(uid, "camp_min", 0)
        set_setting(uid, "camp_req", {})
        return
    camps = get_camps(uid)
    c = camps[cid]
    if "req" not in c and c.get("raw", c.get("rules")):   # кампании, добавленные до разбора требований
        c["req"] = ai.campaign_rules(c.get("raw") or c.get("rules"))
        save_camps(uid, camps)
    set_setting(uid, "camp_req", c.get("req") or {})
    set_setting(uid, "camp_id", cid)
    set_setting(uid, "camp_label", c.get("label", ""))
    set_setting(uid, "camp_tags", c.get("tags", ""))
    set_setting(uid, "camp_min", int(c.get("min_len") or 0))
    if c.get("game") in ("mlbb", "pubg"):
        set_setting(uid, "content", c["game"])


CAMPS_HELP = ("💰 <b>Кампании</b> — условия блогеров, которые платят за клипы.\n"
              "Включённая кампания сама ставит канал автора крупно на видео, его теги и мин. длину.\n\n"
              "Добавить: <code>/addcampaign</code> + вставь объявление блогера целиком "
              "(бот сам найдёт канал, теги, ставки, контакт).")


# ---------- Доступ и активность ----------

GUESTS: set[int] = set()   # гости «только нарезка» (CUT_ONLY_USERS), чьи ID уже известны


def is_guest(uid) -> bool:
    """Гость, но не владелец: если человек есть в обоих списках, он владелец."""
    return bool(uid) and uid in GUESTS and uid not in cfg.ALLOWED_USERS


def _guest_bound() -> dict:
    return dict(load_all().get("_global", {}).get("guest_ids") or {})


def _init_guests():
    """Гости из .env: ID сразу, ники — те, что уже закреплены за ID. Убрал из .env — доступа нет."""
    GUESTS.clear()
    GUESTS.update(cfg.CUT_ONLY_USERS)
    GUESTS.update(int(v) for k, v in _guest_bound().items() if k in cfg.CUT_ONLY_NAMES)
    if GUESTS or cfg.CUT_ONLY_NAMES:
        log.info("гости «только нарезка»: ID %s, ники %s", sorted(GUESTS), sorted(cfg.CUT_ONLY_NAMES))


def _match_name(user, names: set[str], key: str) -> bool:
    """Ник из списка в .env → закрепляем за ID этого человека (сохраняем в settings)."""
    name = (user.username or "").lower()
    if not name or name not in names:
        return False
    data = load_all()
    bound = dict(data.get("_global", {}).get(key) or {})
    ok = guest.bind_name(bound, name, user.id)
    if ok and data.get("_global", {}).get(key) != bound:
        data.setdefault("_global", {})[key] = bound
        store.write_json(SETTINGS_FILE, data)
    if not ok:
        log.warning("ник @%s уже закреплён за другим ID — %s не пускаю", name, user.id)
    return ok


async def _guest_menu(bot: Bot, uid: int):
    """Гостю в меню «/» — только его команды, а не весь список владельца."""
    try:
        from aiogram.types import BotCommand, BotCommandScopeChat
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in guest.COMMANDS],
                                  scope=BotCommandScopeChat(chat_id=uid))
    except Exception as e:
        log.warning("меню гостя %s: %s", uid, e)


def guest_jobs(uid: int) -> int:
    run = STATE.get("job")
    return sum(1 for j in list(queue._queue) if j.get("uid") == uid) + (1 if run and run.get("uid") == uid else 0)


def _lock_access():
    """ALLOWED_USERS пуст — бот не должен быть открыт всем (он грузит и удаляет ролики на канале).
    Закрепляем за владельцем: сохранённый owner_id, иначе те, кто уже пользовался ботом (их настройки
    в settings). Никого из них нет — бот никому не отвечает делом, пока владелец не впишет ID в .env
    (первого написавшего владельцем не делаем). Список — в cfg.ALLOWED_USERS, как будто вписан в .env."""
    for name, uid in (load_all().get("_global", {}).get("owner_names") or {}).items():
        if name in cfg.ALLOWED_NAMES:   # владелец, вписанный ником, уже писал боту — знаем его ID
            cfg.ALLOWED_USERS.add(int(uid))
    if cfg.ALLOWED_USERS or cfg.ALLOWED_NAMES:
        return
    data = load_all()
    saved = data.get("_global", {}).get("owner_ids") or []
    known = {int(k.split(":")[-1]) for k in data if re.fullmatch(r"(camps:)?\d+", k)}
    known -= GUESTS   # гость не становится владельцем, даже если когда-то писал боту
    ids = {int(x) for x in saved} or known
    if ids:
        cfg.ALLOWED_USERS.update(ids)
        _save_owners(ids)
        log.warning("ALLOWED_USERS пуст — бот закреплён за %s (впиши ID в .env, чтобы поменять)", sorted(ids))


def _save_owners(ids):
    data = load_all()
    data.setdefault("_global", {})["owner_ids"] = sorted(ids)
    store.write_json(SETTINGS_FILE, data)


class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user and user.is_bot:
            return   # служебные сообщения от самого бота (например «закрепил табло») — молча пропускаем
        if user and user.id not in cfg.ALLOWED_USERS and _match_name(user, cfg.ALLOWED_NAMES, "owner_names"):
            cfg.ALLOWED_USERS.add(user.id)   # владелец вписан в .env ником
            _save_owners(cfg.ALLOWED_USERS)
        if user and user.id not in cfg.ALLOWED_USERS and user.id not in GUESTS \
                and _match_name(user, cfg.CUT_ONLY_NAMES, "guest_ids"):
            GUESTS.add(user.id)
            log.warning("гость «только нарезка» @%s закреплён за ID %s", user.username, user.id)
            if data.get("bot"):
                await _guest_menu(data["bot"], user.id)
        if user and is_guest(user.id):
            if not await _guest_gate(event):
                return
            STATE["last"], STATE["warned"] = time.time(), False
            return await _run_or_report(handler, event, data)
        if user and not cfg.ALLOWED_USERS and not cfg.ALLOWED_NAMES:
            # бот ещё ни за кем не закреплён. Раньше владельцем становился первый написавший — им мог оказаться
            # кто угодно, кто нашёл бота. Теперь никому не отвечаем делом: владелец вписывает свой ID в .env
            log.warning("ALLOWED_USERS пуст — %s не пускаю; впиши ID владельца в .env", user.id)
            if isinstance(event, Message):
                await event.answer(f"🔒 Бот ещё не настроен. Если это твой бот, впиши свой ID <code>{user.id}</code> "
                                   "в ALLOWED_USERS в файле .env на ПК и перезапусти бота.")
            return
        if (cfg.ALLOWED_USERS or cfg.ALLOWED_NAMES) and user and user.id not in cfg.ALLOWED_USERS:
            if isinstance(event, Message):
                await event.answer(f"⛔ Нет доступа. Ваш ID: <code>{user.id}</code>")
            return
        STATE["last"], STATE["warned"] = time.time(), False
        return await _run_or_report(handler, event, data)


async def _run_or_report(handler, event, data):
    """Ошибка в обработчике раньше уходила только в журнал, и человек видел молчание. Теперь — ответ."""
    try:
        return await handler(event, data)
    except Exception as e:
        if type(e).__name__ in ("SkipHandler", "CancelHandler"):
            raise
        log.exception("обработчик упал")
        try:
            text = "❌ " + friendly_error(e)
            if is_guest(event.from_user.id):
                text = text.replace("\nПодробности — /log", "").replace(". Подробности — /log", ".")
            if isinstance(event, CallbackQuery):
                await event.answer(text[:190], show_alert=True)
            elif isinstance(event, Message):
                await event.answer(text)
        except Exception:
            pass


async def _guest_gate(event) -> bool:
    """Гость: пускаем только к нарезке своих видео. False — событие дальше не идёт."""
    uid = event.from_user.id
    if isinstance(event, CallbackQuery):
        if not guest.callback_allowed(event.data or "", MENUS, GLOBAL_KEYS, PRESETS):
            await event.answer("🔒 Тебе доступна только нарезка своих видео.", show_alert=True)
            return False
        sid = guest.session_id(event.data or "")
        s = SESSIONS.get(sid) if sid else None
        if s and s.get("uid") != uid:   # кнопки чужого видео
            await event.answer("🔒 Это не твоё видео.", show_alert=True)
            return False
        if (event.data or "").startswith("lowq:"):
            job = PENDING_LOWQ.get((event.data or "").split(":", 2)[-1]) or {}
            if job.get("uid") not in (None, uid):
                await event.answer("🔒 Это не твоя ссылка.", show_alert=True)
                return False
            if (event.data or "").startswith("lowq:go:") and guest_jobs(uid) >= guest.MAX_JOBS:
                await event.answer(f"⏳ У тебя уже {guest.MAX_JOBS} видео в работе — нажми, когда они нарежутся.",
                                   show_alert=True)
                return False
        return True
    if not isinstance(event, Message):
        return False
    m = event
    text = m.text or m.caption or ""
    doc_video = bool(m.document and (m.document.mime_type or "").startswith("video"))
    verdict = guest.message_verdict(text, bool(m.video or m.video_note or doc_video),
                                    bool(m.text and URL_RE.search(m.text)), bool(KEY_RE.search(text) or LOOSE_KEY_RE.search(text)))
    bad = guest.bad_urls([fix_url(u) for u in URL_RE.findall(m.text or "")])   # качаются только ссылки из текста
    if bad:   # адрес домашней сети или неизвестный сайт — не открываем вовсе
        await m.answer(guest.SITES_TEXT + "\n\nНе подходит: " +
                       ", ".join(f"<code>{html.escape(u[:80])}</code>" for u in bad[:3]),
                       disable_web_page_preview=True)
        return False
    if verdict == "help":
        await m.answer(guest.HELP)
        return False
    if verdict == "settings":   # свои настройки, а не экран владельца из нового меню
        await m.answer(settings_text(uid), reply_markup=menu_kb(uid))
        return False
    if verdict == "deny":
        await m.answer(guest.DENIED)
        return False
    if verdict == "video" and guest_jobs(uid) >= guest.MAX_JOBS:
        await m.answer(f"⏳ У тебя уже {guest.MAX_JOBS} видео в работе — пришли следующее, когда они нарежутся. "
                       "Отменить: /cancel")
        return False
    return True


# ---------- Команды ----------

HELP = (
    "🎬 <b>Нарезка видео в Shorts</b>\n\n"
    "Пришли видеофайл (до 2 ГБ) или ссылку — или сразу много ссылок одним сообщением, по одной в строке: "
    "каждое видео встанет в очередь, тип (фильм/игра) бот определит сам. Очередь переживает перезапуск, "
    "смотреть её — 📋 Очередь (/queue).\n\nВ подписи можно указать:\n"
    "• <code>mlbb 2</code>, <code>pubg</code>, <code>фильм 5</code> — тип видео и число клипов\n"
    "• <code>сезон</code> — целый сезон одним видео: спрошу, про какого героя резать, и возьму лучшие сцены "
    "с каждого часа (<code>сезон 5</code> — до 5 с часа)\n"
    "• <code>1:20-2:05</code> — вырезать именно этот кусок (можно несколько через запятую)\n"
    "• <code>топ</code> — один шортс «Топ-5 моментов»\n"
    "• просьбу обычными словами: <code>только драки, без разговоров</code> — покажу план сцен и начну после твоего "
    "«Монтировать» (добавь слово <code>сразу</code> — смонтирую без вопроса)\n"
    "• <code>тест</code> — 🧪 проба: один готовый клип с замерами, никуда не выкладывается (или /test)\n\n"
    "🔴 <code>/live канал</code> — резать эфир Twitch или YouTube прямо во время стрима по всплескам чата\n"
    "🌙 <code>/night ник1 ник2 ник3</code> — на ночь: записи эфиров нескольких стримеров по очереди\n"
    "🎞 <code>/digest</code> — подборка лучших клипов за неделю (длинное видео 16:9 для YouTube)\n"
    "/settings — настройки · /watermark @ник — ник на видео\n"
    "/rights — проверка прав на фильмы · /banstudio — свой список студий · /banfilm — запрет фильма\n"
    "/igclean — ролики Instagram без просмотров (/igclean game — игровой) · /igauto — чистка раз в сутки\n"
    "/campaigns — 💰 кампании блогеров · /addcampaign — добавить\n"
    "/music — фоновая музыка · /queue — очередь · /limits — лимит загрузок YouTube · /cancel — отмена\n"
    "/stop — остановить всю работу · /update — обновить бота · /log — лог · /id — твой ID\n"
    "/anydesk — запустить AnyDesk и Claude на ПК"
)


MENU_COMMANDS = [   # в меню «/» — только главное; остальные команды работают, но не мешают
    ("menu", "🏠 Сводка и кнопки внизу"), ("queue", "📋 Очередь и выкладка"), ("money", "💵 Деньги и стримеры"),
    ("more", "⚙️ Ещё: автопилот, настройки, проверки"), ("stop", "🛑 Остановить"), ("update", "🔄 Обновить бота"),
    ("anydesk", "🖥 Запустить AnyDesk на ПК"),
]


@router.message(Command("help"))
async def help_(m: Message):
    await m.answer(HELP)


TEST_HELP = ("🧪 <b>Тест-нарезка</b>\n\nПришли файл или ссылку на видео — смонтирую <b>один</b> клип полностью, "
             "как обычно (нарезка, субтитры, эффекты, музыка, у фильма эдит про героя), и пришлю сюда с замерами: "
             "длина, громкость речи и музыки, какие куски взяты.\n"
             "Никуда не выкладываю, в очередь YouTube, подборку и историю не записываю, кампании не цепляю.\n\n"
             "Можно и одной подписью: <code>тест</code>, <code>тест mlbb</code>, <code>тест фильм 2</code>, "
             "<code>тест 1:20-2:05</code>.")


def test_kb(cur: str = "") -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text=("✅ " if k == cur else "") + v, callback_data=f"test:{k}")
           for k, v in testrun.PRESETS.items()]
    return InlineKeyboardMarkup(inline_keyboard=[row[:2], row[2:],
                                                 [InlineKeyboardButton(text="✖️ Отмена", callback_data="test:off")]])


@router.message(Command("test"))
async def test_cmd(m: Message, command: CommandObject):
    uid = m.from_user.id
    content = testrun.preset_from_args(command.args or "")
    rm = m.reply_to_message
    f = rm and (rm.video or rm.video_note or (rm.document if (rm.document and (rm.document.mime_type or "")
                                                               .startswith("video")) else None))
    if f:   # /test ответом на видео — сразу проба этого файла
        if is_guest(uid) and guest_jobs(uid) >= guest.MAX_JOBS:
            return await m.answer(f"⏳ У тебя уже {guest.MAX_JOBS} видео в работе. Отменить: /cancel")
        if f.file_size and f.file_size > DOWNLOAD_LIMIT:
            return await m.answer(f"Файл больше {DOWNLOAD_LIMIT // 1024 // 1024} МБ — Telegram не даст боту его скачать.")
        over = {**parse_overrides(f"{rm.caption or ''} {command.args or ''}"),
                **testrun.preset_over(content or "auto"), "test": 1}
        return await enqueue(m, {"type": "new", "src": "file", "file_id": f.file_id, "label": "🧪 тест",
                                 "file_name": (getattr(f, "file_name", None) or "")[:120], "over": over})
    if content:
        testrun.arm(uid, content)
        return await m.answer(f"🧪 Тест · {testrun.PRESETS[content]}. Пришли файл или ссылку — "
                              "следующее видео пойдёт как проба (ждём 30 мин).")
    await m.answer(TEST_HELP + "\n\nВыбери тип и пришли видео:", reply_markup=test_kb())


@router.callback_query(F.data.startswith("test:"))
async def on_test(c: CallbackQuery):
    key = (c.data or "").split(":", 1)[1]
    uid = c.from_user.id
    if key == "off":
        testrun.disarm(uid)
        await c.answer("Тест отменён")
        try:
            await c.message.edit_text("🧪 Тест отменён — видео будут резаться как обычно.")
        except TelegramBadRequest:
            pass
        return
    if key == "menu":
        await c.answer()
        return await c.message.answer(TEST_HELP + "\n\nВыбери тип и пришли видео:", reply_markup=test_kb())
    if key not in testrun.PRESETS:
        return await c.answer()
    testrun.arm(uid, key)
    await c.answer(f"Тест: {testrun.PRESETS[key]}")
    try:
        await c.message.edit_text(f"🧪 Тест · {testrun.PRESETS[key]}. Пришли файл или ссылку — следующее видео "
                                  "пойдёт как проба (ждём 30 мин).", reply_markup=test_kb(key))
    except TelegramBadRequest:
        pass


@router.message(Command("id"))
async def my_id(m: Message):
    await m.answer(f"Твой ID: <code>{m.from_user.id}</code>")


@router.message(Command("watermark"))
async def watermark(m: Message):
    arg = (m.text or "").split(maxsplit=1)[1:] or [""]
    val = arg[0].strip()[:40]
    key, what = "mark", "Ник на игровых клипах"
    if val.lower().split(maxsplit=1)[:1] in (["kino"], ["кино"]):   # /watermark kino @канал — знак только для фильмов
        key, what = "mark_kino", "Знак на клипах фильмов"
        val = val.split(maxsplit=1)[1].strip() if len(val.split(maxsplit=1)) > 1 else ""
        if not val:
            cur = get_settings(m.from_user.id).get("mark_kino") or "нет"
            return await m.answer(f"{what}: {html.escape(cur)}\nПример: <code>/watermark kino @мойканал</code>\n"
                                  "Убрать: <code>/watermark kino off</code>")
    if val.lower() in ("off", "нет", "выкл", "-"):
        val = ""
    if not val and len((m.text or "").split()) == 1:
        s = get_settings(m.from_user.id)
        return await m.answer(f"Ник на игровых клипах: {html.escape(s['mark'] or 'нет')}\n"
                              f"Знак на фильмах: {html.escape(s.get('mark_kino') or 'нет')}\n"
                              "Пример: <code>/watermark @mychannel</code> · <code>/watermark kino @мойканал</code>\n"
                              "Убрать: <code>/watermark off</code> · <code>/watermark kino off</code>\n"
                              "Ник стримера на фильмы не ставится никогда.")
    if key == "mark" and (who := streamer_of(val, m.from_user.id)):
        return await m.answer(f"⚠️ «{html.escape(val)}» — это стример {html.escape(who)}. Его ник бот ставит сам, "
                              "только на его стримы. Сюда — твой ник или канал (или /watermark off).")
    set_setting(m.from_user.id, key, val)
    await m.answer(f"✅ {what}: {html.escape(val) or 'убран'}")


@router.message(Command("campaigns"))
async def campaigns(m: Message):
    await m.answer(CAMPS_HELP, reply_markup=camps_kb(m.from_user.id))


@router.message(Command("addcampaign"))
async def add_campaign(m: Message):
    body = (m.text or "").split(maxsplit=1)[1:] or [""]
    if not body[0].strip():
        return await m.answer("Отправь одним сообщением: <code>/addcampaign</code> и сразу ниже — текст "
                              "объявления блогера (условия, теги, канал, контакт).\n\nИли вручную:\n"
                              "<code>/addcampaign\nИмя: Блогер\nКанал: TWITCH: nick\nТеги: #tag1 #tag2\n"
                              "Мин. длина: 15\nОплата: 100к — 2000 ₽\nКонтакт: @manager\nСрок: 2 недели</code>")
    c = await asyncio.to_thread(parse_campaign, body[0])
    uid = m.from_user.id
    camps = get_camps(uid)
    cid = re.sub(r"\W+", "", c["name"].lower())[:20] or uuid.uuid4().hex[:6]
    camps[cid] = c
    save_camps(uid, camps)
    await m.answer("✅ Добавил кампанию. Проверь, всё ли верно (если нет — пришли заново со строками "
                   "«Канал:», «Теги:» и т.д.):\n\n" + camp_card(c),
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                       InlineKeyboardButton(text="▶️ Включить сейчас", callback_data=f"camp:on:{cid}"),
                       InlineKeyboardButton(text="💰 Все кампании", callback_data="camp:list:-")]]))


@router.callback_query(F.data.startswith("camp:"))
async def on_camp(c: CallbackQuery):
    _, act, cid = c.data.split(":", 2)
    uid = c.from_user.id
    camps = get_camps(uid)
    text = CAMPS_HELP
    if act == "on" and cid in camps:
        await asyncio.to_thread(activate_camp, uid, cid)
        camps = get_camps(uid)
        text = "✅ Включена кампания:\n\n" + camp_card(camps[cid], True)
    elif act == "off":
        activate_camp(uid, None)
        text = "⏹ Кампания выключена — клипы без чужого канала и тегов.\n\n" + CAMPS_HELP
    elif act == "info" and cid in camps:
        text = camp_card(camps[cid], get_settings(uid).get("camp_id") == cid)
    elif act == "del" and cid in camps:
        name = camps.pop(cid)["name"]
        save_camps(uid, camps)
        if get_settings(uid).get("camp_id") == cid:
            activate_camp(uid, None)
        text = f"🗑 Удалил «{html.escape(name)}».\n\n" + CAMPS_HELP
    elif act == "earn":
        await c.answer()
        return await _earnings(c.message.chat.id, c.from_user.id, c.bot)
    elif act == "rep" and cid in camps:   # готовый список роликов — отправить менеджеру на выплату
        await c.answer()
        return await _review_list(c.message.chat.id, camps, cid, c.bot)
    elif act == "add":
        await c.message.answer("Отправь <code>/addcampaign</code> и сразу ниже вставь объявление блогера.")
        return await c.answer()
    try:
        await c.message.edit_text(text, reply_markup=camps_kb(uid))
    except TelegramBadRequest:
        await c.message.answer(text, reply_markup=camps_kb(uid))
    await c.answer()


@router.message(Command("campaign"))
async def campaign(m: Message):
    """/campaign Oneshotmlbb #oneshotmlbb #ваншотмлбб — надпись канала на всё видео + обязательные теги."""
    parts = (m.text or "").split()[1:]
    uid = m.from_user.id
    if parts and parts[0].lower() in ("off", "выкл", "нет", "-"):
        set_setting(uid, "camp_label", "")
        set_setting(uid, "camp_tags", "")
        return await m.answer("✅ Кампания выключена.")
    if not parts:
        st = get_settings(uid)
        cur = (f"Сейчас: <b>{html.escape(st['camp_label'])}</b> {html.escape(st['camp_tags'])}"
               if st["camp_label"] else "Сейчас кампании нет.")
        return await m.answer(cur + "\n\nПример:\n<code>/campaign Oneshotmlbb #oneshotmlbb #ваншотмлбб</code>\n"
                              "Название канала будет крупно на всём видео, теги — первыми в тексте публикации.\n"
                              "Выключить: <code>/campaign off</code>")
    tags = " ".join(p for p in parts if p.startswith("#"))
    name = " ".join(p for p in parts if not p.startswith("#"))[:30]
    label = name if name.lower().startswith(("twitch", "kick", "youtube")) else f"TWITCH: {name}"
    set_setting(uid, "camp_label", label)
    set_setting(uid, "camp_tags", tags)
    await m.answer(f"✅ Кампания: на видео будет <b>{html.escape(label.upper())}</b>\n"
                   f"Теги: {html.escape(tags) or 'нет'}\n\nТеперь присылай стримы этого автора.")


@router.message(Command("music"))
async def music(m: Message):
    parts = (m.text or "").split()
    if len(parts) > 1 and parts[1] in ("clear", "очистить", "удалить"):
        for p in fx.music_files():
            p.unlink(missing_ok=True)
        return await m.answer("🗑 Музыка удалена.")
    files = fx.music_files()
    names = "\n".join(f"• {html.escape(p.name)}" for p in files[:20]) or "своих треков нет"
    extra = {sub: len(fx.mood_files(sub)) for sub in ("edit", *fx.MOODS) if fx.mood_files(sub)}
    if extra:   # треки в подпапках тоже идут в дело, если своих нет
        names += "\n\nЕщё в папках: " + ", ".join(
            f"{'эдит' if k == 'edit' else k} — {v}" for k, v in extra.items())
        if not files:
            names += "\n(пока своих треков нет, фоновая музыка берётся отсюда)"
    await m.answer("🎵 <b>Фоновая музыка</b>\nПришли мне аудиофайлы (mp3/m4a) — они сохранятся, и "
                   "к каждому клипу будет подмешиваться случайный трек (тише голоса).\n"
                   "Включить: /settings → ✨ Эффекты и звук.\n"
                   "⚠️ Бери музыку без авторских прав (YouTube Audio Library), иначе Content ID.\n\n"
                   f"Сейчас:\n{names}\n\nУдалить всё: <code>/music clear</code>")


FILM_BAN = cfg.DATA_DIR / "film_ban.json"   # фильмы, на которые пришла блокировка Content ID — больше не режем


def film_bans() -> list[str]:
    try:
        return json.loads(FILM_BAN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def film_banned(title: str) -> str:
    t = re.sub(r"[\W_]+", " ", (title or "").lower())
    # целыми словами: запрет «Брат» не должен задевать «Братство»
    return next((b for b in film_bans() if f" {re.sub(r'[\W_]+', ' ', b.lower()).strip()} " in f" {t.strip()} "), "")


@router.message(Command("banfilm"))
async def banfilm_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    bans = film_bans()
    if arg.startswith("-"):
        bans = [b for b in bans if b.lower() != arg[1:].strip().lower()]
    elif arg:
        bans = list(dict.fromkeys(bans + [arg[:60]]))
    FILM_BAN.write_text(json.dumps(bans, ensure_ascii=False), encoding="utf-8")
    held = ui.hold_banned() if arg and not arg.startswith("-") else 0
    await m.answer("🚫 <b>Фильмы, которые бот не режет</b> (на них была блокировка Content ID):\n"
                   + ("\n".join(f"• {html.escape(b)}" for b in bans) or "пусто")
                   + "\n\nДобавить: <code>/banfilm Siberia</code> (как в названии видео или заявке)\n"
                     "Убрать: <code>/banfilm -Siberia</code>"
                   + (f"\n\nГотовые клипы таких фильмов тоже не выложу: {held}." if held else ""))


RIGHTS_HOLD = cfg.DATA_DIR / "rights-hold.json"   # фильмы, которые проверка прав остановила: ключ → задание


def rights_hold(job: dict) -> str:
    """Отложить фильм до ответа владельца — на диск, чтобы ответ сработал и после перезапуска."""
    key = uuid.uuid4().hex[:8]
    keep = {k: job[k] for k in JOB_KEYS if k in job and k not in ("status_id", "resumed", "last_sent")}
    store.update_json(RIGHTS_HOLD, lambda d: dict([*d.items(), (key, keep)][-30:]), {}, ensure_ascii=False)
    return key


def rights_take(key: str) -> dict | None:
    got = []

    def pop(d):
        got.append(d.pop(key, None))
        return d
    store.update_json(RIGHTS_HOLD, pop, {}, ensure_ascii=False)
    return got[0]


ASK_HOLD = cfg.DATA_DIR / "ask-hold.json"   # видео, ждущие ответа владельца: ключ → {job, kind, until, msg}
ASK_CAMP_S, ASK_AI_S = 10 * 60, 30 * 60      # сколько ждём «чей стрим» и как часто сами проверяем ИИ


def _ask_save(job: dict, kind: str, wait: float, who: str = "") -> str:
    key = uuid.uuid4().hex[:8]
    keep = {k: job[k] for k in JOB_KEYS if k in job and k not in ("status_id", "resumed", "last_sent")}
    rec = {"job": keep, "kind": kind, "who": (who or job.get("label") or "")[:80], "until": time.time() + wait, "msg": job.get("status_id")}
    store.update_json(ASK_HOLD, lambda d: {**d, key: rec}, {}, ensure_ascii=False)
    return key


def _ask_take(key: str) -> dict | None:
    """Забрать видео из ожидания. Второй раз тот же ключ не отдаётся: кнопка и таймер не поставят его дважды."""
    got = []

    def pop(d):
        got.append(d.pop(key, None))
        return d
    store.update_json(ASK_HOLD, pop, {}, ensure_ascii=False)
    return got[0]


async def _ask_go(bot: Bot, rec: dict, over: dict, text: str):
    """Видео возвращается в очередь: сначала запись, потом сообщение — ответ Telegram его не потеряет."""
    job = {**rec["job"], "over": {**(rec["job"].get("over") or {}), **over}, "status_id": rec.get("msg"),
           "qid": uuid.uuid4().hex[:8], "added": time.time()}
    queue.put_nowait(job)
    jobs_sync()
    try:
        await bot.edit_message_text(text, chat_id=job["chat_id"], message_id=rec.get("msg"))
    except Exception as e:
        log.info("вопрос по видео: сообщение не обновилось: %s", e)


def _ask_owner(job: dict) -> bool:
    """Спрашиваем только владельца и только о новой ссылке, из которой ещё ничего не вышло. Перерезку не держим:
    пока она ждёт, старый клип успел бы выйти, а потом вышел бы и новый."""
    over = job.get("over") or {}
    return bool(job.get("type") == "new" and job.get("src") == "url" and not is_guest(job["uid"]) and not job.get("sent")
                and not job.get("swap") and not any(over.get(k) for k in ("test", "_replace", "ranges")))


def asks_drop(uid: int) -> list[dict]:
    """Снять с ожидания все видео человека (/cancel)."""
    keys = [k for k, r in (store.read_json(ASK_HOLD, {}) or {}).items() if r["job"].get("uid") == uid]
    return [r for k in keys if (r := _ask_take(k))]


def asks_open(uid: int) -> list[dict]:
    """Вопросы по видео, которые ждут ответа, — для мини-приложения."""
    out = []
    for key, r in (store.read_json(ASK_HOLD, {}) or {}).items():
        if r["job"].get("uid") != uid:
            continue
        opts = [["go", "Резать без ИИ"]] if r["kind"] == "ai" else \
            [[k, c.get("name") or k] for k, c in get_camps(uid).items()] + [["-", "Без стримера"]]
        out.append({"id": key, "kind": r["kind"], "who": r.get("who", ""), "opts": opts})
    return out


async def ask_answer(bot: Bot, key: str, arg: str) -> bool:
    """Ответ владельца из чата или приложения. False — это видео уже в работе."""
    rec = _ask_take(key)
    if not rec:
        return False
    if rec["kind"] == "ai":
        await _ask_go(bot, rec, {"no_ai_ok": 1}, "✂️ Режу без ИИ. Названия потом проверь.")
        return True
    camp = get_camps(rec["job"]["uid"]).get(arg)
    await _ask_go(bot, rec, {"camp_force": arg if camp else "-"},
                  f"📥 Принял: {html.escape(camp.get('name') or arg)}. Начинаю нарезку." if camp
                  else "📥 Принял: без стримера. Начинаю нарезку.")
    return True


def ask_camp_kb(key: str, uid: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"💰 {c.get('name') or k}", callback_data=f"ask:{key}:c:{k}")]
            for k, c in get_camps(uid).items()]
    return InlineKeyboardMarkup(inline_keyboard=rows + [[InlineKeyboardButton(
        text="Без стримера", callback_data=f"ask:{key}:c:-")]])


@router.callback_query(F.data.startswith("ask:"))
async def on_ask(c: CallbackQuery):
    _, key, kind, arg = c.data.split(":", 3)
    if kind == "a" and arg == "wait":
        try:
            await c.answer("Жду. Проверяю ИИ каждые полчаса и начну сам.", show_alert=True)
        except Exception as e:
            log.info("ответ на кнопку: %s", e)
        return
    took = await ask_answer(c.bot, key, arg)
    try:
        await c.answer("" if took else "Уже в работе — второй раз не ставлю.")
    except Exception as e:
        log.info("ответ на кнопку: %s", e)


async def ask_tick(bot: Bot):
    """Ответа нет: чужой стрим режем без стримера, ИИ проверяем заново."""
    now = time.time()
    due = {k: r for k, r in (store.read_json(ASK_HOLD, {}) or {}).items() if r.get("until", 0) <= now}
    alive = None
    for key, rec in due.items():
        if rec["kind"] == "camp":
            if rec := _ask_take(key):
                await _ask_go(bot, rec, {"camp_force": "-", "camp_late": 1}, "⌛ Ответа нет — режу без стримера.")
            continue
        if alive is None:
            alive = await asyncio.to_thread(ai.alive)
        if alive:
            if rec := _ask_take(key):
                await _ask_go(bot, rec, {}, "✅ ИИ снова отвечает — начинаю нарезку.")
        else:
            store.update_json(ASK_HOLD, lambda d, key=key: {k: ({**r, "until": now + ASK_AI_S} if k == key else r)
                                                           for k, r in d.items()}, {}, ensure_ascii=False)


async def ask_loop(bot: Bot):
    while True:
        try:
            await ask_tick(bot)
        except Exception:
            log.exception("ожидание ответа по видео")
        await asyncio.sleep(30)


RIGHTS_MODES = {"smart": "🔴 студии с блокировками не режу, об остальных предупреждаю",
                "warn": "только предупреждаю, режу всё", "off": "проверка выключена"}


@router.message(Command("rights"))
async def rights_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    if arg in RIGHTS_MODES:
        set_setting(m.from_user.id, "kino_rights", arg)
    elif arg:
        v = await asyncio.to_thread(rights.check, arg)   # /rights Название фильма — проверить вручную
        return await m.answer(rights.text(v) if v["level"] != "notfilm" else "Это не похоже на фильм.")
    cur = get_settings(m.from_user.id).get("kino_rights", "smart")
    await m.answer("⚖️ <b>Проверка прав на фильмы</b> (перед нарезкой: студия по базе Wikidata + твой список)\n"
                   f"Сейчас: <b>{cur}</b> — {RIGHTS_MODES.get(cur, '')}\n\n"
                   "<code>/rights smart</code> · <code>/rights warn</code> · <code>/rights off</code>\n"
                   "Проверить фильм: <code>/rights Klara and the Sun 2021</code>\n"
                   "Свой список студий: /banstudio")


@router.message(Command("banstudio"))
async def banstudio_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.startswith("-"):
        rights.set_studio(arg[1:], "")
    elif arg:
        lvl = "high"
        for k in ("medium", "ok"):
            if arg.lower().endswith(" " + k):
                lvl, arg = k, arg[: -len(k) - 1]
        rights.set_studio(arg, lvl)
    own = rights.own_studios()
    await m.answer("🏢 <b>Твой список студий</b> (важнее встроенного):\n"
                   + ("\n".join(f"• {html.escape(k)} — {v}" for k, v in own.items()) or "пусто")
                   + "\n\nНе резать: <code>/banstudio Lionsgate</code>\n"
                     "Только предупреждать: <code>/banstudio CJ ENM medium</code>\n"
                     "Считать безопасной: <code>/banstudio Blender ok</code>\n"
                     "Убрать: <code>/banstudio -Lionsgate</code>")


@router.callback_query(F.data.startswith("rightsok:"))
async def on_rights_ok(c: CallbackQuery):
    job = rights_take(c.data.split(":", 1)[1])
    if not job:
        return await c.answer("Уже взял в работу или задание устарело — тогда пришли видео заново.", show_alert=True)
    status = None
    try:   # с диска фильм уже взят: что бы ни ответил Telegram (кнопку нажали, пока бот стоял), он встаёт в очередь
        status = (await c.message.answer("⏳ Режу, несмотря на риск блокировки.")).message_id
        await c.answer()
    except Exception as e:
        log.warning("ответ на кнопку прав: %s", e)
    job = {**job, "over": {**(job.get("over") or {}), "rights_ok": 1}, "status_id": status,
           "qid": uuid.uuid4().hex[:8], "added": time.time()}
    job.pop("sent", None)
    job.pop("sent_len", None)
    job.pop("sent_spans", None)
    await queue.put(job)
    jobs_sync()


def film_probe_on(job: dict, st: dict) -> bool:
    """Спрашивать ли YouTube о правах до нарезки: только фильм владельца, который пойдёт на его киноканал."""
    g = get_global()
    return (not is_guest(job["uid"]) and not (job.get("over") or {}).get("test")
            and st.get("kino_rights", "smart") != "off" and g.get("yt_mode", "off") != "off"
            and "yt" in (g.get("platforms_kino") or ["yt"]) and ytupload.available())


async def _probe_film(bot: Bot, chat: int, job: dict, src: Path, clips: list, dur: float, workdir: Path,
                      progress, cancelled, note) -> str:
    """Проба прав по кускам выбранных сцен. Возвращает итог; сбой пробы нарезку не роняет."""
    try:
        r = await asyncio.to_thread(probe.film, src, clips, dur, workdir, progress, cancelled)
    except pipeline.Cancelled:
        raise
    except Exception as e:
        log.exception("проба фильма")
        r = {"state": "", "why": str(e)[:200]}
    finally:
        await probe.tell(bot, chat)
    job["film_probe"] = r["state"]   # после перезапуска посреди нарезки второй раз не спрашиваем
    jobs_sync()
    if r["state"] != "block":
        await note(probe.text(r))
    return r["state"]


async def _hold_film(bot: Bot, chat: int, job: dict, set_status):
    """YouTube заблокировал кусок фильма: не режем, пока владелец сам не скажет."""
    key = rights_hold({**job, "over": {**(job.get("over") or {}), "probe_ok": 1}})
    await bot.send_message(chat, probe.text({"state": "block"}) + "\n\n⏸ Не режу: такие ролики YouTube закроет.",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                               text="Всё равно резать", callback_data=f"rightsok:{key}")]]))
    await set_status("⏸ Остановил: YouTube блокирует этот фильм.", force=True)


async def _ask_hero(bot: Bot, chat: int, job: dict, src: Path, workdir: Path, progress) -> bool:
    """Сезон: прислать лица, которые чаще всех в кадре, и отложить задачу до ответа.
    False — спрашивать не о ком, режем без героя."""
    def look():
        info = pipeline.media.probe(src)
        faces = outro.film_faces(src, info, {}, lambda n: progress(f"🦸 Ищу главных героев… просмотрено кадров: {n}"))
        heroes, step = season.find_heroes(faces)
        return heroes, step, season.photo(src, info, heroes, workdir / "heroes.jpg") if heroes else None

    progress("🦸 Ищу главных героев…")
    try:
        heroes, step, pic = await asyncio.to_thread(look)
    except pipeline.Cancelled:
        raise
    except Exception as e:   # без героя сезон всё равно режется
        log.warning("поиск героев: %s", e)
        return False
    if not pic:
        return False
    key = season.hold({k: job[k] for k in JOB_KEYS if k in job and k not in ("status_id", "resumed", "last_sent")},
                      heroes, step)
    rows = [[InlineKeyboardButton(text=str(i + 1), callback_data=f"hero:{key}:{i}") for i in range(len(heroes))],
            [InlineKeyboardButton(text="🎬 Без героя — лучшие сцены", callback_data=f"hero:{key}:-1")]]
    await bot.send_photo(chat, FSInputFile(pic), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                         caption=f"🦸 <b>{html.escape(job.get('label', 'Сезон'))}</b>\n"
                                 "Про кого резать? Номер — на фото. Начну разбор, когда выберешь.")
    return True


@router.callback_query(F.data.startswith("hero:"))
async def on_hero(c: CallbackQuery):
    _, key, i = c.data.split(":", 2)
    held = season.load(key)
    try:   # кнопку могли нажать, пока бот был выключен: Telegram уже не примет ответ — задачу это терять не должно
        if not held or not held.get("asked"):
            return await c.answer("Уже выбрано или устарело — пришли видео заново", show_alert=True)
        await c.answer()
    except Exception as e:
        log.info("ответ на кнопку героя: %s", e)
        if not held or not held.get("asked"):
            return
    who = f"герой №{int(i) + 1}" if int(i) >= 0 else "без героя"
    status = await c.bot.send_message(held["job"]["chat_id"], f"📥 Принял: {who}. Ставлю сезон в очередь.")
    job = season.take(key)   # отсюда до записи очереди на диск — ни одного обращения к Telegram
    if not job:
        return   # нажали дважды — первый раз уже в очереди
    job.update(over={**(job.get("over") or {}), "hero": [key, int(i)]}, status_id=status.message_id,
               qid=uuid.uuid4().hex[:8], added=time.time())
    queue.put_nowait(job)
    jobs_sync()
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:   # старое сообщение Telegram менять не даёт
        pass


IGCLEAN: dict = {}   # найденные ролики без просмотров: токен → {"chan", "codes"} (до перезапуска бота)
IG_AUTO_MAX = 30     # за один проход автоудаления — не больше стольких роликов


async def _ig_clean(bot: Bot, chat: int, chan: str, nick: str = "", auto: bool = False) -> str:
    """Найти ролики Instagram с 0 просмотров. auto=True — удалить сразу (автоудаление включено),
    иначе прислать список с кнопкой. Возвращает короткий итог для лога."""
    from . import social
    g = get_global()
    nick = nick or g.get(f"ig_nick_{chan}", "")
    r = await asyncio.to_thread(social.zero_reels, chan, 6, nick)
    acc = "игровой" if chan == "game" else "кино"
    if not r["ok"]:
        if auto and "вход" in r["error"]:
            return "нет входа"   # аккаунт не подключён — каждый день об этом не пишем
        await bot.send_message(chat, f"❌ Instagram ({acc}-аккаунт): не смог проверить ролики — "
                                     f"{html.escape(r['error'])}")
        if r.get("shot"):
            await bot.send_photo(chat, FSInputFile(r["shot"]), caption="Так выглядела страница")
        return "ошибка"
    if r["user"] and r["user"] != g.get(f"ig_nick_{chan}"):
        set_setting(0, f"ig_nick_{chan}", r["user"])   # запомнили ник — в следующий раз не ищем
    z = r["zero"]
    head = (f"📸 Instagram @{html.escape(r['user'])}: проверил {r['total']} роликов, "
            f"без просмотров — <b>{len(z)}</b>."
            + (f"\n<i>Просмотры: {html.escape(r['how'])}</i>" if r.get("how") else ""))
    if r["suspicious"]:
        await bot.send_message(chat, head + "\nПочти у всех роликов 0 — похоже, бот не прочитал цифры. "
                                            "Ничего не удаляю, пришли этот отчёт Claude.")
        return "подозрительно"
    if not z:
        if not auto:
            await bot.send_message(chat, head)
        return "чисто"
    lines = [f"• {time.strftime('%d.%m', time.localtime(i['ts'])) + ' ' if i['ts'] else ''}"
             f"<a href=\"https://www.instagram.com/reel/{i['code']}/\">{html.escape(i['title'] or i['code'])}</a>"
             for i in z[:40]]
    more = f"\n…и ещё {len(z) - 40}" if len(z) > 40 else ""
    if auto and g.get("ig_autoclean") == "on":
        todo = z[:IG_AUTO_MAX]
        res = await asyncio.to_thread(social.delete_reels, chan, [i["code"] for i in todo])
        txt = f"🗑 Instagram @{html.escape(r['user'])}: удалил {len(res['done'])} роликов без просмотров."
        if res["failed"]:
            txt += f"\n❌ Не вышло {len(res['failed'])}: {html.escape(next(iter(res['failed'].values())))}"
        await bot.send_message(chat, txt + "\nВыключить автоудаление: /igauto off", disable_notification=True)
        if res.get("shot") and not res["done"]:
            await bot.send_photo(chat, FSInputFile(res["shot"]), caption="Где остановилось удаление")
        return f"удалено {len(res['done'])}"
    tok = uuid.uuid4().hex[:8]
    IGCLEAN[tok] = {"chan": chan, "codes": [i["code"] for i in z]}
    await bot.send_message(chat, head + "\n\n" + "\n".join(lines) + more +
                           "\n\nУдаление насовсем, вернуть нельзя. Удалять сам каждый день: /igauto on",
                           disable_web_page_preview=True,
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                               [InlineKeyboardButton(text=f"🗑 Удалить {len(z)}", callback_data=f"igdel:{tok}")],
                               [InlineKeyboardButton(text="Не удалять", callback_data=f"igdel:{tok}:no")]]))
    return f"найдено {len(z)}"


@router.message(Command("igclean"))
async def igclean_cmd(m: Message, command: CommandObject):
    """Ролики Instagram с 0 просмотров: показать список, удалить — по кнопке."""
    args = (command.args or "").split()
    chan = "game" if any(a.lower() in ("game", "игры") for a in args) else "kino"
    nick = next((a.lstrip("@") for a in args if a.lower() not in ("game", "игры", "kino", "кино")), "")
    note = await m.answer(f"🔎 Ищу ролики без просмотров в Instagram "
                          f"({'игровой' if chan == 'game' else 'кино'}-аккаунт)… Это пара минут.")
    await _ig_clean(m.bot, m.chat.id, chan, nick)
    try:
        await note.delete()
    except Exception:
        pass


@router.message(Command("igauto"))
async def igauto_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    if arg in ("on", "off"):
        set_setting(m.from_user.id, "ig_autoclean", arg)
    on = get_global().get("ig_autoclean") == "on"
    await m.answer("📸 <b>Чистка Instagram раз в сутки</b>\n"
                   + ("Сейчас: <b>удаляю сам</b> ролики старше 12 часов с 0 просмотров (до 30 за раз) и присылаю итог."
                      if on else "Сейчас: <b>только отчёт</b> — присылаю список с кнопкой «Удалить».")
                   + "\n\n<code>/igauto on</code> — удалять самому · <code>/igauto off</code> — только отчёт\n"
                     "Проверить сейчас: /igclean (кино) · /igclean game")


DAILY = cfg.DATA_DIR / "daily.json"   # когда ежедневные дела делались в последний раз


async def daily(name: str, delay: float):
    """Дождаться, когда пора: раз в сутки, а не после каждого перезапуска. delay — не раньше, чем через столько секунд."""
    await asyncio.sleep(delay)
    left = float((store.read_json(DAILY, {}) or {}).get(name) or 0) + 86400 - time.time()
    if 0 < left <= 86400:
        await asyncio.sleep(left)
    try:
        store.update_json(DAILY, lambda d: {**d, name: time.time()}, {})
    except OSError as e:   # нет места или файл занят — само дело всё равно делаем
        log.warning("daily.json: %s", e)


async def ig_auto(bot: Bot):
    """Раз в сутки (не раньше чем через 20 минут после запуска): чистка Instagram на обоих аккаунтах."""
    while True:
        await daily("ig", 1200)
        owner = next(iter(cfg.ALLOWED_USERS), 0)
        for chan in ("kino", "game"):
            try:
                if owner:
                    log.info("ig auto %s: %s", chan, await _ig_clean(bot, owner, chan, auto=True))
            except Exception:
                log.exception("ig auto %s", chan)


@router.callback_query(F.data.startswith("igdel:"))
async def on_igdel(c: CallbackQuery):
    from . import social
    parts = c.data.split(":")
    job = IGCLEAN.pop(parts[1], None)
    if len(parts) > 2:
        await c.answer("Оставил как есть")
        return await c.message.edit_reply_markup(reply_markup=None)
    if not job:
        return await c.answer("Список устарел (бот перезапускался) — пришли /igclean ещё раз.", show_alert=True)
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    st = await c.message.answer(f"🗑 Удаляю {len(job['codes'])} роликов…")
    r = await asyncio.to_thread(social.delete_reels, job["chan"], job["codes"])
    txt = f"✅ Удалено: {len(r['done'])} из {len(job['codes'])}."
    if r["failed"]:
        txt += "\n❌ Не вышло: " + "; ".join(f"{k}: {html.escape(v)}" for k, v in list(r["failed"].items())[:5])
    await st.edit_text(txt)
    if r.get("shot"):
        await c.message.answer_photo(FSInputFile(r["shot"]), caption="Где остановилось удаление")


@router.message(Command("cancel"))
async def cancel(m: Message, uid: int = 0):
    uid, removed = uid or m.from_user.id, 0
    kept = []
    while not queue.empty():
        j = queue.get_nowait()
        queue.task_done()
        if j.get("uid") == uid:
            removed += 1
            if j.get("status_id"):
                DROPPED.append((j["chat_id"], j["status_id"]))
            if j.get("live_key"):
                shutil.rmtree(j.get("workdir", ""), ignore_errors=True)
        else:
            kept.append(j)
    for j in kept:
        queue.put_nowait(j)
    for rec in asks_drop(uid):   # ждали ответа «чей стрим» или ИИ
        removed += 1
        if rec.get("msg"):
            DROPPED.append((rec["job"]["chat_id"], rec["msg"]))
    jobs_sync()
    running = STATE["job"] and STATE["job"].get("uid") == uid
    if running:
        STATE["cancel"] = True
    lives = [] if is_guest(uid) else [x for x in (stop_live(k) for k in list(LIVE)) if x]   # эфиры — владельца
    nr = None if is_guest(uid) else stop_night()
    if nr:
        lives.append(nr)
    parts = (["Останавливаю текущий монтаж."] if running else []) + \
            ([f"Убрал из очереди: {removed}."] if removed else []) + \
            ([f"Живой режим выключен: {'; '.join(lives)}."] if lives else [])
    await m.answer("🛑 " + " ".join(parts) if parts else "Нечего отменять.")
    await mark_dropped(m.bot)


@router.message(Command("stop"))
async def stop_now(m: Message):
    if not os.getenv("RUNPOD_POD_ID"):
        # домашний ПК: компьютер не выключаем — останавливаем всю работу, бот остаётся на связи
        return await cancel(m)
    await m.answer("⏸ Выключаю сервер… Включить снова: RunPod → Start.")
    ok, msg = await asyncio.to_thread(stop_pod)
    if not ok:
        await m.answer(f"Не получилось: {msg}")


SUPERVISED = os.getenv("SB_SUPERVISED") == "1"   # запущен из start_bot.bat: после выхода он обновит и поднимет бота


@router.message(Command("update", "restart"))
async def update_cmd(m: Message):
    await do_update(m)


async def do_update(m: Message):
    if not SUPERVISED:
        return await m.answer("Здесь бот запущен без автоперезапуска — обновление командой недоступно.")
    if STATE["busy"] or LIVE:
        await m.answer("🔄 Обновляю и перезапускаю. Текущее видео и очередь сохранены — после перезапуска "
                       "продолжу с того же места, готовые клипы не повторю.")
    else:
        await m.answer("🔄 Скачиваю свежую версию и перезапускаюсь. Через 1–2 минуты пришлю «бот запущен».")
    ui.PUBLISHING["stop"] = True   # новых выкладок не начинаем, начатую дожидаемся: оборванная может выйти дважды
    try:
        if ui.PUBLISHING["cid"]:
            t0 = time.time()
            asyncio.create_task(m.answer("⬆️ Сейчас выкладывается клип. Дождусь его (не дольше 10 минут) "
                                         "и перезапущусь."))
            while ui.PUBLISHING["cid"] and time.time() - t0 < 600:
                await asyncio.sleep(2)
        for k in list(LIVE):
            stop_live(k, keep=True)
        await asyncio.sleep(1)
    finally:   # выкладка уже остановлена — перезапуститься надо при любом сбое
        try:
            PLANNED["exit"] = True
            jobs_sync()
            night_planned()
        finally:
            tunnel.kill_old()
            os._exit(0)


@router.message(Command("anydesk"))
async def anydesk_cmd(m: Message):
    await m.answer("🖥 Запускаю AnyDesk и Claude на ПК…")
    await m.answer(pcapps.report(await asyncio.to_thread(pcapps.launch)))


@router.message(Command("log"))
async def log_cmd(m: Message):
    path = Path(os.getenv("SB_LOG", "")) if os.getenv("SB_LOG") else None
    if not path or not path.exists():
        return await m.answer("Файла лога нет.")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
    text = "\n".join(lines)[-3500:]
    await m.answer(f"<pre>{html.escape(text) or 'пусто'}</pre>")


def _env_set(key: str, value: str):
    """Записывает KEY=value в .env (заменяет строку или дописывает)."""
    path = Path(__file__).resolve().parent.parent / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [ln for ln in lines if not ln.startswith(key + "=")] + [f"{key}={value}"]
    tmp = path.with_name(".env.tmp")   # сразу целиком: выключился ПК посреди записи — старый .env остаётся
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):   # файл на миг занят антивирусом или редактором
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.2)
    finally:
        tmp.unlink(missing_ok=True)
    os.environ[key] = value


# сам ставим только ключи Gemini и официальные ключи Claude; другие «sk-…» (посредники, OpenAI, чужие сервисы)
# никуда не шлём — только подсказываем /aikey с адресом посредника
KEY_RE = re.compile(r"(?<![\w/.\-])(AIza[0-9A-Za-z_\-]{30,}|sk-ant-[0-9A-Za-z_\-]{20,})")
LOOSE_KEY_RE = re.compile(r"(?<![\w/.\-=?&#%])sk-[0-9A-Za-z_\-]{20,}")   # не внутри ссылок (…&t=sk-…)


@router.message(F.text.regexp(KEY_RE, mode=RegexpMode.SEARCH))
async def aikey_pasted(m: Message):
    """Ключ прислали как угодно — без команды, с лишним текстом, с большой буквы: всё равно ставим."""
    log.info("aikey: ключ найден в сообщении")
    await set_ai_key(m, KEY_RE.search(m.text).group(1))


@router.message(Command("aikey", ignore_case=True))
async def aikey_cmd(m: Message, command: CommandObject):
    key = " ".join((command.args or "").split()[:2])   # ключ [+ адрес посредника]
    log.info("aikey: команда получена (%s)", "с ключом" if key else "без ключа")
    await set_ai_key(m, key)


@router.message(F.text.regexp(LOOSE_KEY_RE, mode=RegexpMode.SEARCH))
async def aikey_hint(m: Message):
    """Похоже на ключ, но не Gemini и не Claude: никуда не отправляем, убираем из переписки и подсказываем."""
    log.info("aikey: похоже на ключ посредника — не отправляю, подсказываю /aikey")
    try:
        await m.delete()
    except Exception:
        pass
    await m.answer("🔑 Похоже на ключ. Сам такой ключ никуда не отправляю. Если это ключ посредника Claude, "
                   "пришли его с адресом посредника:\n<code>/aikey sk-… https://адрес</code>")


def parse_key_arg(arg: str, saved_base: str = "") -> tuple[str, str, str]:
    """«ключ [адрес]» → (ключ, адрес посредника, ошибка). Посредник — только явно: адрес https:// в команде
    или уже сохранённый; без них ключ «sk-…» (не sk-ant-) никуда не отправляем."""
    key, _, base = (arg or "").strip().partition(" ")
    base = base.strip().rstrip("/")
    if base and not base.startswith("https://"):
        return key, "", "Адрес посредника должен начинаться с https://"
    if key.startswith("AIza"):   # Gemini — адрес посредника к нему не относится
        return key, "", ""
    if key.startswith("sk-ant-"):
        return key, base, ""
    if key.startswith("sk-"):
        base = base or (saved_base if saved_base.startswith("https://") else "")
        if not base:
            return key, "", ("Это ключ посредника, а не Claude. Пришли его вместе с адресом посредника:\n"
                             "<code>/aikey sk-… https://адрес</code>")
    return key, base, ""


async def set_ai_key(m: Message, key: str):
    if not key:
        now = ai.llm_name() or "не подключён"
        return await m.answer(
            f"🧠 ИИ сейчас: <b>{now}</b>.\n\nБесплатно: возьми ключ Gemini на aistudio.google.com/apikey "
            "(кнопка Create API key) и пришли сюда:\n<code>/aikey AIza…</code>\n"
            "Ключ посредника Claude (mwapi и т.п.): <code>/aikey sk-… https://api.mwapi.dev</code>\n"
            "Ключ Claude (sk-ant-…) тоже присылай: оба работают вместе — Claude основной, Gemini запасной.\n"
            "<code>/aikey off</code> — отключить ИИ.")
    try:
        await m.delete()   # ключ не должен висеть в переписке
    except Exception:
        pass
    if key.lower() == "off":
        for k in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
            _env_set(k, "")
        cfg.GEMINI_API_KEY = cfg.ANTHROPIC_API_KEY = ""
        cfg.LLM_ON = False
        return await m.answer("🧠 ИИ отключён.")
    key, base, err = parse_key_arg(key, cfg.ANTHROPIC_BASE_URL)
    if err:
        return await m.answer(err)
    saved = (cfg.ANTHROPIC_API_KEY, cfg.GEMINI_API_KEY)
    saved_base = cfg.ANTHROPIC_BASE_URL
    if base or key.startswith("sk-"):   # sk-ant- — официальный Claude, другие sk- — посредник (mwapi и т.п.)
        cfg.ANTHROPIC_BASE_URL = base
        cfg.ANTHROPIC_API_KEY, cfg.GEMINI_API_KEY = key, ""   # проверяем только новый ключ
    elif key.startswith("AIza") or len(key) >= 30:
        cfg.GEMINI_API_KEY, cfg.ANTHROPIC_API_KEY = key, ""
    else:
        return await m.answer("Это не похоже на ключ. Ключ Gemini начинается с <code>AIza</code>, Claude — с <code>sk-ant-</code>.")
    is_gem = bool(cfg.GEMINI_API_KEY)
    cfg.LLM_ON = True
    msg = await m.answer("🧠 Проверяю ключ…")
    try:
        await asyncio.to_thread(ai.check_key)
    except Exception as e:
        log.warning("aikey: ключ не подошёл: %s", str(e)[:400])
        if not (is_gem and any(c in str(e) for c in ("Gemini 503", "Gemini 500", "Gemini 429"))):
            cfg.ANTHROPIC_API_KEY, cfg.GEMINI_API_KEY = saved
            cfg.ANTHROPIC_BASE_URL = saved_base
            cfg.LLM_ON = bool(cfg.ANTHROPIC_API_KEY or cfg.GEMINI_API_KEY)
            why = ai.gemini_error_text(e) if is_gem else str(e)[:300]
            return await msg.edit_text(f"❌ Ключ не подошёл. {html.escape(why)}")
        # Google ключ принял, просто сейчас перегружен или лимит — сохраняем, бот повторит позже сам
    # оба ключа живут вместе: Claude — основной, Gemini — запасной, когда Claude недоступен
    if is_gem:
        cfg.ANTHROPIC_API_KEY = saved[0]
    else:
        cfg.GEMINI_API_KEY = saved[1]
    cfg.LLM_ON = True
    _env_set("ANTHROPIC_API_KEY", cfg.ANTHROPIC_API_KEY)
    _env_set("ANTHROPIC_BASE_URL", cfg.ANTHROPIC_BASE_URL)
    _env_set("GEMINI_API_KEY", cfg.GEMINI_API_KEY)
    both = cfg.ANTHROPIC_API_KEY and cfg.GEMINI_API_KEY
    tail = ("Claude работает основным, Gemini подхватывает, если Claude упал или кончился баланс."
            if both else ("Можно добавить и второй ключ: " + ("Gemini (AIza…) — запасным." if not is_gem
                                                                  else "Claude (sk-ant-…) — основным.")))
    await msg.edit_text(f"✅ ИИ подключён: <b>{ai.llm_name()}</b>, ключ сохранён.\n{tail}")




# ---------- /campfix: проверить вышедшие игровые Shorts по условиям стримера и исправить ----------
CAMPFIX: dict[int, dict] = {}
CAMPFIX_PAGE = 8          # роликов на странице (у Telegram лимит ~100 кнопок на сообщение)
CAMPFIX_DAYS = 60         # сколько дней журнала публикаций смотрим
_MOVIE_T = re.compile(r"(?i)\| фильм|#фильм|#кино|#сериал")


def _is_film(title: str, rec: dict | None = None) -> bool:
    """Ролик фильма, а не игры. rec — запись журнала. «Часть 2» бывает у обоих: старые ролики фильмов узнаём
    по тому, что из хэштегов у них только #shorts, а в журнале нет ни канала, ни стримера."""
    rec, title = rec or {}, title or ""
    if _MOVIE_T.search(title) or rec.get("chan") == "kino":
        return True
    if rec.get("chan") or rec.get("camp"):
        return False
    return bool(re.search(r"(?i)часть \d", title)) and not re.search(r"(?i)#(?!shorts\b)\w", title)


def _tnorm(t: str) -> str:
    """Название целиком: у частей одной истории первые слова одинаковые. 100 — предел названия на YouTube."""
    from . import earn
    return earn.title_key((t or "")[:100])


def _extra_copies(vids: list[dict], infos: dict) -> set[str]:
    """id лишних копий. Из роликов с одним названием оригинал — где больше просмотров, при равенстве — старший."""
    groups: dict[str, list[dict]] = {}
    for v in vids:   # канал отдаёт новые первыми
        if v["dup"]:
            groups.setdefault(_tnorm(v["title"]), []).append(v)

    def rank(v):
        views = (infos.get(v["id"]) or {}).get("views")
        return views if views is not None else v["views"] or 0
    return {v["id"] for g in groups.values() for best in [max(reversed(g), key=rank)] for v in g if v is not best}


def _views_txt(v) -> str:
    if v is None:
        return ""
    return f"{v / 1e6:.1f}M".replace(".0M", "M") if v >= 10 ** 6 else (
        f"{v / 1e3:.1f}K".replace(".0K", "K") if v >= 1000 else str(v))


def _channel_shorts_list(limit: int = 200) -> tuple[list[dict], str]:
    """Все Shorts игрового канала (новые первыми): [{id, title, views}], текст ошибки. Каждая копия отдельно —
    раньше копии с одинаковым названием склеивались в одну, и копию с просмотрами нельзя было выбрать."""
    try:
        from yt_dlp import YoutubeDL
        url = f"https://www.youtube.com/channel/{ytupload.CHANNELS['game']['id']}/shorts"
        with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": limit, "skip_download": True}) as y:
            ents = y.extract_info(url, download=False).get("entries") or []
        return [{"id": e["id"], "title": e.get("title") or e["id"],
                 "views": e.get("view_count") if isinstance(e.get("view_count"), int) else None}
                for e in ents if e.get("id")], ""
    except Exception as e:
        log.warning("shorts list: %s", e)
        return [], str(e)[:120]


def _game_shorts(days: int = CAMPFIX_DAYS) -> tuple[list[dict], str]:
    """Игровые Shorts для /campfix: весь список канала + ролики из журнала публикаций за N дней.
    [{id, title, views, pub (время выкладки из журнала или 0), dup}], ошибка списка канала."""
    from . import earn
    chan, err = _channel_shorts_list()
    skip = ytupload.campfix_skip_ids()   # удалённые ботом и те, что Studio канала не открывает
    chan = [x for x in chan if x["id"] not in skip]
    by_title: dict[str, list[str]] = {}
    for x in chan:
        by_title.setdefault(_tnorm(x["title"]), []).append(x["id"])
    try:
        lines = (cfg.DATA_DIR / "publog.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    recs, known = [], {}   # known: id → канал и стример из журнала
    for ln in lines:
        try:
            x = json.loads(ln)
        except ValueError:
            continue
        if x.get("plat") != "yt" or not x.get("ok"):
            continue
        m = re.search(r"/shorts/([\w-]{6,})", x.get("url") or "")
        recs.append((x, m))
        if m:
            known.setdefault(m.group(1), {}).update({k: x[k] for k in ("chan", "camp") if x.get(k)})
    items: dict[str, dict] = {x["id"]: {**x, "pub": 0.0} for x in chan if not _is_film(x["title"], known.get(x["id"]))}
    for x, m in recs:
        t = x.get("title", "")
        if _is_film(t, known.get(m.group(1)) if m else x):
            continue
        # старые записи хранили ссылку на канал вместо видео — берём ВСЕ копии с таким названием
        ids = [m.group(1)] if m else by_title.get(_tnorm(t), [])
        for vid in ids:
            if vid in skip:
                continue
            ts = x.get("pub") or x.get("ts") or 0
            it = items.get(vid)
            if it is None:
                if time.time() - (x.get("ts") or 0) > days * 86400:
                    continue
                it = items[vid] = {"id": vid, "title": t, "views": None, "pub": 0.0}
            if ts and (not it["pub"] or ts < it["pub"]):
                it["pub"] = ts
    out = list(items.values())
    cnt: dict[str, int] = {}
    for it in out:
        k = _tnorm(it["title"])
        cnt[k] = cnt.get(k, 0) + 1
    for it in out:
        k = _tnorm(it["title"])
        it["dup"] = cnt[k] > 1 and not earn.is_generic(k)
    return out, err


@router.message(Command("campfix"))
async def campfix_cmd(m: Message):
    await campfix_open(m, m.from_user.id)


async def campfix_open(m: Message, uid: int):
    """Шаг 1 — чей это стрим: у каждого стримера свои теги."""
    camps = get_camps(uid)
    rows0 = [[InlineKeyboardButton(text="🧹 Ролики не по теме канала", callback_data="campfix:off")]]
    if not camps:
        return await m.answer("Кампаний нет — добавь в /campaigns. Проверить канал на ролики не по теме можно и так.",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows0))
    rows = [[InlineKeyboardButton(text=f"💰 {c['name']}", callback_data=f"campfix:c:{cid}")]
            for cid, c in camps.items()]
    rows.append([InlineKeyboardButton(text="🧹 Найти ролики не по теме канала", callback_data="campfix:off")])
    auto = get_global().get("campfix_auto", "on") == "on"
    rows.append([InlineKeyboardButton(text=f"🤖 Чинить само раз в сутки: {'вкл' if auto else 'выкл'}",
                                      callback_data="campfix:auto")])
    await m.answer("🏷 <b>Проверка тегов</b>\n\n"
                   "Стример платит, только если в названии и описании ролика есть его теги и нет чужих.\n"
                   "Выбери стримера — бот найдёт его ролики на канале, покажет, где что не так, "
                   "и одной кнопкой допишет нужные теги.",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _campfix_view(uid: int):
    d = CAMPFIX[uid]
    names = {cid: c["name"] for cid, c in get_camps(uid).items()}
    items, page = d["items"], d["page"]
    pages = max(1, -(-len(items) // CAMPFIX_PAGE))
    page = d["page"] = min(max(0, page), pages - 1)
    rows = []
    for i in range(page * CAMPFIX_PAGE, min(len(items), (page + 1) * CAMPFIX_PAGE)):
        it = items[i]
        own = it["own"]
        who = "" if not own else (" · уже его" if own == d["cid"] else f" · {names.get(own, own)}")
        vw = _views_txt(it["views"])
        text = (("✅ " if it["on"] else "⬜ ") + (f"{vw}👁 " if vw else "") + ("⚠️" if it["dup"] else "")
                + (re.sub(r"\s*#\S+", "", it["title"]).strip() or it["title"])[:30] + who)
        rows.append([InlineKeyboardButton(text=text, callback_data=f"campfix:t:{i}")])
    if pages > 1:
        rows.append([InlineKeyboardButton(text="◀️", callback_data=f"campfix:p:{page - 1}"),
                     InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"campfix:p:{page}"),
                     InlineKeyboardButton(text="▶️", callback_data=f"campfix:p:{page + 1}")])
    rows.append([InlineKeyboardButton(text=f"🏷 Применить ({sum(1 for x in items if x['on'])})",
                                      callback_data="campfix:go"),
                 InlineKeyboardButton(text="✖️ Отмена", callback_data="campfix:no")])
    his = sum(1 for x in items if x["own"] == d["cid"])
    dups = sum(1 for x in items if x["dup"])
    text = (f"➕ <b>{html.escape(d['name'])}: отметь его ролики</b>\n\n"
            f"Нажми на ролики, где он есть, потом «Применить». В них появятся теги "
            f"<b>{html.escape(d['tags'])}</b>, а чужие теги уберу.\n"
            f"Уже его: {his} из {len(items)}. 👁 — просмотры, после «·» — чей ролик сейчас.")
    if dups:
        text += ("\n⚠️ — у ролика есть копия с тем же названием. Стример платит за клип один раз: "
                 "отмечай копию с бо́льшими просмотрами, лишнюю удали в Studio.")
    if d.get("err"):
        text += f"\n❗ Список канала не открылся ({html.escape(d['err'])}) — показываю только журнал бота."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _camp_rules_line(c: dict) -> str:
    """Условия кампании одной строкой — что бот проверяет у каждого ролика."""
    from . import earn
    req = earn.camp_req(c)
    bits = []
    if req["tags"]:
        bits.append("теги " + " ".join(req["tags"]) + " в названии и описании")
    if req.get("nick_in_title"):
        bits.append("ник в названии")
    if req.get("desc_line"):
        bits.append(f"строка в описании «{req['desc_line'][:50]}»")
    if req["min_len"]:
        bits.append(f"от {req['min_len']} с")
    if req.get("max_len"):
        bits.append(f"до {req['max_len']} с")
    if req.get("platforms"):
        bits.append("площадки: " + ", ".join(req["platforms"]))
    bits.append("без чужих тегов и повторов")
    bits.append(f"просмотры считают {earn.window_days(c)} дн")
    out = "📋 Условия: " + "; ".join(bits) + "."
    if req.get("other"):
        out += "\n✋ Бот не проверит, глянь сам: " + req["other"]
    return out


async def _campfix_scan(uid: int, cid: str, prog=None) -> dict:
    """Найти ВСЕ ролики стримера на канале и проверить каждый по ВСЕМ его условиям.
    Общая часть для /campfix (с кнопками) и автоисправления раз в сутки."""
    from . import earn
    prog = prog or (lambda t: None)
    camps = get_camps(uid)
    camp = camps[cid]
    if "req" not in camp and (camp.get("raw") or camp.get("rules")):   # кампания до разбора условий — перечитать
        camp["req"] = await asyncio.to_thread(ai.campaign_rules, camp.get("raw") or camp.get("rules"))
        save_camps(uid, camps)
    own = earn.owners()
    vids, err = await asyncio.to_thread(_game_shorts)
    tags = (camp.get("tags") or "").split()
    req = earn.camp_req(camp)
    nick = (req.get("nick") or (camp.get("label") or "").split(":")[-1]).strip().lstrip("@")
    nick_re = re.compile(r"(?i)(?<![\w])#?" + re.escape(nick) + r"(?![\w])") if len(nick) >= 3 else None

    def by_text(text: str) -> bool:   # теги стримера или его ник в тексте
        return any(earn._has(t, text) for t in tags) or bool(nick_re and nick_re.search(text))
    # сразу его: привязка в журнале, теги или ник в названии. Остальные ролики без привязки к другим
    # стримерам открываем и ищем теги/ник в описании
    quick = [v for v in vids if own.get(v["id"], {}).get("camp") == cid or by_text(v["title"])]
    qid = {v["id"] for v in quick}
    rest = [v for v in vids if v["id"] not in qid and not own.get(v["id"], {}).get("camp")]
    todo = quick + rest

    def fetch_all() -> dict:
        from concurrent.futures import ThreadPoolExecutor
        res, done = {}, [0]

        def one(v):
            try:
                res[v["id"]] = earn._info(v["id"])
            except Exception as e:
                res[v["id"]] = None
                errs.append(re.sub(r"^ERROR:\s*(\[[^\]]*\]\s*)*", "", str(e)).strip())
                log.info("campfix check %s: %s", v["id"], str(e)[:200])
            done[0] += 1
            if done[0] % 5 == 0 or done[0] == len(todo):
                prog(f"🔍 {html.escape(camp['name'])}: открываю ролики канала {done[0]}/{len(todo)}…")
        with ThreadPoolExecutor(2) as ex:   # 4 сразу YouTube чаще принимает за бота
            list(ex.map(one, todo))
        return res
    errs: list[str] = []
    infos = await asyncio.to_thread(fetch_all) if todo else {}
    found = [v for v in rest if infos.get(v["id"]) and
             (earn.detect_camp(infos[v["id"]], camps, None) == cid or
              by_text(infos[v["id"]]["title"] + "\n" + infos[v["id"]]["desc"]))]
    # ни тегов, ни ника в тексте — ник может быть только на самом видео («TWITCH: ник»): читаем обложку
    blind = [v for v in rest if infos.get(v["id"]) and v not in found and not earn.detect_camp(infos[v["id"]], camps, None)]
    seen = {}
    if blind and nick:
        nicks = [(earn.camp_req(c2).get("nick") or (c2.get("label") or "").split(":")[-1]).strip().lstrip("@")
                 for c2 in camps.values()]
        seen = await asyncio.to_thread(ai.nicks_on_videos, [v["id"] for v in blind], nicks, prog)
    by_pic = [v for v in blind if seen.get(v["id"], "").lower() == nick.lower()]
    cand = quick + found + by_pic
    extra = _extra_copies(vids, infos)   # деньги платят за одну копию — отказ только у лишних
    ok, fix, old, manual, gone, hand = 0, [], [], [], 0, set()
    win = earn.window_days(camp)
    for v in cand:
        i = infos.get(v["id"])
        if not i:
            # YouTube не отдал данные ролика (не значит, что его нет): этот ролик уже его — правим прямо
            # в Studio, она сама покажет текущее название и описание, а лишнее не тронет
            gone += 1
            item = {"id": v["id"], "title": v["title"], "pub": v["pub"] or 0, "why": ["проверю прямо в Studio"],
                    "dup": v["dup"]}
            closed = bool(v["pub"]) and (time.time() - v["pub"]) / 86400 > win
            (old if closed else fix).append(item)
            continue
        chk = earn.check(i, cid, camps, own.get(v["id"]), dup=v["id"] in extra)
        hand.update(chk["hand"])
        item = {"id": v["id"], "title": i["title"] or v["title"], "pub": v["pub"] or i.get("ts") or 0,
                "why": chk["fix"] + chk["manual"], "dup": v["dup"]}
        if chk["fix"]:
            (old if chk["closed"] else fix).append(item)
        if chk["manual"]:
            manual.append(item)
        if not chk["fix"] and not chk["manual"]:
            ok += 1
    others = [t for cid2, c2 in camps.items() if cid2 != cid for t in (c2.get("tags") or "").split()
              if t.lower() not in {w.lower() for w in tags} | {"#shorts"}]
    return {"camp": camp, "cid": cid, "name": camp["name"], "tags": camp.get("tags", ""), "err": err, "nick": nick,
            "vids": len(vids), "cand": cand, "by_pic": by_pic, "ok": ok, "fix": fix, "old": old, "manual": manual,
            "gone": gone, "gone_why": errs[0][:120] if errs else "", "hand": hand, "others": others,
            "fix_nick": nick if req.get("nick_in_title") else "", "line": (req.get("desc_line") or "").strip()}


def _campfix_write(cid: str, sel: list[dict], res: dict):
    """Исправленные ролики — в журнал публикаций (отчёт 📄 и заработок), окно оплаты — от выхода ролика."""
    done = set(res["done"]) | set(res["skipped"])   # skipped — теги и так верные: только привязка к стримеру
    with (cfg.DATA_DIR / "publog.jsonl").open("a", encoding="utf-8") as f:
        for x in sel:
            if x["id"] in done:
                f.write(json.dumps({"ts": time.time(), "pub": x.get("pub") or None, "plat": "yt",
                                    "title": x["title"], "ok": True, "url": f"https://youtube.com/shorts/{x['id']}",
                                    "camp": cid, "fixed": True, "changed": x["id"] in res["done"]},
                                   ensure_ascii=False) + "\n")


async def _campfix_check(c: CallbackQuery, uid: int, cid: str):
    """Шаг 2 — проверить ВСЕ ролики стримера по ВСЕМ его условиям и предложить исправить то, что
    исправляется правкой названия/описания. Остальное — список, что сделать руками."""
    camp = get_camps(uid)[cid]
    await _safe_edit(c.message, f"🔍 {html.escape(camp['name'])}: собираю ролики канала…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(c.message, t), loop)
    r = await _campfix_scan(uid, cid, prog)
    camp = r["camp"]
    rows_nav = [[InlineKeyboardButton(text="➕ Отметить его ролики вручную", callback_data="campfix:l")],
                [InlineKeyboardButton(text="✖️ Закрыть", callback_data="campfix:no")]]
    CAMPFIX[uid] = {"cid": cid, "name": camp["name"], "tags": camp.get("tags", ""), "mid": c.message.message_id,
                    "fix": r["fix"] + r["old"], "nick": r["fix_nick"], "line": r["line"]}
    if not r["cand"]:
        return await c.message.edit_text(
            f"🔍 <b>{html.escape(camp['name'])}</b>\n\nСреди {r['vids']} Shorts канала его роликов не нашёл: "
            "нигде нет его тегов или ника.\nЕсли его клипы на канале есть — отметь их вручную, и бот допишет теги.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows_nav))
    fix, manual = r["fix"] + r["old"], r["manual"]
    only_manual = [x for x in manual if x not in fix]
    CAMPFIX[uid].update(scan=r)
    n = len(r["cand"])
    lines = [f"🔍 <b>{html.escape(camp['name'])}</b> — нашёл его роликов: {n}", "",
             f"✅ В порядке: {r['ok']}"]
    if fix:
        lines.append(f"🛠 Нет тегов или есть чужие: {len(fix)} — <b>исправлю кнопкой ниже</b>")
    if only_manual:
        lines.append(f"✋ Тегами не исправить: {len(only_manual)} (короткий ролик или копия) — денег за них не будет")
    if r["gone"]:
        lines.append(f"❔ Не открылись с YouTube: {r['gone']} — исправлю их прямо в Studio")
    lines.append("")
    lines.append("Что сделает «Исправить»: допишет в название и описание "
                 f"<b>{html.escape(camp.get('tags', ''))}</b> и уберёт теги других стримеров. Видео не трогает."
                 if fix else "Исправлять нечего 👍")
    if r["err"]:
        lines.append(f"❗ Список канала не открылся ({html.escape(r['err'])}) — проверил только ролики из журнала бота.")
    kb = [[InlineKeyboardButton(text=f"🛠 Исправить {len(fix)}", callback_data="campfix:fx")]] if fix else []
    kb.append([InlineKeyboardButton(text="📋 Какие ролики", callback_data="campfix:det"),
               InlineKeyboardButton(text="📜 Условия стримера", callback_data="campfix:rul")])
    kb.append([InlineKeyboardButton(text="➕ Отметить его ролики вручную", callback_data="campfix:l")])
    kb.append([InlineKeyboardButton(text="✖️ Закрыть", callback_data="campfix:no")])
    await c.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
                              disable_web_page_preview=True)


def _campfix_details(r: dict) -> str:
    """Список роликов по группам — по кнопке «📋 Какие ролики»."""
    def lst(xs, why=True):
        return "\n".join(f"• <a href='https://youtube.com/shorts/{x['id']}'>{html.escape(x['title'][:40])}</a>"
                         + (f" — {html.escape('; '.join(x['why']))}" if why and x.get("why") else "") for x in xs[:15]) + \
            (f"\n…и ещё {len(xs) - 15}" if len(xs) > 15 else "")
    fix = r["fix"] + r["old"]
    man = [x for x in r["manual"] if x not in fix]
    out = [f"📋 <b>{html.escape(r['name'])}: ролики</b>"]
    if fix:
        out.append(f"🛠 Исправлю ({len(fix)}):\n" + lst(fix))
    if man:
        out.append(f"✋ Тегами не исправить ({len(man)}):\n" + lst(man))
    if r["old"]:
        out.append(f"⌛ У {len(r['old'])} из исправляемых 14 дней учёта уже прошли — денег не добавят, "
                   "но ролики будут по условиям.")
    if r["hand"]:
        out.append("👀 Глазами проверь в самом видео: " + ", ".join(sorted(r["hand"])) + ".")
    return "\n\n".join(out)[:4000]


async def _campfix_list(c: CallbackQuery, uid: int, cid: str):
    """Ручная привязка: весь список Shorts канала, отметить ролики этого стримера."""
    camp = get_camps(uid)[cid]
    await _safe_edit(c.message, f"🏷 {html.escape(camp['name'])}: загружаю список Shorts канала…")
    from . import earn
    own = earn.owners()
    vids, err = await asyncio.to_thread(_game_shorts)   # yt-dlp — в потоке, чтобы бот не замирал
    if not vids:
        CAMPFIX.pop(uid, None)
        return await _safe_edit(c.message, "Игровых Shorts не нашёл: ни на канале, ни в журнале бота за "
                                           f"{CAMPFIX_DAYS} дней." + (f"\n❗ {html.escape(err)}" if err else ""))
    items = [{**v, "on": False, "own": own.get(v["id"], {}).get("camp", "")} for v in vids]
    items.sort(key=lambda x: x["own"] == cid)   # ещё не его — сверху (порядок внутри групп сохраняется)
    CAMPFIX[uid] = {"cid": cid, "name": camp["name"], "tags": camp.get("tags", ""), "items": items,
                    "page": 0, "err": err, "mid": c.message.message_id}
    text, kb = _campfix_view(uid)
    await c.message.edit_text(text, reply_markup=kb)


async def _campfix_apply(c: CallbackQuery, uid: int, d: dict, sel: list[dict]):
    """Правка в Studio: теги этого стримера (и ник/строка, если требуют), чужие теги — убрать."""
    msg = await c.message.edit_text(f"🏷 Открываю Studio, правлю {len(sel)} ролик(ов)…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    mine = {w.lower() for w in d["tags"].split()} | {"#shorts"}   # общие теги и #shorts чужими не считаем
    others = [t for cid2, c2 in get_camps(uid).items() if cid2 != d["cid"] for t in (c2.get("tags") or "").split()
              if t.lower() not in mine]
    res = await asyncio.to_thread(ytupload.set_campaign_tags, [x["id"] for x in sel], d["tags"], others, "game",
                                  prog, d.get("nick", ""), d.get("line", ""))
    _campfix_write(d["cid"], sel, res)
    done = set(res["done"]) | set(res["skipped"])
    title = {x["id"]: x["title"] for x in sel}
    text = (f"✅ <b>{html.escape(d['name'])}: готово</b>\n\n"
            f"Исправлено роликов: {len(res['done'])}\n"
            + (f"Уже были в порядке: {len(res['skipped'])}\n" if res["skipped"] else "")
            + (f"Не получилось: {len(res['failed'])}\n" if res["failed"] else "")
            + f"\nВ названии и описании теперь {html.escape(d['tags'])}, чужих тегов нет.")
    if res.get("missing"):
        text += ("\n\n🗑 Нет на канале, больше не трогаю:\n"
                 + "\n".join(f"• {html.escape(title.get(k, k)[:40])}: {html.escape(v)}" for k, v in res["missing"].items()))
    if res["failed"]:
        text += "\n\n❌ Не получилось:\n" + "\n".join(f"• {html.escape(title.get(k, k)[:40])}: {html.escape(v)}"
                                                      for k, v in res["failed"].items())
        text += "\nНажми «🏷 Проверить теги» ещё раз — бот попробует снова."
    twins = {}
    for x in sel:
        if x.get("dup") and x["id"] in done:
            twins.setdefault(_tnorm(x["title"]), []).append(x["title"])
    twins = [v[0] for v in twins.values() if len(v) > 1]
    if twins:
        text += ("\n⚠️ Привязал несколько копий одного клипа: " + "; ".join(html.escape(t[:30]) for t in twins)
                 + ". Заплатят за одну — лишние удали в Studio.")
    text += "\n\nСсылки для оплаты стримеру — 💵 Деньги → 💰 Стримеры → 📄."
    await _safe_edit(msg, text[:4000])
    if res["failed"] and res.get("shot"):
        try:
            await c.message.answer_photo(FSInputFile(res["shot"]), caption="Так выглядела Studio, когда не вышло")
        except Exception:
            log.exception("campfix: скрин")


def _offtopic_view(uid: int):
    d = CAMPFIX[uid]
    items = d["items"]
    pages = max(1, -(-len(items) // CAMPFIX_PAGE))
    page = d["page"] = min(max(0, d["page"]), pages - 1)
    rows = []
    for i in range(page * CAMPFIX_PAGE, min(len(items), (page + 1) * CAMPFIX_PAGE)):
        it = items[i]
        vw = _views_txt(it["views"])
        rows.append([InlineKeyboardButton(
            text=("✅ " if it["on"] else "⬜ ") + ("💰" if it["own"] else "") + (f"{vw}👁 " if vw else "")
            + (re.sub(r"\s*#\S+", "", it["title"]).strip() or it["title"])[:28] + f" · {it['why'][:20]}",
            callback_data=f"campfix:ot:{i}")])
    if pages > 1:
        rows.append([InlineKeyboardButton(text="◀️", callback_data=f"campfix:op:{page - 1}"),
                     InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"campfix:op:{page}"),
                     InlineKeyboardButton(text="▶️", callback_data=f"campfix:op:{page + 1}")])
    n = sum(1 for x in items if x["on"])
    rows.append([InlineKeyboardButton(text="☑️ Отметить все" if n < len(items) else "⬜ Снять все",
                                      callback_data="campfix:oa"),
                 InlineKeyboardButton(text=f"🗑 Удалить ({n})", callback_data="campfix:od")])
    rows.append([InlineKeyboardButton(text="✖️ Закрыть", callback_data="campfix:no")])
    text = (f"🧹 <b>{html.escape(ytupload.CHANNELS['game']['name'])}</b>: не по теме канала — {len(items)} "
            f"из {d['total']} Shorts.\nОтметь, что убрать. 👁 — просмотры, 💰 — ролик привязан к кампании "
            "(за него могут платить).")
    if not d["ai"]:
        text += "\n❗ ИИ не подключён — нашёл только по названию (фильмы и сериалы)."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _offtopic_start(c: CallbackQuery, uid: int):
    from . import earn
    await _safe_edit(c.message, "🧹 Загружаю список Shorts канала…")
    chan, err = await asyncio.to_thread(_channel_shorts_list)
    if not chan:
        return await _safe_edit(c.message, "Список Shorts канала не открылся" + (f": {html.escape(err)}" if err else "."))
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(c.message, t), loop)
    off, used_ai = await asyncio.to_thread(ai.offtopic, chan, prog)
    own = earn.owners()
    items = [{**x, "why": off[x["id"]], "on": False, "own": own.get(x["id"], {}).get("camp", "")}
             for x in chan if x["id"] in off]
    if not items:
        CAMPFIX.pop(uid, None)
        return await _safe_edit(c.message, f"🧹 Все {len(chan)} Shorts канала по теме — убирать нечего."
                                + ("" if used_ai else "\n❗ ИИ не подключён — проверил только названия."))
    CAMPFIX[uid] = {"mode": "off", "items": items, "page": 0, "total": len(chan), "ai": used_ai,
                    "mid": c.message.message_id}
    text, kb = _offtopic_view(uid)
    await c.message.edit_text(text, reply_markup=kb)


async def _offtopic_cb(c: CallbackQuery, uid: int, d: dict):
    act = c.data.split(":")[1]
    items = d["items"]
    if act == "ot":
        i = int(c.data.split(":")[2])
        if 0 <= i < len(items):
            items[i]["on"] = not items[i]["on"]
    elif act == "op":
        d["page"] = int(c.data.split(":")[2])
    elif act == "oa":
        on = not all(x["on"] for x in items)
        for x in items:
            x["on"] = on
    elif act == "od":
        sel = [x for x in items if x["on"]]
        if not sel:
            return await c.answer("Ничего не отмечено", show_alert=True)
        await c.answer()
        paid = sum(1 for x in sel if x["own"])
        text = (f"🗑 Удалить навсегда {len(sel)} ролик(ов) с канала «{html.escape(ytupload.CHANNELS['game']['name'])}»?\n"
                "Просмотры и комментарии пропадут, вернуть нельзя.\n"
                + "\n".join(f"• {html.escape(x['title'][:45])} — {html.escape(x['why'])}" for x in sel[:15])
                + (f"\n…и ещё {len(sel) - 15}" if len(sel) > 15 else "")
                + (f"\n⚠️ {paid} из них привязаны к кампании — за них перестанут платить." if paid else ""))
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Да, удалить навсегда", callback_data="campfix:oy"),
            InlineKeyboardButton(text="⬅️ Назад", callback_data="campfix:ob")]])
        return await c.message.edit_text(text, reply_markup=kb)
    elif act == "oy":
        sel = [x for x in items if x["on"]]
        CAMPFIX.pop(uid, None)
        await c.answer()
        msg = await c.message.edit_text(f"🗑 Открываю Studio, удаляю {len(sel)} ролик(ов)…")
        loop = asyncio.get_running_loop()
        prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
        res = await asyncio.to_thread(ytupload.delete_videos, [x["id"] for x in sel], "game", prog)
        title = {x["id"]: x["title"] for x in sel}
        text = f"🗑 Удалил с канала: {len(res['done'])} из {len(sel)}."
        if res["failed"]:
            text += "\n❌ Не вышло:\n" + "\n".join(f"• {html.escape(title.get(k, k)[:40])}: {html.escape(v)}"
                                                  for k, v in res["failed"].items())
        return await _safe_edit(msg, text[:4000])
    text, kb = _offtopic_view(uid)
    await c.answer()
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:   # ничего не изменилось
        pass


@router.callback_query(F.data.startswith("campfix:"))
async def campfix_cb(c: CallbackQuery):
    uid = c.from_user.id
    if c.data.startswith("campfix:c:"):
        cid = c.data.split(":", 2)[2]
        if not get_camps(uid).get(cid):
            return await c.answer("Кампания не найдена", show_alert=True)
        await c.answer()
        return await _campfix_check(c, uid, cid)
    if c.data == "campfix:auto":
        on = get_global().get("campfix_auto", "on") != "on"
        set_setting(uid, "campfix_auto", "on" if on else "off")
        await c.answer("Автоисправление включено: раз в сутки бот сам поправит теги в Shorts" if on
                       else "Автоисправление выключено", show_alert=True)
        kb = c.message.reply_markup
        if kb:
            for row in kb.inline_keyboard:
                for b in row:
                    if b.callback_data == "campfix:auto":
                        b.text = f"🤖 Чинить само раз в сутки: {'вкл' if on else 'выкл'}"
            try:
                await c.message.edit_reply_markup(reply_markup=kb)
            except TelegramBadRequest:
                pass
        return
    if c.data == "campfix:off":
        await c.answer()
        return await _offtopic_start(c, uid)
    d = CAMPFIX.get(uid)
    if not d or d.get("mid") != c.message.message_id:   # бот перезапускался или это старый список
        await c.answer()
        return await _safe_edit(c.message, "Этот список устарел — набери /campfix заново.")
    if d.get("mode") == "off" and c.data.split(":")[1] in ("ot", "op", "oa", "od", "oy", "ob"):
        return await _offtopic_cb(c, uid, d)
    if c.data == "campfix:l":
        await c.answer()
        return await _campfix_list(c, uid, d["cid"])
    if c.data in ("campfix:det", "campfix:rul") and d.get("scan"):
        await c.answer()
        txt = _campfix_details(d["scan"]) if c.data == "campfix:det" else \
            f"📜 <b>{html.escape(d['name'])}: условия</b>\n\n" + html.escape(_camp_rules_line(d["scan"]["camp"]))
        return await c.message.answer(txt, disable_web_page_preview=True)
    if c.data in ("campfix:fx", "campfix:fa"):
        CAMPFIX.pop(uid, None)
        await c.answer()
        return await _campfix_apply(c, uid, d, d.get("fix", []) + (d.get("old", []) if c.data == "campfix:fa" else []))
    if c.data.startswith("campfix:p:") and "items" in d:
        d["page"] = int(c.data.split(":")[2])
        text, kb = _campfix_view(uid)
        await c.answer()
        try:
            await c.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:   # нажали на номер страницы — ничего не изменилось
            pass
        return
    if c.data.startswith("campfix:t:") and "items" in d:
        i = int(c.data.split(":")[2])
        if not 0 <= i < len(d["items"]):
            return await c.answer()
        it = d["items"][i]
        it["on"] = not it["on"]
        twin = it["on"] and it["dup"] and any(x is not it and x["on"] and _tnorm(x["title"]) == _tnorm(it["title"])
                                              for x in d["items"])
        await c.answer("⚠️ Копия этого клипа уже отмечена — за дубль не заплатят" if twin else "",
                       show_alert=twin)
        text, kb = _campfix_view(uid)
        return await c.message.edit_text(text, reply_markup=kb)
    CAMPFIX.pop(uid, None)
    sel = [x for x in d.get("items", []) if x["on"]]
    await c.answer()
    if c.data.endswith("no") or not sel:
        return await c.message.edit_text("Закрыто." if c.data.endswith("no") else "Ничего не отмечено.")
    await _campfix_apply(c, uid, d, sel)


# ---------- 💵 заработок по кампаниям ----------
@router.message(Command("earnings"))
async def earnings_cmd(m: Message):
    await _earnings(m.chat.id, m.from_user.id, m.bot)


async def _earnings(chat: int, uid: int, bot: Bot):
    from . import earn
    msg = await bot.send_message(chat, "💵 Считаю: открываю каждый ролик кампаний на YouTube…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    text, total = await asyncio.to_thread(earn.report, get_camps(uid), prog)
    store.write_json(cfg.DATA_DIR / "earn_last.json", {"total": total, "ts": time.time()})   # для сводки и 💵 Деньги
    parts, cur = [], ""   # режем по строкам, а не посреди HTML-тега (иначе Telegram отклонит сообщение)
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 3900 and cur:
            parts.append(cur)
            cur = ""
        cur += ln + "\n"
    parts.append(cur or "—")
    await _safe_edit(msg, parts[0])
    for p in parts[1:]:
        await bot.send_message(chat, p, disable_web_page_preview=True)
    rows = [[InlineKeyboardButton(text=f"📄 Список для {c['name'][:30]}", callback_data=f"camp:rep:{cid}")]
            for cid, c in get_camps(uid).items()]
    await bot.send_message(chat, ("📄 — готовое сообщение менеджеру стримера: ссылки и просмотры.\n" if rows else "")
                           + "🧹 — найти и убрать копии одного клипа (бывают после сбоя загрузки).",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows + [[
                               InlineKeyboardButton(text="🧹 Дубли", callback_data="dup:scan")]]))


async def _review_list(chat: int, camps: dict, cid: str, bot: Bot):
    """📄 Ролики стримера на проверку: сообщение менеджеру (копируется нажатием) и отдельно сводка владельцу."""
    from . import earn
    camp = camps[cid]
    name = html.escape(camp["name"])
    msg = await bot.send_message(chat, f"📄 {name}: проверяю ролики на YouTube…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    try:
        r = await asyncio.to_thread(earn.review_list, camps, cid, prog)
    except Exception as e:
        log.exception("review list")
        return await _safe_edit(msg, f"📄 {name}: список не собрался — {html.escape(str(e)[:150])}")
    now = time.time()
    if r["items"]:
        await _safe_edit(msg, f"📄 <b>{name}</b>: роликов {len(r['items'])}. Нажми на текст ниже, он скопируется, "
                              f"и отправь {html.escape(camp.get('contact') or 'менеджеру')}.")
        cur = ""
        for ln in [*earn.review_text(camp, r["items"], now).split("\n"), None]:
            if cur and (ln is None or len(cur) + len(ln) > 3800):
                await bot.send_message(chat, f"<pre>{html.escape(cur.strip())}</pre>", disable_web_page_preview=True)
                cur = ""
            cur += (ln or "") + "\n"
    else:
        await _safe_edit(msg, f"📄 <b>{name}</b>: отправлять пока нечего.")
    note = earn.review_note(camp, r, now).strip()
    if note:
        await send_long(bot, chat, "👤 <b>Только для тебя</b>\n" + note)


async def send_long(bot: Bot, chat: int, text: str, first=None):
    """Длинный HTML-отчёт — несколькими сообщениями, режем по строкам (не посреди тега)."""
    parts, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > 3900 and cur:
            parts.append(cur)
            cur = ""
        cur += ln + "\n"
    parts.append(cur or "—")
    if first is not None:
        await _safe_edit(first, parts[0])
        parts = parts[1:]
    for p in parts:
        await bot.send_message(chat, p, disable_web_page_preview=True)


async def channel_audit(chat: int, uid: int, bot: Bot, limit: int | None):
    """🔎 Проверить канал: теги стримеров и надписи на видео у уже выложенных Shorts."""
    from . import qa
    msg = await bot.send_message(chat, "🔎 Проверяю канал: открываю ролики и читаю надписи на кадрах…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    st = get_settings(uid)
    own = pipeline.expected_label({"content": "mlbb", "mark": st.get("mark", ""), "mark_kino": st.get("mark_kino", "")})
    try:
        text = await asyncio.to_thread(qa.audit_channel, get_camps(uid), limit, prog, own)
    except Exception as e:
        text = f"🔎 Проверка не вышла: {html.escape(str(e)[:200])}"
    await send_long(bot, chat, text, msg)


async def shadow_check(chat: int, uid: int, bot: Bot, chan: str):
    """🕵️ Признаки теневого бана канала: просмотры, поиск, видимость без входа, отметки в Studio."""
    from . import shadow
    msg = await bot.send_message(chat, "🕵️ Проверяю канал на теневой бан — пара минут…")
    loop = asyncio.get_running_loop()
    prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    tags = " ".join(c.get("tags", "").split()[0] for c in get_camps(uid).values() if c.get("tags")) if chan == "game" else ""
    try:
        text = await asyncio.to_thread(shadow.check, chan, tags, prog)
    except Exception as e:
        text = f"🕵️ Проверка не вышла: {html.escape(str(e)[:200])}"
    await send_long(bot, chat, text, msg)


# ---------- 🧹 дубли на каналах ----------
DUPES: dict[int, dict] = {}   # uid → {"plan": {chan: [группы]}, "ts"}


def _dupes_text(plan: dict) -> tuple[str, int, int]:
    """Текст «оставлю / удалю» и сколько к удалению: без просмотров, с просмотрами."""
    from . import earn
    lines, zero, viewed = ["🧹 <b>Дубли на каналах</b>"], 0, 0
    shown: set[str] = set()   # удаляем только то, что владелец видел в списке
    for chan, groups in plan.items():
        if not groups:
            continue
        lines.append(f"\n{CHAN_ICON[chan].split()[0]} <b>{ytupload.CHANNELS[chan]['name']}</b>")
        for g in groups:
            k = g["keep"]
            vw = lambda x: "просмотры не узнал" if x["views"] is None else f"{earn._n(x['views'])} просм."
            lines.append(f"\n«{html.escape(g['title'][:60])}»\n✅ оставлю: <a href='https://youtube.com/shorts/{k['id']}'>"
                         f"{k['id']}</a> · {vw(k)}" + (" · теги кампании" if k["tagged"] else ""))
            for d in g["drop"]:
                lines.append(f"🗑 удалю: <a href='https://youtube.com/shorts/{d['id']}'>{d['id']}</a> · {vw(d)}"
                             + (" ⚠️ только отдельной кнопкой" if d["extra"] else ""))
                zero, viewed = zero + (not d["extra"]), viewed + bool(d["extra"])
                shown.add(d["id"])
    if not zero and not viewed:
        return "🧹 Дублей на каналах не нашёл (общие названия вроде «Момент со стрима» не считаю).", 0, 0, shown
    lines.append("\nОставляю копию с тегами кампании в названии, иначе — с бо́льшими просмотрами. "
                 "Перед удалением проверю, что оставляемая копия на месте. Удаление навсегда, вернуть нельзя.")
    out, vis = "", set()
    zero = viewed = 0
    for k, ln in enumerate(lines):   # режем по строкам: обрезка посреди <a href> ломает HTML для Telegram
        if len(out) + len(ln) > 3600:
            out += "\n…список длинный: удалю только показанное, остальное — следующим нажатием «🧹 Дубли»"
            break
        out += ("\n" if k else "") + ln
        m = re.search(r"🗑 удалю: <a href='https://youtube.com/shorts/([\w-]+)'", ln)
        if m:
            vis.add(m.group(1))
            if "отдельной кнопкой" in ln:
                viewed += 1
            else:
                zero += 1
    return out, zero, viewed, vis


def _dupes_kb(zero: int, viewed: int) -> InlineKeyboardMarkup:
    rows = []
    if zero:
        rows.append([InlineKeyboardButton(text=f"✅ Подтвердить: удалить {zero} без просмотров",
                                          callback_data="dup:go0")])
    if viewed:
        rows.append([InlineKeyboardButton(text=f"⚠️ Удалить ещё {viewed} с просмотрами (или неизвестными)…",
                                          callback_data="dup:ask")])
    rows.append([InlineKeyboardButton(text="Закрыть", callback_data="dup:no")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _dupes_show(msg, uid: int):
    text, zero, viewed, DUPES[uid]["shown"] = _dupes_text(DUPES[uid]["plan"])
    try:
        await msg.edit_text(text, reply_markup=_dupes_kb(zero, viewed) if zero or viewed else None,
                            disable_web_page_preview=True)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("dup:"))
async def on_dupes(c: CallbackQuery):
    from . import earn
    uid, act = c.from_user.id, c.data.split(":", 1)[1]
    if act == "scan" and (DUPES.get(uid) or {}).get("busy"):
        return await c.answer("Сейчас удаляю дубли — дождись отчёта")
    if act == "scan":
        await c.answer()
        msg = await c.message.answer("🧹 Смотрю Shorts обоих каналов…")
        tags = [t for camp in get_camps(uid).values() for t in (camp.get("tags") or "").split()]
        plan = {}
        loop = asyncio.get_running_loop()
        prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
        for chan in ytupload.CHANNELS:
            try:
                plan[chan] = await asyncio.to_thread(earn.find_dupes, chan, tags, prog)
            except Exception as e:
                return await _safe_edit(msg, f"🧹 Не открылся список Shorts канала "
                                             f"«{ytupload.CHANNELS[chan]['name']}»: {html.escape(str(e)[:150])}")
        DUPES[uid] = {"plan": plan, "ts": time.time()}
        return await _dupes_show(msg, uid)
    d = DUPES.get(uid)
    if d and d.get("busy"):
        return await c.answer("Уже удаляю — дождись отчёта")
    if act == "no" or not d or time.time() - d["ts"] > 3600:
        DUPES.pop(uid, None)
        await c.answer("Закрыто" if act == "no" else "Список устарел — нажми «🧹 Дубли» ещё раз", show_alert=act != "no")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return
    if act == "ask":
        n = sum(1 for gs in d["plan"].values() for g in gs for x in g["drop"] if x["extra"])
        await c.answer()
        return await c.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🗑 Да, удалить {n} с просмотрами навсегда", callback_data="dup:goall")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="dup:back")]]))
    if act == "back":
        await c.answer()
        return await _dupes_show(c.message, uid)
    if act not in ("go0", "goall"):
        return await c.answer()
    extra = act == "goall"   # go0 — только 0 просмотров; goall — отдельно подтверждённые (с просмотрами/неизвестно)
    d["busy"] = True   # до первого await: второе нажатие не запустит второй проход
    try:
        await c.answer("Удаляю…")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        status = await c.message.answer("🗑 Проверяю оставляемые копии и открываю Studio…")
        loop = asyncio.get_running_loop()
        prog = lambda t: asyncio.run_coroutine_threadsafe(_safe_edit(status, t), loop)
        done, failed = [], {}
        for chan, groups in d["plan"].items():
            ids = []
            for g in groups:
                todo = [x["id"] for x in g["drop"] if x["extra"] == extra and x["id"] in d.get("shown", ())]
                if not todo:
                    continue
                if not extra:   # за время показа «нулевой» дубль мог набрать просмотры — перепроверяем
                    fresh = []
                    for v in todo:
                        try:
                            raw = (await asyncio.to_thread(earn._info, v)).get("views_raw")
                        except Exception as e:
                            raw, why = None, str(e)[:60]
                        else:
                            why = f"теперь {raw} просм." if raw else "просмотры не узнал"
                        if raw == 0:
                            fresh.append(v)
                        else:
                            failed[v] = f"не удаляю обычной кнопкой: {why} — нажми «🧹 Дубли» заново"
                    todo = fresh
                    if not todo:
                        continue
                try:   # оставляемая копия ещё на канале? Иначе удалили бы клип целиком
                    await asyncio.to_thread(earn._info, g["keep"]["id"])
                except Exception as e:
                    for v in todo:
                        failed[v] = f"не удаляю: оставляемая копия {g['keep']['id']} не открылась ({str(e)[:60]})"
                    continue
                ids += todo
            if not ids:
                continue
            res = await asyncio.to_thread(ytupload.delete_videos, ids, chan, prog, "дубль (🧹)")
            done += res["done"]
            failed.update(res["failed"])
            for g in groups:   # удалённое — из списка, чтобы вторая кнопка не трогала его снова
                g["drop"] = [x for x in g["drop"] if x["id"] not in res["done"]]
            d["plan"][chan] = [g for g in groups if g["drop"]]
        text = f"🗑 Удалил дублей: {len(done)}."
        if failed:
            text += "\n❌ Не удалил:\n" + "\n".join(f"• {k}: {html.escape(v)}" for k, v in failed.items())
        await c.message.answer(text[:4000])   # новым сообщением: запоздавший прогресс его не затрёт
    finally:
        d["busy"] = False
    await _dupes_show(c.message, uid)


async def views_snapshots():
    """Раз в сутки — замер просмотров роликов кампаний: после 14 дней платят по просмотрам на 14-й день."""
    from . import earn
    while True:
        await daily("views", 600)
        try:
            owner = next(iter(cfg.ALLOWED_USERS), 0) or get_global().get("auto_chat", 0)
            if owner:
                n = await asyncio.to_thread(earn.snapshot, camps_all(owner))
                log.info("просмотры кампаний: замеров %d", n)
        except Exception:
            log.exception("views snapshot")


async def campfix_auto(bot: Bot):
    """Раз в сутки (не раньше чем через 15 минут после запуска): по каждой кампании найти ролики стримера
    и сам исправить в Studio всё, что правится названием и описанием (теги, ник, строка, чужие теги).
    Владельцу — короткий отчёт. Выключить: /campfix → «🤖 Автоисправление»."""
    while True:
        await daily("campfix", 900)
        try:
            owner = next(iter(cfg.ALLOWED_USERS), 0)
            if owner and get_global().get("campfix_auto", "on") == "on":
                out = []
                shot = None
                for uid, cid, camp in camps_by_user(owner):   # кампании всех, кто нарезает, не только владельца
                    if not (camp.get("tags") or "").strip():
                        continue
                    r = await _campfix_scan(uid, cid)
                    sel = r["fix"] + r["old"]
                    if not sel:
                        continue
                    res = await asyncio.to_thread(ytupload.set_campaign_tags, [x["id"] for x in sel], r["tags"],
                                                  r["others"], "game", None, r["fix_nick"], r["line"])
                    _campfix_write(cid, sel, res)
                    line = f"• {html.escape(camp['name'])}: исправил {len(res['done'])} из {len(sel)}"
                    if res.get("missing"):
                        line += f", {len(res['missing'])} нет на канале (удалены) — больше не трогаю"
                    if res["failed"]:
                        line += f", не вышло {len(res['failed'])} ({html.escape(next(iter(res['failed'].values()))[:80])})"
                    out.append(line)
                    if res.get("shot") and res["failed"] and not shot:
                        shot = (res["shot"], camp["name"])
                    log.info("campfix auto %s: %s", cid, res)
                if out:
                    await bot.send_message(owner, "🏷 Автоисправление тегов в вышедших Shorts:\n" + "\n".join(out)
                                           + "\nПодробности по каждому ролику — /campfix.")
                if shot:
                    try:
                        await bot.send_photo(owner, FSInputFile(shot[0]),
                                             caption=f"Так выглядела Studio, когда не вышло ({shot[1][:40]})")
                    except Exception:
                        log.exception("campfix auto: скрин")
        except Exception:
            log.exception("campfix auto")


# ---------- 🧪 самопроверка ----------
SELFTEST_STAMP = cfg.DATA_DIR / "selftest.txt"


def _code_stamp() -> str:
    """Версия кода = время последнего изменения файлов бота (меняется после /update)."""
    return str(int(max(f.stat().st_mtime for f in Path(__file__).parent.glob("*.py"))))


async def run_selftest(bot: Bot, chat: int, uid: int, auto: bool = False):
    from . import selftest
    if STATE.get("busy") or not queue.empty():
        if auto:
            return   # бот занят нарезкой — проверим при следующем запуске
        return await bot.send_message(chat, "🧪 Бот сейчас режет видео — самопроверку запущу, когда освободится. "
                                            "Или дождись конца и повтори /selftest.")
    SELFTEST["on"] = True   # сразу, до первого await: иначе видео из очереди начнёт резаться параллельно
    STATE.update(busy=True, stage_t=time.time())
    try:
        status = await bot.send_message(chat, "🧪 Самопроверка" + (" после обновления" if auto else "") +
                                        ": прогоняю монтаж на тестовом видео, ~3–6 минут…",
                                        disable_notification=auto)
    except Exception:
        SELFTEST["on"] = False
        STATE["busy"] = STATE.get("job") is not None
        raise
    loop = asyncio.get_running_loop()
    last = {"t": 0.0}

    def progress(m):
        STATE["stage_t"] = time.time()   # иначе сторож (heartbeat) примет самопроверку за зависшую задачу
        if time.time() - last["t"] > 4:
            last["t"] = time.time()
            asyncio.run_coroutine_threadsafe(_safe_edit(status, m), loop)

    try:
        steps, files, d = await asyncio.to_thread(selftest.run, get_settings(uid), progress)
    finally:
        SELFTEST["on"] = False
        STATE["busy"] = STATE.get("job") is not None   # нарезку, которая ждёт или идёт, не «освобождаем»
    if auto and steps and all(ok for _, ok, _ in steps):
        # после обновления и всё в порядке — одна тихая строка, без отчёта, тестового клипа и обложки
        shutil.rmtree(d, ignore_errors=True)
        SELFTEST_STAMP.write_text(_code_stamp())
        return await _safe_edit(status, f"🧪 После обновления всё работает ({len(steps)}/{len(steps)}). "
                                        "Полный отчёт с тестовым клипом — /selftest")
    text = selftest.report([(n, ok, html.escape(det)) for n, ok, det in steps])
    await bot.send_message(chat, text)
    for f in files:   # отправка — тоже проверка: так ловится «Telegram не принял обложку»
        try:
            if f.suffix == ".jpg":
                await bot.send_photo(chat, FSInputFile(f), caption="🧪 тестовая обложка")
            else:
                await bot.send_video(chat, FSInputFile(f), caption="🧪 тестовый клип", request_timeout=300)
        except Exception as e:
            await bot.send_message(chat, f"❌ Telegram не принял {f.name}: {html.escape(str(e)[:150])}")
    shutil.rmtree(d, ignore_errors=True)
    SELFTEST_STAMP.write_text(_code_stamp())


LIVETEST = {"on": False}


@router.message(Command("livetest"))
async def livetest_cmd(m: Message, bot: Bot):
    await livetest_start(m, m.from_user.id, bot)


async def livetest_start(m: Message, uid: int, bot: Bot):
    if is_guest(uid):
        return await m.answer("Эта проверка — только для владельца каналов.")
    if LIVETEST["on"]:
        return await m.answer("🧪 Живая проверка уже идёт — дождись отчёта.")
    st = get_settings(uid)
    tags = st.get("camp_tags") or next((c.get("tags") for c in get_camps(uid).values() if c.get("tags")), "")
    LIVETEST["on"] = True   # сразу: два быстрых /livetest не запустят два прогона
    asyncio.create_task(_livetest(bot, m.chat.id, tags))


async def _livetest_send(bot: Bot, chat: int, steps, shots, d):
    from . import livetest
    try:
        await bot.send_message(chat, livetest.report(steps), disable_web_page_preview=True)
        for f in shots:
            try:
                await bot.send_photo(chat, FSInputFile(f), caption=f"📸 {f.name}")
            except Exception as e:
                log.warning("livetest: снимок %s не ушёл: %s", f.name, e)
    finally:
        shutil.rmtree(d, ignore_errors=True)   # ролик, обложка, снимки — на ПК ничего не остаётся


def _progress_to(msg, loop):
    last = {"t": 0.0}

    def progress(t):
        if time.time() - last["t"] > 3:
            last["t"] = time.time()
            asyncio.run_coroutine_threadsafe(_safe_edit(msg, t), loop)
    return progress


async def _livetest(bot: Bot, chat: int, tags: str):
    from . import livetest
    try:
        if not ytupload.available():
            return await bot.send_message(chat, "❌ На этом ПК нет Playwright — публикация недоступна, проверять нечего.")
        status = await bot.send_message(chat, "🧪 Живая проверка: тестовый ролик → FRAGMENT «по ссылке» → проверка "
                                              "→ удаление. 3–6 минут. В журнал публикаций и /earnings он не попадёт.")
        steps, shots, d = await asyncio.to_thread(livetest.run, tags, _progress_to(status, asyncio.get_running_loop()))
        await _livetest_send(bot, chat, steps, shots, d)
    except Exception as e:
        log.exception("livetest")
        await bot.send_message(chat, f"❌ Живая проверка упала: {html.escape(str(e)[:300])}")
    finally:
        LIVETEST["on"] = False
    keys = [k for k in (get_global().get("platforms") or []) if k in ("ig", "tt") and ui.allowed(k, "game")]
    if keys:
        names = ", ".join({"ig": "Instagram", "tt": "TikTok"}[k] for k in keys)
        await bot.send_message(
            chat, f"Включены {names}. Проверить загрузку и туда? Пост «Тест бота» выйдет по-настоящему, "
                  "а удалить его бот не умеет — удалишь в приложении сам.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=f"▶️ Проверить {names}", callback_data="livetest:social"),
                InlineKeyboardButton(text="Не надо", callback_data="livetest:no")]]))


@router.callback_query(F.data.startswith("livetest:"))
async def on_livetest(c: CallbackQuery, bot: Bot):
    from . import livetest
    start = not (c.data.endswith("no") or is_guest(c.from_user.id) or LIVETEST["on"])
    if start:
        LIVETEST["on"] = True   # до первого await: двойное нажатие не запустит второй прогон
    await c.answer("" if start or c.data.endswith("no") else "Живая проверка уже идёт")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    if not start:
        return
    keys = [k for k in (get_global().get("platforms") or []) if k in ("ig", "tt") and ui.allowed(k, "game")]
    if not keys:   # кнопка из старого сообщения: для игр остался только Instagram
        LIVETEST["on"] = False
        await c.message.answer(ui.NO_GAME_IG + ".")
        return
    try:
        status = await c.message.answer("🧪 Загружаю тест в соцсети…")
        steps, shots, d = await asyncio.to_thread(livetest.run_social, keys,
                                                  _progress_to(status, asyncio.get_running_loop()))
        await _livetest_send(bot, c.message.chat.id, steps, shots, d)
    except Exception as e:
        log.exception("livetest social")
        await c.message.answer(f"❌ Проверка соцсетей упала: {html.escape(str(e)[:300])}")
    finally:
        LIVETEST["on"] = False


async def _safe_edit(msg, text):
    try:
        await msg.edit_text(text)
    except Exception:
        pass


@router.message(Command("selftest"))
async def selftest_cmd(m: Message, bot: Bot):
    asyncio.create_task(run_selftest(bot, m.chat.id, m.from_user.id))


def _migrate_censor():
    """Один раз: запикивание мата — для игр и стримов (фильмы без него), как решил владелец. Старые «выкл»
    и «вкл» переводим; дальше выбор в ⚙️ «Оформление» не трогаем."""
    data = load_all()
    if data.get("_migrations", {}).get("censor_games_v1"):   # не в _global: тот подмешивается в настройки
        return
    for k, v in data.items():   # старое «вкл» включало писк и в фильмах — владелец решил: только игры
        if k.lstrip("-").isdigit() and isinstance(v, dict) and v.get("censor", "off") in ("off", "on"):
            v["censor"] = "games"
    data.setdefault("_migrations", {})["censor_games_v1"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_movie_music():
    """Один раз: фоновая музыка под сценой фильма выключена у всех (владелец: с ней падают просмотры).
    Музыка остаётся только в эдите в конце ролика. Включить обратно можно в настройках."""
    data = load_all()
    if data.get("_migrations", {}).get("movie_music_off_v1"):
        return
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict):
            v["movie_music"] = "off"
    data.setdefault("_migrations", {})["movie_music_off_v1"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_movie_music_on():
    """Один раз (после movie_music_off_v1): тихий бит под сценой фильма снова включён у всех —
    новое решение владельца, как у референс-канала MoviqHub (OpenSpec edit-quality). Выключить можно в настройках."""
    data = load_all()
    if data.get("_migrations", {}).get("movie_music_on_v2"):
        return
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict):
            v["movie_music"] = "on"
    data.setdefault("_migrations", {})["movie_music_on_v2"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_movie_music_off():
    """Один раз (после movie_music_on_v2): бот не подкладывает музыку под сцену фильма — новое решение владельца."""
    data = load_all()
    if data.get("_migrations", {}).get("movie_music_off_v3"):
        return
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict):
            v["movie_music"] = "off"
    data.setdefault("_migrations", {})["movie_music_off_v3"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_kino_outro():
    """Один раз: эдит ставился всегда — теперь только после сильного момента. Выключенный остаётся выключенным."""
    data = load_all()
    if data.get("_migrations", {}).get("kino_outro_auto"):
        return
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict) and v.get("kino_outro") == "on":
            v["kino_outro"] = "auto"
    data.setdefault("_migrations", {})["kino_outro_auto"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_game_subs():
    """Один раз: субтитры — фразами на языке речи (образец владельца). Дальше выбор в настройках не трогаем."""
    data = load_all()
    if data.get("_migrations", {}).get("game_subs_v1"):
        return
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict):
            if v.get("content") == "movie" or is_guest(int(k)):   # фильмы и выбор гостей не трогаем
                continue
            if v.get("sub_words") == "1":
                v["sub_words"] = "auto"
            if v.get("subs") not in (None, "none"):
                v["subs"] = "orig"
    data.setdefault("_migrations", {})["game_subs_v1"] = True
    store.write_json(SETTINGS_FILE, data)


def _migrate_tg_nick():
    """Клипы, подготовленные с опечаткой в контакте, ещё не вышли — исправляем описание до выкладки."""
    for f in OUTBOX.glob("*.json"):
        meta = store.read_json(f, None)
        if isinstance(meta, dict) and "@qwertyu_zxc" in (meta.get("desc") or ""):
            meta["desc"] = meta["desc"].replace("@qwertyu_zxc", cfg.TG_NICK)
            store.write_json(f, meta, ensure_ascii=False)


KINO_PREFIX = re.compile(r"^\s*(kino|кино)\b[\s:—-]*", re.I)


def streamer_of(text: str, uid: int) -> str:
    """Ник совпадает со стримером из кампаний? → имя стримера. Свой ник не должен быть ником стримера:
    иначе он ставится на любой нераспознанный стрим, в том числе чужого стримера."""
    n = re.sub(r"[\W_]+", "", (text or "").lower().replace("twitch", ""))
    if len(n) < 3:
        return ""
    for c in get_camps(uid).values():
        cn = pipeline._camp_nick(c)
        cn = re.sub(r"[\W_]+", "", cn.replace("twitch", ""))
        if cn and (cn in n or n in cn):
            return c.get("name") or cn
    return ""


def _migrate_streamer_mark():
    """Свой ник = ник стримера (так было: «Smetanduck») — убираем: на видео без стримера будет название канала."""
    data, changed = load_all(), False
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict) and v.get("mark") and streamer_of(v["mark"], int(k)):
            log.info("ник для игр «%s» — это стример из кампаний, убираю", v["mark"])
            v["mark"] = ""
            changed = True
    if changed:
        store.write_json(SETTINGS_FILE, data)


def split_mark(text: str) -> tuple[str, str]:
    """«kino @канал» / «кино канал» — знак кино-канала, иначе — ник для игр. → (ключ настройки, значение)."""
    t = (text or "").strip()
    if KINO_PREFIX.match(t):
        return "mark_kino", KINO_PREFIX.sub("", t)[:30]
    return "mark", t[:30]


def _migrate_kino_mark():
    """Ник для игр, введённый как «kino ChronogateTV», — это знак кино-канала: на стримах он стоял на
    плашке под веб-камерой. Переносим в знак кино (если там пусто), из игр убираем."""
    data, changed = load_all(), False
    for k, v in data.items():
        if k.lstrip("-").isdigit() and isinstance(v, dict) and KINO_PREFIX.match(v.get("mark") or ""):
            key, val = split_mark(v["mark"])
            if not v.get("mark_kino"):
                v["mark_kino"] = val
            v["mark"] = ""
            changed = True
    if changed:
        store.write_json(SETTINGS_FILE, data)


def _migrate_camps():
    """Кампании, добавленные старой версией: дописать условия (Oneshot — из объявления, без ИИ)."""
    data = load_all()
    for key in [k for k in data if k.startswith("camps:")]:
        uid = key.split(":", 1)[1]
        camps, changed = data[key], False
        for cid, c in camps.items():
            if cid == "oneshot" and not c.get("req"):
                c.update(raw=ONESHOT["raw"], req=ONESHOT["req"])
                changed = True
        if changed:
            save_camps(uid, camps)
            cur = get_settings(int(uid)) if uid.isdigit() else {}
            if cur.get("camp_id") in camps:
                set_setting(int(uid), "camp_req", camps[cur["camp_id"]].get("req") or {})


async def auto_selftest(bot: Bot):
    """После обновления кода — сама прогоняет проверку и присылает отчёт."""
    try:
        if SELFTEST_STAMP.exists() and SELFTEST_STAMP.read_text().strip() == _code_stamp():
            return
    except OSError:
        pass
    await asyncio.sleep(60)   # дать подняться очереди после перезапуска
    chat = get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    if not chat:
        return
    for _ in range(72):   # бот режет видео — ждём, пока освободится (до 6 часов), а не пропускаем проверку
        if not STATE.get("busy") and queue.empty() and not LIVE:
            return await run_selftest(bot, chat, chat, auto=True)
        await asyncio.sleep(300)

# ---------- Живой режим ----------

LIVE: dict[str, live.LiveSession] = {}
LIVE_HELP = (
    "🔴 <b>Живой режим</b> — режу эфир Twitch или YouTube, пока он идёт.\n"
    "Бот пишет стрим кусками и читает чат. Когда чат пишет заметно активнее, чем обычно "
    "на этом стриме, бот берёт момент с запасом 20 с до всплеска и монтирует шортс по /settings.\n\n"
    "<code>/live канал</code> — Twitch (можно и ссылкой twitch.tv/…)\n"
    "<code>/live youtube.com/@ник</code> или <code>/live yt ник</code> — YouTube: бот сам найдёт текущий эфир\n"
    "<code>/live ссылка на эфир</code> — конкретный эфир YouTube (watch?v=…, /live/…, youtu.be/…)\n"
    "Можно включить до старта стрима — бот дождётся.\n"
    "Twitch: если эфир уже идёт, бот разберёт его и с самого начала — по записи и сохранённому чату.\n"
    "<code>/live</code> — что сейчас происходит\n"
    "<code>/live stop</code> — остановить всё · <code>/live stop канал</code> — один эфир")


@router.message(Command("live"))
async def live_cmd(m: Message, bot: Bot):
    parts = (m.text or "").split(maxsplit=1)
    words = parts[1].split() if len(parts) > 1 else []
    if not words:
        await m.answer("\n\n".join(s.status() for s in LIVE.values()) if LIVE else LIVE_HELP)
        return
    if words[0].lower() in ("stop", "стоп", "off"):
        rest = " ".join(words[1:])
        if rest:
            p = live.parse_source(rest)
            names = [p["key"]] if p else [rest.lower().lstrip("@")]
        else:
            names = list(LIVE)
        stopped = [stop_live(n) for n in names]
        stopped = [x for x in stopped if x]
        await m.answer("⏹ Остановил: " + "; ".join(stopped) if stopped else "Живой режим и так выключен.")
        await mark_dropped(bot)
        return
    src = live.parse_source(" ".join(words))
    if not src:
        await m.answer("Не понял, что смотреть. Примеры:\n<code>/live oneshotmlbb</code> — Twitch\n"
                       "<code>/live https://youtube.com/@ник</code> или <code>/live yt ник</code> — YouTube")
        return
    await start_live(m, bot, src)


def fire(coro, loop):
    """Запустить корутину из потока и записать ошибку в лог, если она упадёт (а не потерять молча)."""
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    fut.add_done_callback(lambda f: f.exception() and log.error("фоновая отправка не удалась: %s", f.exception()))
    return fut


DROPPED: list[tuple[int, int]] = []   # сообщения «Монтирую…» у выкинутых из очереди клипов


async def mark_dropped(bot: Bot):
    while DROPPED:
        chat, mid = DROPPED.pop()
        try:
            await bot.edit_message_text("⏹ Отменено.", chat_id=chat, message_id=mid)
        except Exception:
            pass


def stop_live(key: str, keep: bool = False) -> str:
    """Останавливает эфир полностью: запись, разбор начала, его клипы в очереди и текущий монтаж.
    keep — перед перезапуском: только запись, готовые куски остаются в очереди."""
    s = LIVE.pop(key, None)
    if not s:
        return ""
    s.stop()
    if keep:
        return s.label
    kept, dropped = [], 0
    while not queue.empty():
        j = queue.get_nowait()
        queue.task_done()
        if j.get("live_key") == key:
            dropped += 1
            shutil.rmtree(j.get("workdir", ""), ignore_errors=True)
            DROPPED.append((j["chat_id"], j["status_id"]))
        else:
            kept.append(j)
    for j in kept:
        queue.put_nowait(j)
    jobs_sync()
    job = STATE.get("job")
    cut = bool(job and job.get("live_key") == key)
    if cut:
        STATE["cancel"] = True
    extra = [f"клипов: {s.clips}"]
    if dropped:
        extra.append(f"убрал из очереди: {dropped}")
    if cut:
        extra.append("текущий монтаж прерван")
    return f"{s.label} ({', '.join(extra)})"


async def start_live(m: Message, bot: Bot, src: dict):
    key, label = src["key"], src["label"]
    if key in LIVE:
        await m.answer(LIVE[key].status())
        return
    if LIVE and cfg.LIVE_CHANNELS <= 1:
        # новый стример — значит, старый больше не нужен: переключаемся, а не копим очередь
        old = "; ".join(x for x in (stop_live(k) for k in list(LIVE)) if x)
        await m.answer(f"🔁 Переключаюсь. Остановил: {old}")
        await mark_dropped(bot)
    if not shutil.which("streamlink"):
        await m.answer("⚠️ На сервере нет streamlink. Установи: <code>pip install streamlink</code>")
        return
    if len(LIVE) >= cfg.LIVE_CHANNELS:
        await m.answer(f"Уже слежу за: {', '.join(s.label for s in LIVE.values())}. "
                       "Сначала останови один: /live stop канал")
        return
    loop = asyncio.get_running_loop()
    uid, chat = m.from_user.id, m.chat.id

    def on_clip(path, info):  # вызывается из потока живого режима
        fire(_live_clip(bot, uid, chat, s, path, info), loop)

    def on_event(text):
        fire(bot.send_message(chat, text), loop)

    s = live.LiveSession(src, cfg.DATA_DIR / "live", on_clip, on_event, busy=queue.qsize)
    s.start()
    LIVE[key] = s
    where = src["url"].replace("https://", "").replace("www.", "")
    await m.answer(f"👀 Слежу за <b>{html.escape(label)}</b> ({html.escape(where)}).\n\n"
                   "<b>Как режу:</b> пишу эфир кусками и читаю чат. Первые 3 минуты запоминаю, сколько "
                   "обычно пишут в чат. Когда чат резко оживает — значит, на стриме что-то случилось: "
                   "беру этот момент (20 с до всплеска + несколько секунд после), делаю вертикальное "
                   "видео с субтитрами и присылаю сюда. Тихий стрим = мало клипов, это нормально.\n"
                   + ("Если эфир Twitch уже идёт — параллельно разберу его с самого начала по записи и чату.\n"
                      if src["platform"] == "twitch" and cfg.LIVE_BACKFILL else "") +
                   "\nНиже — табло: оно само обновляется и показывает, что бот делает прямо сейчас.")
    dash = await bot.send_message(chat, dash_text(s), reply_markup=dash_kb(key))
    try:
        await bot.pin_chat_message(chat, dash.message_id, disable_notification=True)
    except Exception:
        pass
    asyncio.create_task(_live_dash(bot, chat, s, dash.message_id))


def dash_kb(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"dash:{key}"),
        InlineKeyboardButton(text="⏹ Остановить", callback_data=f"livestop:{key}")]])


def work_line() -> str:
    job, waiting = STATE.get("job"), queue.qsize()
    if STATE["busy"] and job:
        what = f"клип из эфира {job.get('channel', '')}" if job.get("type") == "live" else "видео"
        stage = re.sub(r"<[^>]+>", "", STATE.get("stage") or "начинаю…")
        line = f"🎬 Монтирую {what}: {stage}"
    else:
        line = "🎬 Монтаж: свободен — жду момент из эфира"
    return line + (f"\n📥 В очереди на монтаж: {waiting}" if waiting else "")


def dash_text(s) -> str:
    now = time.strftime("%H:%M:%S", time.gmtime(time.time() + cfg.TZ_OFFSET * 3600))
    return (f"📡 <b>Табло живого режима</b> (обновляется само)\n\n{s.status()}\n\n{work_line()}"
            f"\n\n<i>обновлено {now}</i>")


async def _live_dash(bot: Bot, chat: int, s, mid: int):
    last = ""
    while LIVE.get(s.key) is s:
        text = dash_text(s)
        if text != last:
            try:
                await bot.edit_message_text(text, chat_id=chat, message_id=mid, reply_markup=dash_kb(s.key))
                last = text
            except TelegramBadRequest as e:
                if "not found" in str(e).lower():
                    break
            except Exception:
                log.exception("dash")
        await asyncio.sleep(cfg.LIVE_DASH_EVERY)
    try:
        await bot.edit_message_text(f"⏹ <b>{html.escape(s.label)}</b>: живой режим остановлен. "
                                    f"Клипов: {s.clips}.", chat_id=chat, message_id=mid)
        await bot.unpin_chat_message(chat, message_id=mid)
    except Exception:
        pass


@router.callback_query(F.data.startswith("dash:"))
async def on_dash(c: CallbackQuery):
    s = LIVE.get(c.data.split(":", 1)[1])
    if not s:
        return await c.answer("Живой режим уже остановлен")
    try:
        await c.message.edit_text(dash_text(s), reply_markup=dash_kb(s.key))
    except TelegramBadRequest:
        pass
    await c.answer("Обновлено")


@router.callback_query(F.data.startswith("livestop:"))
async def on_livestop(c: CallbackQuery):
    res = stop_live(c.data.split(":", 1)[1])
    if res:
        await c.message.answer("⏹ Остановил: " + res)
        await mark_dropped(c.bot)
    await c.answer("Остановил" if res else "Уже остановлен")


async def _live_clip(bot: Bot, uid: int, chat: int, sess, path: Path, info: dict):
    if LIVE.get(sess.key) is not sess:   # эфир уже остановили — клип не нужен
        Path(path).unlink(missing_ok=True)
        return
    ch = sess.label
    workdir = cfg.DATA_DIR / "jobs" / uuid.uuid4().hex[:10]
    workdir.mkdir(parents=True, exist_ok=True)
    src = workdir / "source.mp4"
    shutil.move(str(path), src)
    if info.get("at") is not None:   # момент из уже прошедшей части эфира
        head = f"⏪ <b>{html.escape(ch)}</b>: момент на {fmt_hms(info['at'])} эфира"
    else:
        head = f"🔴 <b>{html.escape(ch)}</b>: всплеск в чате"
    mood = chatmood.describe(info.get("mood"))
    status = await bot.send_message(chat, f"{head} — {info['users']} чел. за 10 с "
                                          f"(обычно ~{info['norm']:.0f})."
                                          + (f"\n{html.escape(mood)}" if mood else "") + "\nМонтирую клип…",
                                  disable_notification=True)
    await queue.put({"type": "live", "src": src, "workdir": workdir, "chat_id": chat, "uid": uid,
                     "status_id": status.message_id, "channel": ch, "live_key": sess.key,
                     "mood": info.get("mood"), "span": info.get("span")})
    jobs_sync()


# ---------- Ночной режим: несколько стримеров по очереди ----------

NIGHT: dict = {"run": None}
NIGHT_STATE = cfg.DATA_DIR / "night_run.json"   # незаконченный разбор: после перезапуска продолжаем с того же момента
NIGHT_HELP = (
    "🌙 <b>Ночной режим</b> — несколько стримеров Twitch по очереди.\n"
    "Бот берёт запись последнего (или идущего) эфира каждого стримера, находит по чату самые яркие "
    "моменты и монтирует их. Пока клипы одного стримера не готовы — к следующему не переходит. "
    "Стримеры могут быть уже офлайн: записи хранятся на Twitch.\n\n"
    "<code>/night buster shadowkekw evelone2004</code> — по 10 клипов с каждого\n"
    "<code>/night 15 buster shadowkekw</code> — по 15 клипов\n"
    "<code>/night</code> — что сейчас происходит · <code>/night stop</code> — остановить")


def night_forget():
    """Разбор закончен или отменён. Не удаляем файл, а пишем пустой: вместо удалённого store поднял бы запасную копию."""
    try:
        if NIGHT_STATE.exists():
            store.write_json(NIGHT_STATE, {})
    except OSError as e:
        log.warning("night_run.json: %s", e)


def stop_night() -> str:
    run = NIGHT["run"]
    if not run or not run.is_alive():
        return ""
    run.stop()
    night_forget()
    kept, dropped = [], 0
    while not queue.empty():
        j = queue.get_nowait()
        queue.task_done()
        if j.get("live_key") == "night":
            dropped += 1
            shutil.rmtree(j.get("workdir", ""), ignore_errors=True)
            DROPPED.append((j["chat_id"], j["status_id"]))
        else:
            kept.append(j)
    for j in kept:
        queue.put_nowait(j)
    jobs_sync()
    job = STATE.get("job")
    if job and job.get("live_key") == "night":
        STATE["cancel"] = True
    return f"ночной разбор (клипов: {run.clips}" + (f", убрал из очереди: {dropped}" if dropped else "") + ")"


@router.message(Command("night"))
async def night_cmd(m: Message, bot: Bot):
    words = (m.text or "").split()[1:]
    run = NIGHT["run"]
    if not words:
        return await m.answer(run.status() if run and run.is_alive() else NIGHT_HELP)
    if words[0].lower() in ("stop", "стоп", "off"):
        res = stop_night()
        await m.answer("⏹ Остановил " + res if res else "Ночной режим и так выключен.")
        return await mark_dropped(bot)
    if run and run.is_alive():
        return await m.answer("Ночной разбор уже идёт:\n\n" + run.status() + "\n\nОстановить: /night stop")
    per, logins, bad = cfg.NIGHT_CLIPS, [], []
    for w in words:
        if w.isdigit():
            per = max(1, min(50, int(w)))
            continue
        src = live.parse_source(w.strip(","))
        if src and src["platform"] == "twitch":
            if src["key"] not in logins:
                logins.append(src["key"])
        else:
            bad.append(w)
    if bad:
        await m.answer("Пропускаю (ночной режим — только Twitch): " + html.escape(", ".join(bad)))
    if not logins:
        return await m.answer(NIGHT_HELP)
    await start_night(bot, m.chat.id, m.from_user.id, logins, per)


async def start_night(bot: Bot, chat: int, uid: int, logins: list[str], per: int, why: str = "",
                      vods: dict | None = None, taken: dict | None = None, paused: bool = False, tries: int = 0):
    """Разбор записей последних эфиров (стрим уже закончился) — по очереди, по per клипов на стримера.
    False — разбор уже идёт (проверка и запуск без await между ними: два разбора сразу не стартуют)."""
    run = NIGHT["run"]
    if run and run.is_alive():
        return False
    loop = asyncio.get_running_loop()

    def on_clip(path, info, login):   # ждём, пока клип встанет в очередь, — иначе папку уберут раньше переноса
        try:
            fire(_night_clip(bot, uid, chat, login, path, info), loop).result(timeout=120)
        except Exception as e:
            log.warning("night: клип %s не поставлен в очередь: %s", login, e)

    was = sum(len(x) for x in (taken or {}).values())

    def on_state(st):   # st — что осталось; None — разбор закончен
        if st is None:
            night_forget()
            return
        fresh = sum(len(x) for x in st["taken"].values()) > was   # новые клипы есть — это не «зависший» разбор
        store.write_json(NIGHT_STATE, {**st, "chat": chat, "uid": uid, "tries": 0 if fresh else tries})

    def on_event(text):
        fire(bot.send_message(chat, text), loop)

    run = night.NightRun(logins, per, cfg.DATA_DIR / "night", on_clip, on_event,
                         lambda: queue._unfinished_tasks,   # в очереди + монтируется сейчас
                         on_vod=vod_mark, vods=vods,                    # эту запись сами повторно не режем
                         taken=taken, on_state=on_state)
    if paused:
        run.pause_ev.set()
    NIGHT["run"] = run
    run.start()
    await bot.send_message(chat, f"🌙 {why or 'Разбор прошедших стримов'}: {html.escape(', '.join(logins))} — "
                                 f"по {per} клипов, "
                                 "по очереди.\nТабло ниже обновляется само. Остановить: /night stop")
    dash = await bot.send_message(chat, night_dash_text(run), reply_markup=night_kb(run))
    try:
        await bot.pin_chat_message(chat, dash.message_id, disable_notification=True)
    except Exception:
        pass
    asyncio.create_task(_night_dash(bot, chat, run, dash.message_id))
    return True


def night_planned():
    """Перезапуск по команде владельца попыткой разбора не считаем."""
    if st := store.read_json(NIGHT_STATE, None):
        store.write_json(NIGHT_STATE, {**st, "tries": -1})


async def night_resume(bot: Bot):
    """Разбор, прерванный перезапуском: те же стримеры и записи, уже взятые моменты не повторяем."""
    try:
        st = store.read_json(NIGHT_STATE, None)
        if not st:
            return
        tries = st.get("tries", 0) + 1
        if tries > 3 or not st.get("logins") or cfg.ALLOWED_USERS and st["uid"] not in cfg.ALLOWED_USERS:
            night_forget()
            return
        store.write_json(NIGHT_STATE, {**st, "tries": tries})
        await start_night(bot, st["chat"], st["uid"], st["logins"], st["per"], "Продолжаю разбор после перезапуска",
                          st.get("vods"), st.get("taken"), bool(st.get("paused")), tries)
    except Exception:   # разбор не должен помешать боту запуститься
        log.exception("night resume")


VOD_DONE = cfg.DATA_DIR / "vod_done.json"


def yt_key(path: str) -> str:
    """Один ключ на канал: хэндл — в нижнем регистре (YouTube его не различает), id канала — как есть."""
    path = path.strip("/")
    if path.startswith("channel/"):
        path = path[len("channel/"):]
    return path.lower() if path.startswith("@") else path
TW_LOGIN = re.compile(r"^[A-Za-z0-9_]{3,25}$")   # {логин: id последней разобранной записи}


def vod_logins() -> list[str]:
    """Чьи прошедшие стримы режем: стримеры кампаний (ник Twitch) и список автопилота."""
    from . import earn
    out = []
    main = next(iter(sorted(cfg.ALLOWED_USERS)), 0)
    for c in (get_camps(main) if main else {}).values():
        lab = c.get("label") or ""
        y = re.search(r"youtube(?:\.com)?\W*(@[\w.\-]{3,30}|(?:channel/)?UC[\w-]{22})", lab, re.I)
        if y:
            out.append("yt:" + yt_key(y.group(1)))
        m = re.search(r"twitch(?:\.tv)?\W*([A-Za-z0-9_]{3,25})", lab, re.I)
        if not m:
            continue
        nick = (earn.camp_req(c).get("nick") or "").strip().lstrip("@")
        out.append((nick if TW_LOGIN.match(nick) else m.group(1)).lower())
    for n in get_global().get("auto_list") or []:
        src = live.parse_source(str(n))
        if src and src["platform"] == "twitch":
            out.append(src["key"])
        elif src and src["platform"] == "youtube" and not src["fixed"]:
            path = src["url"].split("youtube.com/", 1)[-1].rsplit("/live", 1)[0]   # @ник, channel/UC…, c/…
            out.append("yt:" + yt_key(path))
    return list(dict.fromkeys(out))


def vod_mark(login: str, vid: str):
    d = store.read_json(VOD_DONE, {}) or {}
    d[login] = vid
    store.write_json(VOD_DONE, d)


def vod_new(logins: list[str]) -> dict:
    """{логин: запись} — эфир закончился, запись ещё не разбирали (не старше суток). Стримера, которого видим
    впервые (запуск бота, новый в кампаниях), только запоминаем: его прошлые записи сами не режем."""
    done, out = store.read_json(VOD_DONE, {}) or {}, {}
    for login in logins:
        try:
            v = (ytvod.latest_vod if login.startswith("yt:") else night.latest_vod)(login)
        except Exception as e:
            log.info("vod %s: %s", login, e)
            continue
        if not v or v["live"]:
            continue
        if login not in done:
            vod_mark(login, v["id"])
        elif v["dur"] >= 600 and v["ago"] < 86400 and done.get(login) != v["id"]:
            out[login] = v
    return out


VOD_TRIES = cfg.DATA_DIR / "vod-tries.json"   # запись → сколько раз начинали: повторяем, но не бесконечно


def vod_limit(vods: dict) -> dict:
    """Записи, которые ещё стоит пробовать (до 3 раз); остальные помечаем разобранными."""
    if not vods:
        return {}
    tries, out = store.read_json(VOD_TRIES, {}) or {}, {}
    for login, v in vods.items():
        n = tries.pop(str(v["id"]), 0) + 1
        tries[str(v["id"])] = n   # свежие — в конце, старые вытесняются
        if n > 3:
            vod_mark(login, v["id"])
        else:
            out[login] = v
    store.write_json(VOD_TRIES, dict(list(tries.items())[-50:]))
    return out


async def vod_auto(bot: Bot):
    """Стрим закончился — сам режу его запись (раз в 20 минут смотрю, у кого появилась новая)."""
    await asyncio.sleep(120)
    while True:
        try:
            g = get_global()
            owner = next(iter(sorted(cfg.ALLOWED_USERS)), 0)
            chat = g.get("vod_chat") or g.get("auto_chat") or owner
            run = NIGHT["run"]
            if g.get("vod_auto") == "on" and chat and not (run and run.is_alive()):
                vods = vod_limit(await asyncio.to_thread(vod_new, vod_logins()))
                if vods:
                    await start_night(bot, chat, owner or chat, list(vods), cfg.NIGHT_CLIPS,
                                      "Стрим закончился — режу запись", vods)
        except Exception:
            log.exception("vod auto")
        await asyncio.sleep(1200)


def night_kb(run) -> InlineKeyboardMarkup:
    """Кнопки под табло разбора: передумал — меньше/больше клипов, пауза, отмена."""
    p = "▶️ Продолжить" if run.pause_ev.is_set() else "⏸ Пауза"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=p, callback_data="nd:pause"),
         InlineKeyboardButton(text="✖ Отменить", callback_data="nd:stop")],
        [InlineKeyboardButton(text="➖ Меньше клипов", callback_data="nd:less"),
         InlineKeyboardButton(text="➕ Больше клипов", callback_data="nd:more")]])


@router.callback_query(F.data.startswith("nd:"))
async def on_night_dash(c: CallbackQuery, bot: Bot):
    run = NIGHT["run"]
    if not run or not run.is_alive():
        await c.answer("Разбор уже закончился")
        return await c.message.edit_reply_markup(reply_markup=None)
    act = c.data.split(":")[1]
    if act == "pause":
        await c.answer("⏸ Пауза — текущий клип домонтирую" if run.toggle_pause() else "▶️ Продолжаю")
    elif act in ("less", "more"):
        n = run.change_per(-1 if act == "less" else 1)
        await c.answer(f"Беру по {n} клип(ов) на стримера")
    elif act == "stop":
        res = stop_night()
        await c.answer("⏹ Остановил")
        await c.message.edit_text(run.status() + "\n\n⏹ Отменено." + (f"\n{html.escape(res)}" if res else ""))
        await mark_dropped(bot)
        return
    try:
        await c.message.edit_text(night_dash_text(run), reply_markup=night_kb(run))
    except TelegramBadRequest:
        pass


def night_dash_text(run) -> str:
    now = time.strftime("%H:%M:%S", time.gmtime(time.time() + cfg.TZ_OFFSET * 3600))
    return f"{run.status()}\n\n{work_line()}\n\n<i>обновлено {now}</i>"


async def _night_dash(bot: Bot, chat: int, run, mid: int):
    last = ""
    while run.is_alive():
        text = night_dash_text(run)
        if text != last:
            try:
                await bot.edit_message_text(text, chat_id=chat, message_id=mid, reply_markup=night_kb(run))
                last = text
            except TelegramBadRequest as e:
                if "not found" in str(e).lower():
                    break
            except Exception as e:   # Telegram тормозит — не страшно, обновим в следующий раз
                log.warning("night dash: %s", type(e).__name__)
        await asyncio.sleep(cfg.LIVE_DASH_EVERY)
    try:
        await bot.edit_message_text(run.status() + "\n\n⏹ Ночной разбор завершён.", chat_id=chat, message_id=mid)
        await bot.unpin_chat_message(chat, message_id=mid)
    except Exception:
        pass


async def _night_clip(bot: Bot, uid: int, chat: int, login: str, path: Path, info: dict):
    run = NIGHT["run"]
    if not run or run.stop_ev.is_set():
        Path(path).unlink(missing_ok=True)
        return
    workdir = cfg.DATA_DIR / "jobs" / uuid.uuid4().hex[:10]
    workdir.mkdir(parents=True, exist_ok=True)
    src = workdir / "source.mp4"
    shutil.move(str(path), src)
    mood = chatmood.describe(info.get("mood"))
    status = await bot.send_message(chat, f"🌙 <b>{html.escape(login)}</b>: момент на {fmt_hms(info['at'])} эфира — "
                                          f"{info['users']} чел. за 10 с (обычно ~{info['norm']:.0f})."
                                          + (f"\n{html.escape(mood)}" if mood else "") + "\nВ очереди на монтаж…",
                                  disable_notification=True)
    await queue.put({"type": "live", "src": src, "workdir": workdir, "chat_id": chat, "uid": uid,
                     "status_id": status.message_id, "channel": (f"YouTube {login[3:]}" if login.startswith("yt:")
                                                               else f"Twitch {login}"), "live_key": "night",
                     "mood": info.get("mood"), "span": info.get("span")})
    jobs_sync()


# ---------- Публикация на YouTube (через браузер на ПК) ----------

OUTBOX = cfg.DATA_DIR / "outbox"
YTQ: asyncio.Queue = asyncio.Queue()
YT_LABELS = {"off": "выкл", "button": "на проверку", "auto": "сразу"}   # как в меню ⚙️
VIS_LABELS = {"PUBLIC": "публично", "UNLISTED": "по ссылке", "PRIVATE": "приватно"}


def clip_safety(r: dict, A: dict) -> dict:
    spans = r.get("spans") or [(r["start"], r["end"])]   # собран из кусков — речь между ними в клип не вошла
    speech = " ".join(sg.get("t", "") for sg in A.get("segments", [])
                      if any(sg.get("e", 0) >= a and sg.get("s", 0) <= b for a, b in spans))
    chk = safety.check(speech, None, (r.get("mood") or {}).get("adult", 0.0))
    if chk["adult"]:
        log.info("18+ (%s–%s): %s", round(r["start"]), round(r["end"]), "; ".join(chk["reasons"]))
    return chk


PUB_KEYS = cfg.DATA_DIR / "yt-published-keys.json"   # {ключ клипа: {"url", "ts"}} — что уже выложено


def clip_key(r: dict, A: dict, st: dict | None) -> str:
    """Один и тот же клип одного видео (после перезапуска или повторной отправки) — один ключ.
    Эфиры не ключуем: там у каждого куска свой файл и отсчёт с нуля."""
    if st and st.get("_src_name"):
        return ""
    src = A.get("src_url") or (st or {}).get("_src_file") or ""
    if not src:
        return ""
    return f"{src}|{r.get('content', 'auto')}|{round(float(r['start']))}|{round(float(r['end']))}"


def note_published(key: str, url: str):
    if not key:
        return
    def add(d):
        d = {k: v for k, v in (d or {}).items() if time.time() - v.get("ts", 0) < 30 * 86400}
        d[key] = {"url": url or "", "ts": time.time()}
        return d
    store.update_json(PUB_KEYS, add, {}, ensure_ascii=False)


def _qa_norm(x: str) -> str:
    from . import qa
    return qa._norm(x) or "\0"


def qa_expect(st: dict, camps: dict) -> dict:
    """Требования к картинке ролика: надпись стримера (или своего канала), без чужих надписей, теги."""
    game = st.get("content") in pipeline.GAMES
    label = pipeline.expected_label(st)
    others = [c.get("label") or "" for k, c in camps.items() if k != st.get("camp_id") or not game]
    if st.get("content") != "movie":
        forbid = [st.get("mark_kino") or "", pipeline.own_label("kino")] + others
    else:
        forbid = [c.get("label") or "" for c in camps.values()] + [pipeline.own_label("game")]
    return {"content": st.get("content", ""), "label": label, "forbid": [f for f in forbid if f and _qa_norm(f) != _qa_norm(label)
                                                       and _qa_norm(f) not in _qa_norm(label) and _qa_norm(label) not in _qa_norm(f)],
            "tags": st.get("camp_tags", "") if game and st.get("camp_id") else ""}


def yt_prepare(r: dict, A: dict, st: dict | None = None) -> dict | None:
    """Кладёт клип в «исходящие» для YouTube: название, описание, проверка 18+.
    Тот же клип того же видео второй раз в исходящие не кладём (иначе после перезапуска — дубль)."""
    g = get_global()
    mode = g.get("yt_mode", "off")
    if mode == "off" or not ytupload.available():
        return None
    if mode == "auto" and g.get("auto_on") == "on":
        mode = "button"   # автопилот: каждый клип сначала тебе на проверку, даже если в /youtube стоит «сразу»
    OUTBOX.mkdir(parents=True, exist_ok=True)
    ytupload.cleanup_old(OUTBOX)
    key = clip_key(r, A, st)
    if key:
        done = (store.read_json(PUB_KEYS, {}) or {}).get(key)
        if done:   # этот клип уже выложен — второй раз не грузим (стримеры за повторы не платят)
            r["yt_dup"] = done.get("url") or "уже на канале"
            return None
        for mf in OUTBOX.glob("*.json"):
            old = store.read_json(mf, {}) or {}
            if old.get("key") == key and (OUTBOX / f"{mf.stem}.mp4").exists():
                return {"id": mf.stem, "mode": mode, **clip_safety(r, A)}
    cid = uuid.uuid4().hex[:10]
    shutil.copy(r["path"], OUTBOX / f"{cid}.mp4")
    if r.get("cover") and Path(r["cover"]).exists():   # обложка уйдёт на YouTube вместе с клипом
        shutil.copy(r["cover"], OUTBOX / f"{cid}.jpg")
    chk = clip_safety(r, A)
    content = r.get("content", "auto")
    chan = "kino" if content == "movie" else "game"
    base = (r.get("text") or r.get("title") or ("Момент из фильма" if chan == "kino" else "Момент со стрима"))
    base = base.replace("*", "").strip()
    title = f"{base} #shorts"[:100]
    tags = YT_TAGS.get(content) or YT_TAGS[chan]
    desc = f"{base}\n\n{tags}\nTG: {cfg.TG_NICK}"
    lost = False
    if cfg.LLM_ON and st is not None:
        # тот же текст, что ИИ написал для подписи: шаблон названия («Крючок | Фильм #movies»),
        # описание сцены, хэштеги. Раньше на YouTube уходил только рабочий заголовок + #shorts.
        try:
            p = pub_text(r, st, A["segments"], A.get("lang"))
            lost = bool(p.get("lost"))
            t = p["title"].strip()
            title = (t if "#shorts" in t.lower() else f"{t} #shorts")[:100]
            body = re.sub(r"(\s*#\S+)+\s*$", "", p["desc"]).strip()   # хэштеги — один раз, ниже
            ptags = p["tags"]
            if content in pipeline.GAMES:   # теги стримера — первыми, всего не больше 5
                ptags = ai.fit_tags(ptags, pipeline._with_detected(st, A).get("camp_tags", ""))
            desc = f"{body}\n\n{ptags}\nTG: {cfg.TG_NICK}".strip()
        except Exception as e:
            log.warning("yt text: %s", e)
            lost = True
    eff = pipeline._with_detected(st, A) if st is not None else {}
    if eff.get("camp_id") and content in pipeline.GAMES:
        title, desc = camp_dress(title, desc, eff)
    meta = {"title": title, "desc": desc, "adult": chk["adult"], "reasons": chk["reasons"],
            "content": content, "chan": chan, "key": key, "made": time.time()}
    if (st or {}).get("_uid"):   # кто нарезал: кампании при публикации берём из ЕГО настроек
        meta["uid"] = st["_uid"]
    if eff.get("camp_id") and content in pipeline.GAMES:   # для отчёта по кампании и её площадок
        meta["camp"] = eff["camp_id"]
        plats = {"youtube": "yt", "tiktok": "tt", "instagram": "ig"}
        allow = [plats[p] for p in (eff.get("camp_req") or {}).get("platforms", []) if p in plats]
        if allow:
            meta["only"] = allow
    if lost:
        meta["ai_lost"] = True   # название и описание — заглушки: в карточке просим проверить
    if A.get("film_risk") and content == "movie":   # для оценки клипа до решения (verdict.py)
        meta["risk"] = A["film_risk"]
    if "film_probe" in A and content == "movie":   # что YouTube ответил о кусках фильма до нарезки
        meta["probe"] = A["film_probe"]
    beep = eff.get("censor", "off")
    if chk.get("heavy") and (beep == "off" or beep == "games" and content == "movie"):
        meta["swear"] = chk["heavy"]
    ap = r.get("applied") or {}
    if ap.get("music") or ap.get("track") and not ap.get("track_free"):   # под клипом или в эдите про героя
        meta["music"] = True
    if ap.get("track_id") and not ap.get("track_free"):   # будет претензия — снимем именно этот трек
        meta["track"] = [ap["track_id"], ap.get("track", "")]
    if r.get("pattern"):   # какой шаблон названия — в 📊 Статистике видно, какой набирает больше
        meta["pattern"] = r["pattern"]
    if st is not None:   # что должно и чего не должно быть на видео — для проверки перед выкладкой (qa)
        meta["expect"] = qa_expect({**eff, "content": content}, eff.get("_camps") or st.get("_camps") or {})
    if A.get("src_url"):
        meta["src_url"] = A["src_url"]
    elif A.get("src_tg"):
        meta["src_tg"], meta["src_name"] = A["src_tg"], A.get("src_name", "")
    if r.get("series"):   # части одной сцены фильма — чтобы в очереди шли 1 → 2 → 3
        meta.update(series=r["series"], part=r.get("part", 0), parts=r.get("parts", 1))
    if content in pipeline.GAMES and r.get("spans"):   # собран из повторных попыток: «от и до» — это минуты лишнего
        meta["spans"] = [[round(a, 2), round(b, 2)] for a, b in r["spans"]]
    elif content in pipeline.GAMES and A.get("src_path"):   # из этого куска клип можно перерезать длиннее
        if piece := pieces.save(cid, Path(A["src_path"]), float(r["start"]), float(r["end"])):
            who = [A.get("src_title"), A.get("src_owner"), (st or {}).get("_src_name"), (st or {}).get("_src_file"),
                   A.get("screen_nick")]
            meta["piece"] = piece
            meta["cut"] = {"who": " ".join(x for x in who if x)[:300], "game": A.get("game", ""),
                           "text": r.get("text", ""), "mood": r.get("mood")}
    (OUTBOX / f"{cid}.json").write_text(json.dumps(meta, ensure_ascii=False))
    return {"id": cid, "mode": mode, **chk}


# теги в описании YouTube — под нишу канала
YT_TAGS = {"kino": "#фильм #кино #сериал #моменты #shorts",
           "game": "#gaming #игры #shorts",
           "mlbb": "#mlbb #mobilelegends #gaming #shorts",
           "pubg": "#pubg #pubgmobile #gaming #shorts",
           "gta": "#gta #gta5 #gaming #shorts",
           "cs2": "#cs2 #counterstrike #gaming #shorts"}
CHAN_ICON = {"kino": "🎥 Кино", "game": "🎮 Игры"}


def yt_chan(cid: str) -> str:
    """На какой канал идёт клип: 'kino' (Хроногейт Кино) или 'game' (FRAGMENT Clips)."""
    return meta_chan(store.read_cached(OUTBOX / f"{cid}.json"))


def meta_chan(meta: dict) -> str:
    if meta.get("chan") in ytupload.CHANNELS:
        return meta["chan"]
    if meta.get("content") == "movie" or "#фильм" in meta.get("desc", ""):   # клипы, сделанные до разделения
        return "kino"
    return "game"


def yt_kb(cid: str, adult: bool) -> InlineKeyboardMarkup:
    ch = yt_chan(cid)
    t = ("📤 Выложить (18+)" if adult else "📤 Выложить") + " → " + CHAN_ICON[ch][:1] + " " + chan_name(ch)
    rows = [[InlineKeyboardButton(text=t, callback_data=f"ytup:{cid}"),
             InlineKeyboardButton(text="🗑", callback_data=f"ytno:{cid}")],
            details_row(cid)]
    if clip_room(cid, store.read_json(OUTBOX / f"{cid}.json", {}) or {}):
        rows.append([InlineKeyboardButton(text="↔️ Длиннее", callback_data=f"longer:{cid}")])
    try:   # ошибся с типом/моментом — перерезать то же видео без повторной ссылки
        m = json.loads((OUTBOX / f"{cid}.json").read_text())
        if m.get("src_url") or m.get("src_tg"):
            rows.append(recut_row(cid))
    except (OSError, ValueError):
        pass
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chan_name(chan: str) -> str:
    """Название YouTube-канала, куда уйдёт клип (на кнопке видно, куда именно)."""
    try:
        return ytupload.CHANNELS[chan]["name"]
    except Exception:
        return CHAN_ICON.get(chan, chan)


def details_row(cid: str) -> list:
    """«📋 Детали»: название, описание, теги и обложка — по кнопке, а не простынёй под каждым клипом."""
    row = [InlineKeyboardButton(text="📋 Детали", callback_data=f"ui:det:{cid}")]
    meta = store.read_json(OUTBOX / f"{cid}.json", {}) or {}
    if meta and ui.can_ig(meta, meta_chan(meta)):
        row.append(InlineKeyboardButton(text="📸 В Instagram", callback_data=f"ui:ig:{cid}"))
    return row


def recut_row(cid: str) -> list:
    return [InlineKeyboardButton(text="🔁 Перерезать", callback_data=f"recut:{cid}:menu")]


def recut_only_kb(A: dict, title: str, key: str = "") -> InlineKeyboardMarkup | None:
    """Кнопка «Перерезать» под клипом, когда кнопок YouTube нет (публикация выключена или «сразу»)."""
    if A.get("src_url"):
        info = {"src_url": A["src_url"]}
    elif A.get("src_tg"):
        info = {"src_tg": A["src_tg"], "src_name": A.get("src_name", "")}
    else:
        return None
    rid = uuid.uuid4().hex[:10]
    srccache.save_recut(rid, {**info, "title": title[:60], "key": key})
    return InlineKeyboardMarkup(inline_keyboard=[recut_row(rid)])


def _yt_id(url: str) -> str:
    m = re.search(r"(?:shorts/|youtu\.be/|v=)([\w-]{11})", url or "")
    return m.group(1) if m else ""


def forget_old(rep: dict):
    """Перерезка: забыть ключ старого клипа (иначе новый того же куска счёлся бы повтором) и убрать старый
    из «исходящих» и очереди, если он ещё не вышел. С канала ничего не удаляет."""
    key = rep.get("key")
    if not key:
        return
    store.update_json(PUB_KEYS, lambda d: {k: v for k, v in (d or {}).items() if k != key}, {}, ensure_ascii=False)
    olds = [mf.stem for mf in OUTBOX.glob("*.json") if (store.read_json(mf, {}) or {}).get("key") == key] \
        if OUTBOX.exists() else []
    if olds:
        ui._q_save([x for x in ui._q() if x[0] not in olds])
        for o in olds:
            ui.drop_files(o)


async def delete_old_video(bot: Bot, chat: int, rep: dict):
    """Старый ролик с неправильным знаком — с канала долой. Зовётся только после того, как новый вышел."""
    vid = rep.get("vid")
    if not vid:
        return
    try:
        res = await asyncio.to_thread(ytupload.delete_videos, [vid], rep.get("chan") or "game", None,
                                      "перерезка: неправильный знак")
        ok, why = vid in res.get("done", []), str(res.get("failed", {}).get(vid, ""))
    except Exception as e:
        ok, why = False, str(e)
    if ok:
        await bot.send_message(chat, "🗑 Старый ролик с неправильным знаком удалён — вместо него уже вышел исправленный.",
                               disable_notification=True)
    else:
        await bot.send_message(chat, f"⚠️ Старый ролик удалить не вышло ({html.escape(why[:120])}). "
                               f"Удали вручную в Studio: https://youtube.com/shorts/{vid}")


def recut_range(meta: dict) -> list | None:
    """Время куска в исходнике из ключа клипа; None — не сохранилось."""
    km = re.search(r"\|(\d+)\|(\d+)$", meta.get("key") or "")
    return [float(km.group(1)), float(km.group(2))] if km and int(km.group(2)) > int(km.group(1)) else None


def out_vid(meta: dict) -> str:
    """Ролик на YouTube, которым этот клип уже вышел; пусто — не выходил."""
    was = (store.read_json(PUB_KEYS, {}) or {}).get(meta.get("key") or "") or {}
    return _yt_id(meta.get("yt_url", "")) or _yt_id(was.get("url", ""))


def recut_over(meta: dict, kind: str) -> dict:
    """Настройки перерезки клипа: тот же кусок, новый клип займёт место старого."""
    over, key = {"content": kind, "content_lock": 1}, meta.get("key") or ""
    if span := recut_range(meta):   # только этот кусок, а не всё видео заново
        over.update(ranges=[span], clips=1, pick="best")
        if kind in pipeline.GAMES and meta.get("spans"):
            over["beats"] = meta["spans"]
    # клип сам мог быть перерезкой ещё не удалённого ролика: тогда новый заменит и тот ролик
    vid = out_vid(meta) or (meta.get("replace") or {}).get("vid") or ""
    if vid or key:
        over["_replace"] = {"vid": vid, "key": key, "chan": meta.get("chan") or ("kino" if "|movie|" in key else "game")}
        # в эти соцсети клип уже ушёл — новый туда второй раз не пойдёт
        if skip := sorted({p for p in (meta.get("skip") or []) + (meta.get("done") or []) if p != "yt"}):
            over["_replace"]["skip"] = skip
    return over


def recutting(meta: dict, cid: str = "") -> bool:
    """Перерезка этого клипа ждёт очереди нарезки или идёт сейчас. Новый клип с тем же ключом — уже замена."""
    key = meta.get("key")
    return any(not j.get("_replaced") and (cid and j.get("swap") == cid
               or key and ((j.get("over") or {}).get("_replace") or {}).get("key") == key)
               for j in [*queue._queue, STATE.get("job") or {}])


def clip_limit(meta: dict) -> float:
    """До скольких секунд можно удлинить клип: условие кампании (с запасом на вставку в начале) или общий предел."""
    for uid in (meta.get("uid"), next(iter(cfg.ALLOWED_USERS), 0)):
        if uid and (c := get_camps(uid).get(meta.get("camp") or "")):
            top = int((c.get("req") or {}).get("max_len") or 0)
            return min(pieces.MAX_LEN, top - 2.0) if top else pieces.MAX_LEN
    return pieces.MAX_LEN


def clip_room(cid: str, meta: dict) -> float:
    """На сколько секунд этот клип можно удлинить; 0 — нельзя."""
    if meta.get("content") not in pipeline.GAMES or not pieces.has(cid, meta) or meta.get("rights") == "block" \
            or meta.get("done") or meta.get("yt_sent") or out_vid(meta) or ui.nowhere(meta):
        return 0.0
    return pieces.room(cid, meta, clip_limit(meta))


async def queue_piece(bot: Bot, chat: int, uid: int, cid: str, meta: dict, camp: str = "", add: float = 0,
                      why: str = "") -> bool:
    """Перерезать клип из его куска: add — на столько секунд длиннее. Старый клип остаётся, пока новый не готов."""
    workdir = cfg.DATA_DIR / "jobs" / uuid.uuid4().hex[:10]
    src = workdir / "source.mp4"
    try:   # копия: старый клип и его кусок за время ожидания могут удалить
        workdir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copy, pieces.path(cid), src)
        title = html.escape(ui._no_tags(meta.get("title") or "клип")[:60])
        status = await bot.send_message(chat, f"⏳ {why or 'Перережу'}: {title}", disable_notification=True)
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        log.warning("перерезка %s не встала в очередь: %s", cid, e)
        return False
    cut = meta.get("cut") or {}
    await queue.put({"type": "live", "src": src, "workdir": workdir, "chat_id": chat, "uid": uid,
                     "status_id": status.message_id, "channel": cut.get("who", ""), "live_key": "recut",
                     "label": f"🔧 {ui._no_tags(meta.get('title') or 'клип')}"[:60], "mood": cut.get("mood"),
                     "span": meta["piece"][:2], "swap": cid, "old": meta, "camp": camp, "add": add})
    jobs_sync()
    return True


def recut_style(st: dict, job: dict) -> dict:
    """Настройки перерезки из куска: тип видео и стример уже известны, заново их не угадываем."""
    kind = job["old"]["content"]
    if st.get("content") != kind:
        st = {**st, **pipeline.TYPE_STYLE.get(kind, {}), **({"subs": "none"} if st.get("subs") == "none" else {})}
    st = {**st, "content": kind, "content_lock": 1}
    st["camp_force"] = job.get("camp") or "-"   # без кампании — тоже решено: по обрывку названия её не ищем
    if job.get("add") or (job["old"].get("cut") or {}).get("long"):
        st["jumpcut"] = "off"   # вырезанные паузы съели бы прибавку
    return st


def swap_clip(job: dict, new: str, r: dict) -> bool:
    """Готовый новый клип встаёт на место старого. False — старый уже вышел, новый убран."""
    old, snap = job["swap"], job["old"]
    om = store.read_json(OUTBOX / f"{old}.json", None)
    if old in ui.OUT or old in ui._busy_cids() or om and (om.get("yt_sent") or om.get("done") or om.get("yt_url")):
        ui.drop_files(new)
        return False
    mf = OUTBOX / f"{new}.json"
    nm = store.read_json(mf, {}) or {}
    was_meta = {**snap, **(om or {})}
    for k in ("autofix", "src_url", "src_tg", "src_name", "replace", "skip", "ord"):
        if k in was_meta:
            nm[k] = was_meta[k]
    if snap.get("cut") and nm.get("piece"):
        nm["cut"] = {**snap["cut"], "long": bool(job.get("add") or snap["cut"].get("long"))}
    if (was := recut_range(snap)) and snap.get("piece"):   # ключ — в секундах исходника, а не куска
        d = was[0] - snap["piece"][0]
        nm["key"] = f"{snap['key'].rsplit('|', 2)[0]}|{round(r['start'] + d)}|{round(r['end'] + d)}"
    if om is not None:   # старый удалили за это время — новый просто ждёт решения
        nm["made"] = ui.made_ts(old)   # место среди решений
        q = ui._q()
        if any(x[0] == old for x in q):
            nm["approved"] = True
            ui._q_save([[new, *x[1:]] if x[0] == old else x for x in q])
    mf.write_text(json.dumps(nm, ensure_ascii=False))
    ui.legacy_forget(old)
    digest.forget(OUTBOX / f"{old}.mp4")   # иначе старый вариант ушёл бы в соцсеть или подборку из архива
    ui.drop_files(old)
    return True


@router.callback_query(F.data.startswith("longer:"))
async def on_longer(c: CallbackQuery):
    try:
        said = await cards.longer(c.bot, c.data.split(":", 1)[1], c.message.chat.id)
    except cards.Refuse as e:
        said = str(e)
    await c.answer(said[:190], show_alert=True)


@router.callback_query(F.data.startswith("recut:"))
async def on_recut(c: CallbackQuery):
    parts = c.data.split(":")
    cid, kind = parts[1], parts[2]
    arg = parts[3] if len(parts) > 3 else ""
    try:
        meta = json.loads((OUTBOX / f"{cid}.json").read_text())
    except (OSError, ValueError):
        meta = srccache.load_recut(cid) or {}
    if recutting(meta, cid):
        return await c.answer(cards.RECUTTING, show_alert=True)
    url, tg = meta.get("src_url"), meta.get("src_tg")
    if not (url or tg):
        return await c.answer("Ссылка на исходник не сохранилась — пришли её заново.", show_alert=True)
    uid = c.from_user.id
    B_ = InlineKeyboardButton
    if kind == "menu":   # шаг 1: игра или фильм
        await c.answer()
        return await c.message.answer("🔁 Как перерезать этот клип?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [B_(text="🎮 Игра / стрим", callback_data=f"recut:{cid}:mlbb:?"),
             B_(text="🎥 Фильм", callback_data=f"recut:{cid}:movie:-")]]))
    camps = {} if is_guest(uid) else get_camps(uid)
    if kind in pipeline.GAMES and arg in ("", "?") and camps:   # шаг 2: чей стрим — от этого ник и теги
        await c.answer()
        rows = [[B_(text=f"💰 {cc['name']}", callback_data=f"recut:{cid}:{kind}:{k}")] for k, cc in camps.items()]
        rows.append([B_(text="Без стримера — мой ник", callback_data=f"recut:{cid}:{kind}:-")])
        kbd = InlineKeyboardMarkup(inline_keyboard=rows)
        if c.message.text:   # наше меню «как перерезать» — правим его
            return await c.message.edit_text("🔁 Чей это стрим? От этого ник на видео и теги.", reply_markup=kbd)
        return await c.message.answer("🔁 Чей это стрим? От этого ник на видео и теги.", reply_markup=kbd)
    over = recut_over(meta, kind)
    if kind in pipeline.GAMES:
        over["camp_force"] = arg if arg in camps else "-"
    vid = (over.get("_replace") or {}).get("vid")
    who = ("как фильм" if kind == "movie" else "как игру" +
           (f" ({camps[arg]['name']})" if arg in camps else " (без стримера)"))
    await queue_recut(c.bot, c.message.chat.id, uid, meta, over, who + (" — старый ролик удалю с канала" if vid else ""))
    await c.answer("В очереди")


async def queue_recut(bot: Bot, chat: int, uid: int, meta: dict, over: dict, who: str):
    """Поставить перерезку исходника в очередь нарезки (кнопка «Перерезать» и пачка старых клипов)."""
    url, tg = meta.get("src_url"), meta.get("src_tg")
    what = url or meta.get("src_name") or "видеофайл"
    cached = srccache.lookup(src_key(url) if url else srccache.key_for("tg", tg))
    status = await bot.send_message(chat, f"⏳ Перережу {who}{' (видео уже на ПК, качать не буду)' if cached else ''}: "
                                          f"{html.escape(what[:60])}", disable_web_page_preview=True)
    job = {"type": "new", "label": meta.get("title", what)[:40], "over": over,
           "chat_id": chat, "uid": uid, "status_id": status.message_id,
           "qid": uuid.uuid4().hex[:8], "added": time.time()}
    if url:
        job.update(src="url", url=url)
    else:
        job.update(src="file", file_id=tg, file_name=meta.get("src_name", ""))
    await queue.put(job)
    jobs_sync()


async def yt_worker(bot: Bot):
    """Публикация одобренных клипов по очереди: YouTube, TikTok, Instagram (см. ui.publish)."""
    while True:
        cid, chat = await YTQ.get()
        if ui.PUBLISHING.get("stop"):   # бот сейчас перезапустится
            ui.put_back(cid, chat)
            YTQ.task_done()
            continue
        try:
            await ui.publish(bot, cid, chat)
        except Exception as e:
            log.exception("publish worker")
            meta = store.read_json(OUTBOX / f"{cid}.json", {}) or {}
            left = bool(meta) and (OUTBOX / f"{cid}.mp4").exists()
            try:
                await bot.send_message(chat, f"❌ Не выложил «{html.escape((meta.get('title') or cid)[:80])}»: "
                                             f"{html.escape(str(e)[:200])}"
                                             + ("\n\nКлип не потерян — повтори кнопкой." if left else ""),
                                       reply_markup=yt_kb(cid, bool(meta.get("adult"))) if left else None)
            except Exception:   # Telegram недоступен — остальные клипы всё равно выкладываем
                log.exception("publish worker: сообщение не ушло")
        finally:
            YTQ.task_done()


@router.message(Command("youtube"))
async def youtube_cmd(m: Message):
    """Старое меню заменено общим меню публикации: YouTube (2 канала), TikTok, Instagram — в одном месте."""
    text, markup = ui.pub_view()
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("ytlogin"))
async def on_ytlogin(c: CallbackQuery):
    chan = c.data.split(":", 1)[1] if ":" in c.data else "game"
    name = ytupload._chan(chan)["name"]
    await c.answer()
    if ytupload.needs_verify(chan):
        await c.message.answer(f"🔑 На ПК открывается окно загрузки YouTube для «{name}» (зайди через AnyDesk). "
                               "Когда появится «Подтверждение личности» — нажми «Далее» и подтверди пароль или код "
                               "с телефона. Окно закроется само. Жду до 15 минут.")
        ok, info = await asyncio.to_thread(ytupload.login_window, chan)
        await c.message.answer(f"✅ {html.escape(info)}" if ok else f"❌ {html.escape(info)}")
        return
    await c.message.answer(f"🔑 На ПК открывается окно YouTube Studio для канала «{name}» (зайди через AnyDesk).\n"
                           "Если откроется другой канал — нажми на аватар справа вверху → «Сменить аккаунт» → "
                           f"«{name}». Если просит вход — войди в Google сам. Жду до 15 минут.")
    ok, info = await asyncio.to_thread(ytupload.login_window, chan)
    if ok:   # вход починен — не ждём следующей пробы
        ui.unbreak("yt", chan)
    await c.message.answer(f"✅ Подключён канал: {html.escape(info)}" if ok else f"❌ {html.escape(info)}")


async def yt_status_lines() -> list[str]:
    out = []
    for chan, ch in ytupload.CHANNELS.items():
        try:
            ok, info = await asyncio.to_thread(ytupload.status, chan)
        except Exception as e:
            ok, info = False, str(e)[:200]
        out.append(f"{'✅' if ok else '❌'} YouTube {CHAN_ICON[chan]} ({ch['name']}): "
                   + ("подключён" if ok else html.escape(info)))
    return out


@router.callback_query(F.data.startswith("ytup:"))
async def on_ytup(c: CallbackQuery):
    cid = c.data.split(":", 1)[1]
    meta = store.read_json(OUTBOX / f"{cid}.json", {}) or {}
    stop = ui.nowhere(meta)
    if recutting(meta, cid):
        return await c.answer(cards.RECUTTING, show_alert=True)
    if not stop:
        await ui.pub_enqueue(c.bot, cid, c.message.chat.id)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await c.answer(ui.NO_GAME_IG if stop else "В очереди на YouTube", show_alert=stop)


@router.callback_query(F.data.startswith("ytno:"))
async def on_ytno(c: CallbackQuery):
    cid = c.data.split(":", 1)[1]
    ui.drop_files(cid)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await c.answer("Не публикую")


# ---------- Подборка за неделю (длинное видео 16:9) ----------

DIGEST_HELP = (
    "🎞 <b>Подборка</b> — все готовые клипы бот складывает в архив, а отсюда собирает из них одно "
    "горизонтальное видео 16:9 с таймкодами. Длинные видео набирают часы просмотра для монетизации, "
    "а клипы, вошедшие в подборку, второй раз не повторяются.\n"
    "<code>/digest</code> — меню · <code>/digest 3</code> — за 3 дня · <code>/digest mlbb</code> — только MLBB")


def digest_kb() -> InlineKeyboardMarkup:
    auto = get_global().get("digest_auto") == "on"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎞 Собрать за 7 дней", callback_data="dg:go:7"),
         InlineKeyboardButton(text="за 3 дня", callback_data="dg:go:3")],
        [InlineKeyboardButton(text=("✅ " if auto else "") + "Авто: воскресенье 21:00",
                              callback_data="dg:auto")]])


def digest_text() -> str:
    return f"{DIGEST_HELP}\n\nЗа 7 дней: <b>{digest.stats(7)}</b>"


async def enqueue_digest(bot: Bot, chat: int, uid: int, days: int, game: str = ""):
    st = await bot.send_message(chat, f"🎞 Подборка за {days} дн. в очереди…")
    await queue.put({"type": "digest", "days": days, "game": game, "chat_id": chat, "uid": uid,
                     "status_id": st.message_id})


@router.message(Command("editmusic"))
async def editmusic_cmd(m: Message, command: CommandObject):
    """Музыка для эдита про героя: /editmusic ссылка — скачать звук и нарезать на треки (старые удаляются)."""
    url = (command.args or "").strip()
    if not url.startswith("http"):
        await m.answer(await asyncio.to_thread(outro.music_text)
                       + "\n\nДобавить свою: <code>/editmusic ссылка</code> — скачаю первые 12 минут, нарежу и проверю.")
        return
    await m.answer("🎵 Скачиваю музыку для эдита…")
    for f in outro.EDIT_DIR.glob("*.mp3") if outro.EDIT_DIR.is_dir() else []:
        f.unlink(missing_ok=True)
    try:
        n = await asyncio.to_thread(outro.import_music, url)
        await m.answer(f"✅ Скачал треков: {n}. В эдит попадут, когда YouTube ответит «чисто»: проверяю по одному в день.")
    except Exception as e:
        await m.answer(f"❌ Не скачалось: {html.escape(str(e)[:200])}")


@router.message(Command("digest"))
async def digest_cmd(m: Message, command: CommandObject, bot: Bot):
    args = (command.args or "").lower().split()
    if not args:
        await m.answer(digest_text(), reply_markup=digest_kb())
        return
    days = next((int(a) for a in args if a.isdigit()), 7)
    game = next((a for a in args if a in digest.GAME_NAMES), "")
    await enqueue_digest(bot, m.chat.id, m.from_user.id, max(1, min(days, digest.KEEP_DAYS)), game)


@router.callback_query(F.data.startswith("dg:"))
async def on_digest(c: CallbackQuery, bot: Bot):
    parts = c.data.split(":")
    if parts[1] == "go":
        await c.answer("Ставлю в очередь")
        await enqueue_digest(bot, c.message.chat.id, c.from_user.id, int(parts[2]))
        return
    on = get_global().get("digest_auto") != "on"
    set_setting(c.from_user.id, "digest_auto", "on" if on else "off")
    set_setting(c.from_user.id, "digest_chat", c.message.chat.id)
    try:
        await c.message.edit_text(digest_text(), reply_markup=digest_kb())
    except TelegramBadRequest:
        pass
    await c.answer("Каждое воскресенье в 21:00 соберу подборку" if on else "Автоподборка выключена")


async def _do_digest(bot: Bot, job: dict, progress, set_status):
    chat = job["chat_id"]
    await set_status(f"🎞 Собираю подборку за {job['days']} дн…", force=True)
    res = await asyncio.to_thread(digest.build, job["days"], job.get("game", ""), progress)
    digest.mark_used(res["ids"])
    OUTBOX.mkdir(parents=True, exist_ok=True)
    cid = uuid.uuid4().hex[:10]
    f = OUTBOX / f"{cid}.mp4"
    shutil.move(str(res["path"]), f)
    shutil.rmtree(res["path"].parent, ignore_errors=True)
    kinds = {i.get("content") for i in digest._load() if i.get("id") in set(res["ids"])}
    (OUTBOX / f"{cid}.json").write_text(json.dumps(
        {"title": res["title"], "desc": res["desc"], "adult": res["adult"],
         "chan": "kino" if (job.get("game") == "movie" or kinds == {"movie"}) else "game",
         "reasons": ["в подборке есть клипы 18+"] if res["adult"] else []}, ensure_ascii=False))
    mode = get_global().get("yt_mode", "off")
    kb = yt_kb(cid, res["adult"]) if ytupload.available() and mode != "auto" else None
    cap = (f"🎞 <b>{html.escape(res['title'])}</b>\n{res['count']} клипов · {fmt_hms(res['dur'])}\n\n"
           f"<code>{html.escape(res['desc'][:700])}</code>")[:1024]
    if f.stat().st_size <= UPLOAD_LIMIT:
        await bot.send_video(chat, FSInputFile(f), caption=cap, width=1920, height=1080,
                             duration=int(res["dur"]), supports_streaming=True, request_timeout=1800,
                             reply_markup=kb)
    else:
        await bot.send_message(chat, cap + f"\n\n📁 Файл большой для Telegram, лежит на ПК: {html.escape(str(f))}",
                               reply_markup=kb)
    if ytupload.available() and mode == "auto":
        await ui.pub_enqueue(bot, cid, chat)
    await set_status(f"✅ Подборка готова: {res['count']} клипов, {fmt_hms(res['dur'])}.", force=True)


async def digest_scheduler(bot: Bot):
    """Автоподборка: каждое воскресенье после 21:00 по Ташкенту, один раз в день."""
    while True:
        await asyncio.sleep(600)
        try:
            g = get_global()
            now = datetime.now(timezone(timedelta(hours=cfg.TZ_OFFSET)))
            today = now.strftime("%Y-%m-%d")
            if g.get("digest_auto") != "on" or now.weekday() != 6 or now.hour < 21 or g.get("digest_last") == today:
                continue
            chat = g.get("digest_chat") or next(iter(cfg.ALLOWED_USERS), 0)
            if not chat:
                continue
            set_setting(chat, "digest_last", today)
            if len(digest.pending(7)) < 3:
                await bot.send_message(chat, "🎞 Автоподборка: за неделю меньше 3 новых клипов — пропускаю.")
                continue
            await enqueue_digest(bot, chat, chat, 7)
        except Exception:
            log.exception("digest scheduler")


@router.callback_query(F.data == "noop")
async def noop(c: CallbackQuery):
    await c.answer()


@router.callback_query(F.data.startswith("menu:"))
async def on_menu(c: CallbackQuery):
    sec = c.data.split(":", 1)[1]
    uid = c.from_user.id
    try:
        if sec == "root":
            await c.message.edit_text(settings_text(uid), reply_markup=menu_kb(uid))
        else:
            await c.message.edit_text(f"{MENUS[sec][0]}\n\n" + settings_text(uid),
                                      reply_markup=section_kb(uid, sec))
    except TelegramBadRequest:
        pass
    await c.answer()


@router.callback_query(F.data.startswith("preset:"))
async def on_preset(c: CallbackQuery):
    key = c.data.split(":", 1)[1]
    name = PRESETS[key][0]
    apply_preset(c.from_user.id, key)
    try:
        await c.message.edit_text(f"✅ Пресет «{name}»\n\n" + settings_text(c.from_user.id),
                                  reply_markup=menu_kb(c.from_user.id))
    except TelegramBadRequest:
        pass
    await c.answer(f"Пресет {name}")


@router.callback_query(F.data.startswith("set:"))
async def on_set(c: CallbackQuery):
    _, sec, key, val = c.data.split(":", 3)
    if key in ("clips", "autostop"):
        val = int(val)
    uid = c.from_user.id
    set_setting(uid, key, val)
    if key == "pick" and val == "seq":  # по порядку: всё видео частями до минуты
        set_setting(uid, "clips", 0)
        set_setting(uid, "length", "long")
    if key == "music" and val == "on" and not fx.any_music():
        await c.message.answer("🎵 Сначала пришли мне аудиофайлы с музыкой (см. /music).")
    try:
        await c.message.edit_text(f"{MENUS[sec][0]}\n\n" + settings_text(uid),
                                  reply_markup=section_kb(uid, sec))
    except TelegramBadRequest:
        pass
    await c.answer("Сохранено")


# ---------- Приём видео, музыки, текста ----------

def _sec(tc: str) -> float:
    parts = [int(x) for x in tc.split(":")]
    return parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]


ASK_RE = re.compile(r"\b(только|без|не|нужн\w*|надо|хочу|возьми|бери|убери|нарежь|вырежи|сделай|найди|выбери|покажи|"
                    r"про|где|когда|побольше|поменьше|больше|меньше|экшен\w*|экшн\w*|драк\w*|смешн\w*|сцен\w*)\b", re.I)
NOTE_RE = re.compile(r"\b(фильм\w*|кино|сериал\w*|movie|film|mlbb|млбб|pubg|пабг|пубг|клип\w*|топ|top|тест\w*|test|"
                     r"сезон\w*|сери[яию]|част[ьи])\b", re.I)


def owner_ask(text: str) -> str:
    """Просьба обычными словами рядом со ссылкой: «только драки, без разговоров». Короткие пометки
    («фильм 3», «mlbb 2 клипа») — не просьба, их понимает parse_overrides."""
    t = re.sub(r"\s+", " ", re.sub(r"(?<!\S)/\w+", " ", RANGE_RE.sub(" ", URL_RE.sub(" ", text or "")))).strip(" .,:;-—")
    words = len(re.findall(r"[^\W\d_]{2,}", NOTE_RE.sub(" ", t)))
    return t[:600] if words >= 5 or words >= 2 and ASK_RE.search(t) else ""


def with_ask(over: dict, text: str) -> dict:
    """Просьба владельца → в настройки видео. План сначала показываю; «сразу» в тексте — монтирую без вопроса."""
    ask = "" if over.get("ranges") else owner_ask(text)
    if not ask:
        return over
    over = {**over, "ask": ask}
    if not over.get("test") and not over.get("per_hour") and not re.search(r"\bсразу\b", ask.lower()):
        over["confirm"] = "on"
    return over


def plan_text(clips: list[dict]) -> str:
    """План словами: что за фильм, какие сцены и почему."""
    film = next((c["film_ai"] for c in clips if c.get("film_ai")), "")
    rows = []
    for i, c in enumerate(clips, 1):
        why = f"\n<i>{html.escape(c['why'])}</i>" if c.get("why") else ""
        row = f"<b>{i}.</b> {fmt(c['start'])}–{fmt(c['end'])} {html.escape(c.get('title') or '')}{why}"
        if sum(map(len, rows)) + len(row) > 3300:
            break
        rows.append(row)
    return (f"🎬 Похоже, это «{html.escape(film)}»\n\n" if film else "") + "\n".join(rows)


def parse_overrides(text: str) -> dict:
    """«mlbb 2 https://…», «1:20-2:05», «топ» → настройки только для этого видео."""
    over = {}
    film = re.search(r"[«\"“]([^»\"”]{2,60})[»\"”]", URL_RE.sub(" ", text or ""))
    if film:   # «фильм "Менталист"» — название для подписи нарезки
        over["film"] = film.group(1).strip()
    t = URL_RE.sub(" ", (text or "").lower())
    if film:
        t = t.replace(film.group(0).lower(), " ")
    per_hour = season.parse(RANGE_RE.sub(" ", t))
    ranges = [(_sec(a), _sec(b)) for a, b in RANGE_RE.findall(t)]
    ranges = [(a, b) for a, b in ranges if b > a]
    if ranges:
        over["ranges"] = ranges
    t = RANGE_RE.sub(" ", t)
    if re.search(r"mlbb|млбб|mobile ?legends|мобайл ?легенд", t):
        over["content"] = "mlbb"
    elif re.search(r"pubg|пабг|пубг", t):
        over["content"] = "pubg"
    elif re.search(r"фильм|кино|movie|film|сериал", t):
        over["content"] = "movie"
    if re.search(r"\bтоп\b|\btop\b|подборк", t):
        over["pick"] = "top"
    num = re.search(r"(?<![\d/:.])(\d{1,2})(?![\d/:.])", t)
    if num and 1 <= int(num.group(1)) <= 20 and "top" not in over.get("pick", ""):
        over["clips"] = int(num.group(1))
    if per_hour and not over.get("ranges") and over.get("content", "movie") == "movie" and "pick" not in over:
        over.update(content="movie", per_hour=per_hour)
        over.pop("clips", None)
    if "content" in over:   # тип назван в сообщении — не переопределять автоопределением
        over["content_lock"] = 1
    if testrun.wants_test(t):   # «тест» в подписи — 🧪 проба: смонтировать и прислать, никуда не выкладывать
        over["test"] = 1
    if ("content" in over or "clips" in over) and "pick" not in over:
        over["pick"] = "best"
    return over


def describe_over(over: dict) -> str:
    if not over:
        return ""
    bits = []
    if over.get("ask"):
        bits.append(f"«{html.escape(over['ask'][:200])}»")
    if "content" in over:
        bits.append(_label("content", over["content"]))
    if over.get("pick") == "top":
        bits.append("🏆 Топ-5")
    if "clips" in over:
        bits.append(f"клипов: {over['clips']}")
    if over.get("per_hour"):
        bits.append(f"📺 сезон — до {over['per_hour']} сцен с каждого часа")
    if over.get("ranges"):
        bits.append("куски: " + ", ".join(f"{fmt(a)}–{fmt(b)}" for a, b in over["ranges"]))
    test = "\n🧪 Тест-нарезка: пришлю готовый клип с замерами, никуда не выкладываю и не запоминаю." \
        if over.get("test") else ""
    return ("\n🎯 Для этого видео: " + ", ".join(bits) if bits else "") + test


def job_kb(qid: str, over: dict | None = None) -> InlineKeyboardMarkup:
    """Кнопки под «Принял!»: поправить тип или выбрать моменты, пока видео ждёт в очереди."""
    over = over or {}
    c = over.get("content")
    mark = lambda k, t: ("✅ " if c == k else "") + t
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=mark("mlbb", "⚔️ MLBB"), callback_data=f"job:{qid}:mlbb"),
         InlineKeyboardButton(text=mark("pubg", "🔫 PUBG"), callback_data=f"job:{qid}:pubg"),
         InlineKeyboardButton(text=mark("movie", "🎥 Фильм"), callback_data=f"job:{qid}:movie")],
        [InlineKeyboardButton(text=("✅ " if over.get("confirm") == "on" else "") + "👀 Моменты выберу сам",
                              callback_data=f"job:{qid}:pick"),
         InlineKeyboardButton(text="❌ Убрать", callback_data=f"job:{qid}:drop")]])


def _short_settings(uid: int) -> str:
    st = get_settings(uid)
    clips = "все" if st["clips"] == 0 else st["clips"]
    pick = "моменты выбираешь ты" if st.get("confirm") == "on" else "моменты выбираю сам"
    return f"⚙️ Клипов: {clips} · субтитры: {_label('subs', st['subs'])} · {pick}"


def same_video(job: dict, j: dict | None) -> bool:
    """Две задачи про одно и то же видео (у ссылок — и про те же таймкоды).
    Проба (/test) ничего не выкладывает, а клипы гостя получает только он сам: такие задачи
    настоящую нарезку владельца не заменяют — и наоборот."""
    if not j:
        return False
    a, b = job.get("over") or {}, j.get("over") or {}
    if a.get("test") or b.get("test"):
        return False
    ua, ub = job.get("uid"), j.get("uid")
    if ua != ub and (is_guest(ua) or is_guest(ub)):
        return False
    if job.get("url") and j.get("url"):
        # после перезапуска таймкоды приходят из JSON списками, а не кортежами
        ra, rb = ([tuple(r) for r in o.get("ranges") or []] for o in (a, b))
        return src_key(j["url"]) == src_key(job["url"]) and ra == rb
    return bool(job.get("file_id")) and j.get("file_id") == job.get("file_id")


def queued_same(job: dict) -> bool:
    """То же видео уже ждёт в очереди или режется прямо сейчас."""
    held = [r["job"] for r in (store.read_json(ASK_HOLD, {}) or {}).values()]   # ждёт ответа владельца
    return any(same_video(job, j) for j in [*queue._queue, *held]) or same_video(job, STATE.get("job"))


async def enqueue(m: Message, job: dict, uid: int | None = None, status: Message | None = None):
    uid = uid or m.from_user.id
    if is_guest(uid):   # сезон целиком — только у владельца, гостю режем как обычный фильм
        (job.get("over") or {}).pop("per_hour", None)
    if queued_same({**job, "uid": uid}):
        text = "👌 Это видео уже в очереди — второй раз не ставлю. Ход работы — 🗓 Очередь."
        if status:
            try:
                return await status.edit_text(text)
            except TelegramBadRequest:
                pass
        return await m.answer(text)
    pos = queue.qsize() + (1 if STATE["busy"] else 0)
    if is_guest(uid):   # гостевое видео встаёт после всех видео владельца
        pos = sum(1 for j in list(queue._queue) if not is_guest(j.get("uid"))) + \
              sum(1 for j in list(queue._queue) if j.get("uid") == uid) + (1 if STATE["busy"] else 0)
    job.setdefault("qid", uuid.uuid4().hex[:8])
    text = ("📥 <b>Принял!</b> " + (f"Перед ним в очереди: {pos}." if pos else "Начинаю…")
            + describe_over(job.get("over") or {}) + "\n" + _short_settings(uid)
            + "\n<i>Тип видео определю сам. Ошибся — поправь кнопкой, пока не начал.</i>")
    markup = job_kb(job["qid"], job.get("over"))
    if status:
        try:
            status = await status.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            status = await m.answer(text, reply_markup=markup)
    else:
        status = await m.answer(text, reply_markup=markup)
    job.update(chat_id=m.chat.id, uid=uid, status_id=status.message_id)
    job.setdefault("added", time.time())
    await queue.put(job)
    jobs_sync()


@router.message(F.audio | (F.document & F.document.mime_type.startswith("audio")))
async def on_audio(m: Message, bot: Bot):
    f = m.audio or m.document
    name = re.sub(r"[^\w.\- ]", "_", f.file_name or f"track_{f.file_unique_id}.mp3")
    tg_file = await bot.get_file(f.file_id)
    dst = fx.MUSIC_DIR / name
    if LOCAL and os.path.isabs(tg_file.file_path) and os.path.exists(tg_file.file_path):
        shutil.copy(tg_file.file_path, dst)
    else:
        await bot.download_file(tg_file.file_path, destination=dst)
    await m.answer(f"🎵 Сохранил «{html.escape(name)}». Треков: {len(fx.music_files())}.\n"
                   "Включи музыку: /settings → ✨ Эффекты и звук.")


@router.message(F.video | F.document | F.video_note)
async def on_file(m: Message):
    f = m.video or m.video_note or m.document
    if m.document and not (m.document.mime_type or "").startswith("video"):
        return await m.answer("Это не видео 🙂 Пришли видеофайл, ссылку или аудио для музыки.")
    if f.file_size and f.file_size > DOWNLOAD_LIMIT:
        mb = DOWNLOAD_LIMIT // 1024 // 1024
        return await m.answer(f"Файл больше {mb} МБ — Telegram не даст боту его скачать. "
                              "Скачай видео в 480p/720p или обрежь до нужного куска и пришли снова.")
    over = with_ask(parse_overrides(m.caption or ""), m.caption or "")
    tp = testrun.take(m.from_user.id)   # перед файлом была /test — это проба
    if tp:
        over = {**tp, **over}
    await enqueue(m, {"type": "new", "src": "file", "file_id": f.file_id, "label": "видеофайл",
                      "file_name": (getattr(f, "file_name", None) or "")[:120], "over": over})


async def on_many_links(m: Message, urls: list[str]):
    """Пачка ссылок вперемешку: каждое видео — отдельная задача в очереди, тип (фильм/игра/разговор)
    бот определяет у каждого сам; подпись в той же строке («фильм», «3 клипа») действует только на неё.
    Эфиры в пачке не запускаем — живой режим занимает бота целиком."""
    lines = (m.text or "").splitlines()
    common = parse_overrides(" ".join(ln for ln in lines if not URL_RE.search(ln)))   # общая подпись
    tp = testrun.take(m.from_user.id)   # была /test — проба только для первого видео пачки
    added, skipped, over_limit = [], [], []
    vids = []
    for url in urls:
        src = live.parse_source(url)
        if src and (src["platform"] == "twitch" or "/live/" in url):
            skipped.append(url)
        else:
            vids.append(url)
    jobs, dupes = [], 0
    for url in vids:
        line = next((ln for ln in lines if url in ln), "")
        over = {**common, **parse_overrides(line)}
        if tp:
            over, tp = {**tp, **over}, None
        job = {"type": "new", "src": "url", "url": url, "label": url[:40], "over": over, "uid": m.from_user.id}
        if queued_same(job) or any(same_video(job, j) for j in jobs):
            dupes += 1
            continue
        jobs.append(job)
    if is_guest(m.from_user.id):   # гостю — не больше, чем осталось до лимита очереди (повторы мест не занимают)
        jobs, over_limit = guest.take_for_guest(jobs, guest_jobs(m.from_user.id))
    for job in jobs:
        url, over = job["url"], job["over"]
        status = await m.answer(f"⏳ В очереди: {html.escape(url[:60])}" + describe_over(over),
                                disable_web_page_preview=True)
        job.update(chat_id=m.chat.id, status_id=status.message_id,
                   qid=uuid.uuid4().hex[:8], added=time.time())
        await queue.put(job)
        added.append(url)
    jobs_sync()
    text = (f"📥 Принял {len(added)} видео — режу по очереди, тип каждого (фильм, игра, разговор) "
            "определяю сам, клипы раскладываю по своим каналам. Ход работы — 📋 Очередь (/queue).")
    if dupes:
        text = (f"{text}\n" if added else "") + f"👌 Уже в очереди — второй раз не ставлю: {dupes}."
    if skipped:
        text += f"\n🔴 Эфиры пропустил ({len(skipped)}): живой режим запускай отдельной ссылкой."
    if over_limit:
        text += (f"\n⏳ Ещё {len(over_limit)} не поставил: у тебя может быть не больше {guest.MAX_JOBS} видео "
                 "в работе. Пришли их, когда эти нарежутся.")
    await m.answer(text)


@router.message(F.text.regexp(URL_RE, mode=RegexpMode.SEARCH))   # «фильм 3 https://…», «/film https://…»
async def on_link(m: Message, bot: Bot):
    urls = list(dict.fromkeys(fix_url(u) for u in URL_RE.findall(m.text)))
    if len(urls) > 1:
        return await on_many_links(m, urls)
    url = urls[0]
    uid, guest_user = m.from_user.id, is_guest(m.from_user.id)
    log.info("ссылка от %s%s: %s", uid, " (гость)" if guest_user else "", url[:80])
    src = live.parse_source(url)
    live_msg = "🔴 Это прямой эфир — его резать нельзя. Пришли ссылку на готовое видео или файл." if guest_user \
        else "🔴 Это прямой эфир — включаю живой режим (не жду, пока стрим закончится)."
    over = with_ask(parse_overrides(m.text), m.text)
    tp = testrun.take(uid)   # перед ссылкой была /test — это проба
    if tp:
        over = {**tp, **over}
    if over.get("test"):
        live_msg = "🧪 Тест-нарезка работает с файлом или готовым видео, а это прямой эфир. " + \
                   ("Пришли файл или запись." if guest_user else "Пришли файл или запись — или /live для эфира.")
    if src and (src["platform"] == "twitch" or "/live/" in url):
        # ссылка на канал Twitch или на эфир YouTube — это стрим, а не готовое видео
        await m.answer(live_msg)
        if over.get("test"):
            return None
        return None if guest_user else await start_live(m, bot, src)
    # проверки ссылки через YouTube идут до полуминуты — сразу отвечаем, чтобы бот не «молчал»
    status = await m.answer("🔎 Смотрю ссылку…")
    if src and src["platform"] == "youtube" and not guest_user:   # гостю эфиры не режем, а с куками владельца не ходим
        _, yst = await _lookup(live.yt_resolve, url, (None, "timeout"))
        if yst in ("live", "upcoming"):
            await status.edit_text(live_msg)
            return None if over.get("test") else await start_live(m, bot, src)
    job = {"type": "new", "src": "url", "url": url, "label": url[:40], "over": over, "uid": uid}
    best = await _lookup(best_quality_guest if guest_user else best_quality, url, 0)
    if best and best < 700:   # проверка ДО скачивания: не тратим время на мыльный исходник
        key = uuid.uuid4().hex[:10]
        PENDING_LOWQ[key] = job
        _save_lowq()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬇️ Всё равно качать", callback_data=f"lowq:go:{key}")],
            [InlineKeyboardButton(text="🔎 Поищу другую ссылку", callback_data=f"lowq:no:{key}")]])
        return await status.edit_text(f"⚠️ По этой ссылке максимум {best}p — клипы выйдут мягкими.\n"
                                      "Лучше найди версию 720p/1080p или пришли фильм файлом (📎 → «Файл»).",
                                      reply_markup=kb)
    await enqueue(m, job, status=status)


LOOKUP_TIMEOUT = 45   # с: проверка ссылки (эфир ли, какое качество) не должна держать ответ дольше


async def _lookup(fn, url: str, default):
    """yt-dlp иногда долго ждёт YouTube (проверка «не бот ли», медленная сеть). Не ждём дольше
    LOOKUP_TIMEOUT: без ответа считаем, что проверка не удалась, и режем как обычное видео."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(fn, url), LOOKUP_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("%s: нет ответа за %d с — пропускаю проверку (%s)", fn.__name__, LOOKUP_TIMEOUT, url[:80])
        return default


LOWQ_FILE = cfg.DATA_DIR / "pending_lowq.json"


def _load_lowq() -> dict[str, dict]:
    try:
        return json.loads(LOWQ_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_lowq():
    """На диск: кнопки «качать / другую ссылку» работают и после перезапуска бота. Храним последние 50."""
    try:
        while len(PENDING_LOWQ) > 50:
            PENDING_LOWQ.pop(next(iter(PENDING_LOWQ)))
        LOWQ_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOWQ_FILE.write_text(json.dumps(PENDING_LOWQ, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("pending lowq save failed: %s", e)


PENDING_LOWQ: dict[str, dict] = _load_lowq()   # ссылки, ждущие ответа «качать в низком качестве?»


def best_quality(url: str, for_guest: bool = False) -> int:
    """Лучшее качество по ссылке в «p», как пишет YouTube (широкий 1280×536 — это 720p). 0 — не узнали.
    for_guest — ссылка гостя: без куков владельца и без «общего» загрузчика."""
    try:
        from yt_dlp import YoutubeDL
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True,
                "socket_timeout": 15}
        if for_guest:
            opts.update(guest.YTDL_GUEST_OPTS)
        elif cfg.YTDLP_COOKIES and Path(cfg.YTDLP_COOKIES).exists():
            opts["cookiefile"] = cfg.YTDLP_COOKIES
        with YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False) or {}
        best = 0
        for f in info.get("formats") or [info]:
            w, h = f.get("width") or 0, f.get("height") or 0
            if not h or f.get("vcodec") == "none":
                continue
            best = max(best, int(max(min(w or h, h), max(w, h) * 9 / 16)))
        return min(best, 1080)
    except Exception as e:   # не смогли проверить — не мешаем, качаем как обычно
        log.info("quality check skipped: %s", e)
        return 0


def best_quality_guest(url: str) -> int:
    return best_quality(url, for_guest=True)


@router.callback_query(F.data.startswith("lowq:"))
async def on_lowq(cq: CallbackQuery):
    _, act, key = cq.data.split(":", 2)
    job = PENDING_LOWQ.pop(key, None)
    _save_lowq()
    await cq.answer()
    try:
        await cq.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not job:
        return await cq.message.answer("Эта ссылка уже не ждёт ответа — пришли её снова.")
    if act == "go":
        job["lowq_ok"] = True   # уже предупредили и согласились — после анализа не повторяем
        await enqueue(cq.message, job, uid=cq.from_user.id)
    else:
        await cq.message.answer("Ок, жду другую ссылку или файл.")


@router.message(F.text)
async def other(m: Message):
    t = m.text or ""
    log.info("текст без команды: %r… (%d симв.)", t[:8], len(t))
    await m.answer("Пришли видеофайл или ссылку на видео. /help — подсказка, /settings — настройки.")


# ---------- Кнопки после анализа / монтажа ----------

def pick_kb(sid: str) -> InlineKeyboardMarkup:
    s = SESSIONS[sid]
    btns = [InlineKeyboardButton(text=("✅ " if i in s["sel"] else "⬜ ") + str(i + 1),
                                 callback_data=f"sel:{sid}:{i}") for i in range(len(s["clips"]))]
    rows = [btns[i:i + 5] for i in range(0, len(btns), 5)]
    rows.append([InlineKeyboardButton(text=f"🎬 Монтировать ({len(s['sel'])})", callback_data=f"go:{sid}"),
                 InlineKeyboardButton(text="❌ Отмена", callback_data=f"end:{sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def after_kb(sid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Ещё 3 клипа", callback_data=f"more:{sid}"),
         InlineKeyboardButton(text="🏆 Топ-5 нарезка", callback_data=f"top:{sid}")],
        [InlineKeyboardButton(text="✅ Закончить с этим видео", callback_data=f"end:{sid}")],
    ])


async def _session_or_warn(c: CallbackQuery, sid: str):
    s = SESSIONS.get(sid)
    if not s:
        await c.answer("Это видео уже удалено с сервера — пришли его снова.", show_alert=True)
    return s


@router.callback_query(F.data.startswith("sel:"))
async def on_sel(c: CallbackQuery):
    _, sid, i = c.data.split(":")
    s = await _session_or_warn(c, sid)
    if not s:
        return
    i = int(i)
    s["sel"] ^= {i}
    try:
        await c.message.edit_reply_markup(reply_markup=pick_kb(sid))
    except TelegramBadRequest:
        pass
    await c.answer()


@router.callback_query(F.data.startswith(("go:", "more:", "top:")))
async def on_go(c: CallbackQuery):
    kind, sid = c.data.split(":")
    s = await _session_or_warn(c, sid)
    if not s:
        return
    if kind == "go" and not s["sel"]:
        return await c.answer("Отметь хотя бы один момент", show_alert=True)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    labels = {"go": "монтаж выбранных", "more": "ещё 3 клипа", "top": "топ-5 нарезка"}
    status = await c.message.answer(f"📥 {labels[kind].capitalize()} — "
                                    + ("в очереди." if STATE["busy"] or queue.qsize() else "начинаю…"))
    await queue.put({"type": kind, "sid": sid, "chat_id": c.message.chat.id, "uid": c.from_user.id,
                     "status_id": status.message_id, "label": labels[kind]})
    await c.answer()


@router.callback_query(F.data.startswith("end:"))
async def on_end(c: CallbackQuery):
    sid = c.data.split(":")[1]
    drop_session(sid)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await c.answer("Готово, файлы удалены")


# ---------- Сессии (видео, оставленное для «ещё» и выбора) ----------

def drop_session(sid: str):
    s = SESSIONS.pop(sid, None)
    if s:
        shutil.rmtree(s["workdir"], ignore_errors=True)
        if s.get("local_src"):
            Path(s["local_src"]).unlink(missing_ok=True)


def keep_session(s: dict) -> str:
    # держим не больше 2 видео, чтобы не забить диск
    while len(SESSIONS) >= 2:
        drop_session(min(SESSIONS, key=lambda k: SESSIONS[k]["ts"]))
    sid = uuid.uuid4().hex[:8]
    s["ts"] = time.time()
    SESSIONS[sid] = s
    return sid


def sweep_jobs(max_age: float = 3 * 3600):
    """Папки задач, которые не принадлежат живой сессии или задаче (остались после перезапуска/ошибки),
    старше max_age — удаляем: в них исходники фильмов по гигабайту."""
    root = cfg.DATA_DIR / "jobs"
    if not root.is_dir():
        return
    live = {str(Path(s["workdir"]).resolve()) for s in SESSIONS.values() if s.get("workdir")}
    live |= set(ACTIVE_WORKDIRS) | saved_workdirs()
    live |= {str(Path(j["workdir"]).resolve()) for j in [*queue._queue, STATE.get("job") or {}] if j.get("workdir")}
    for d in root.iterdir():
        try:
            if d.is_dir() and str(d.resolve()) not in live and time.time() - d.stat().st_mtime > max_age:
                shutil.rmtree(d, ignore_errors=True)
                log.info("удалил старую папку задачи %s", d.name)
        except Exception as e:
            log.warning("sweep %s: %s", d, e)


ACTIVE_WORKDIRS: set = set()   # папки задач, которые прямо сейчас в работе


def cache_cleanup():
    """Чистка кэша исходников, когда мало места: как у janitor, исходники открытых видео («ещё 3», «топ-5») не трогаем."""
    keep = {str(Path(s["src"]).parent.resolve()) for s in list(SESSIONS.values()) if s.get("src")}
    srccache.cleanup(keep)


def drop_old_sessions(max_age: float = 3 * 3600):
    """Видео, оставленные для «ещё» и выбора, старше max_age. Пока идёт монтаж (сезон — это часы), срок не идёт."""
    now = time.time()
    for sid, s in list(SESSIONS.items()):
        if str(Path(s["workdir"]).resolve()) in ACTIVE_WORKDIRS:
            s["ts"] = now
        elif now - s["ts"] > max_age:
            drop_session(sid)


async def janitor():
    while True:
        await asyncio.sleep(600)
        drop_old_sessions()
        sweep_jobs()
        try:   # исходники, которые нужны открытым видео («ещё 3», «топ-5»), не трогаем
            keep = {str(Path(s["src"]).parent.resolve()) for s in SESSIONS.values() if s.get("src")}
            await asyncio.to_thread(srccache.cleanup, keep)
        except Exception as e:
            log.warning("кэш исходников: %s", e)


# ---------- Автостоп RunPod ----------

def stop_pod():
    pod = os.getenv("RUNPOD_POD_ID")
    if not pod:
        return False, "это не RunPod (нет RUNPOD_POD_ID)"
    if shutil.which("runpodctl"):
        r = subprocess.run(["runpodctl", "stop", "pod", pod], capture_output=True, text=True)
        if r.returncode == 0:
            return True, ""
    key = os.getenv("RUNPOD_API_KEY")
    if key:
        import urllib.request
        q = json.dumps({"query": f'mutation {{ podStop(input: {{podId: "{pod}"}}) {{ id }} }}'})
        # ключ в заголовке, а не в адресе: адреса попадают в логи и ошибки
        req = urllib.request.Request("https://api.runpod.io/graphql", data=q.encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            return True, ""
        except Exception as e:
            return False, str(e)[:200]
    return False, "нет runpodctl и RUNPOD_API_KEY"


async def autostop(bot: Bot):
    while True:
        await asyncio.sleep(60)
        mins = get_global().get("autostop", 0)
        if not mins or STATE["busy"] or not queue.empty() or not os.getenv("RUNPOD_POD_ID"):
            continue
        if LIVE:  # идёт живой режим — сервер не выключаем
            STATE["last"], STATE["warned"] = time.time(), False
            continue
        idle = (time.time() - STATE["last"]) / 60
        users = list(cfg.ALLOWED_USERS)
        if idle >= mins - 2 and not STATE["warned"]:
            STATE["warned"] = True
            for u in users:
                try:
                    await bot.send_message(u, "⏳ Без дела уже долго — через 2 минуты выключу сервер, "
                                              "чтобы не тратить деньги. Напиши что угодно, чтобы продлить.")
                except Exception:
                    pass
        elif idle >= mins and STATE["warned"]:
            for u in users:
                try:
                    await bot.send_message(u, "⏸ Выключаю сервер. Включить: RunPod → Start "
                                              "(если GPU занята — выбери Migrate).")
                except Exception:
                    pass
            ok, msg = await asyncio.to_thread(stop_pod)
            if not ok:
                log.warning("autostop failed: %s", msg)
                STATE["last"] = time.time()


# ---------- Обработка ----------

# Медленные сайты (VK и т.п.) иногда «замирают» посреди скачивания: ждём дольше, повторяем с паузой
# и докачиваем недокачанный .part, а не начинаем заново.
YTDL_NET = {
    "socket_timeout": 30,            # было 20 по умолчанию: VK бывает молчит дольше
    "retries": 10, "fragment_retries": 10, "extractor_retries": 3,
    "retry_sleep_functions": {"http": lambda n: min(2 ** n, 20), "fragment": lambda n: min(2 ** n, 20),
                              "extractor": lambda n: 3},
    "continuedl": True,
}
YTDL_ATTEMPTS = 3   # сверх повторов yt-dlp — ещё попытки целиком (каждая продолжает с того же места)
CHUNKED_HOSTS = ("vk.com", "vkvideo.ru", "vk.ru", "vkuser.net", "ok.ru", "rutube.ru")
NET_FAIL = ("timed out", "timeout", "connection reset", "connection aborted", "remotedisconnected",
            "incompleteread", "connection broken", "temporary failure in name resolution",
            "max retries exceeded", "giving up after")


def _net_fail(e: BaseException) -> bool:
    low = str(e).lower()
    return any(k in low for k in NET_FAIL)


def _host(url: str) -> str:
    from urllib.parse import urlparse
    return (urlparse(url).hostname or "").lower().removeprefix("www.").removeprefix("m.")


def ytdl(url: str, outdir: Path, progress=None, for_guest: bool = False) -> Path:
    """for_guest — ссылка гостя: качаем без куков владельца и без «общего» загрузчика."""
    url = fix_url(url)
    from yt_dlp import YoutubeDL

    stopped = {"v": False}

    def hook(d):
        if not progress or d.get("status") != "downloading":
            return
        # для HLS yt-dlp отдаёт размер оценкой (float) — приводим к целым
        done = int(d.get("downloaded_bytes") or 0)
        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        try:
            if total:
                progress(f"⬇️ Скачиваю видео… {done * 100 // total}% ({done >> 20} из {total >> 20} МБ)")
            else:
                progress(f"⬇️ Скачиваю видео… {done >> 20} МБ")
        except pipeline.Cancelled:
            stopped["v"] = True
            raise

    opts = {
        "outtmpl": str(outdir / "source.%(ext)s"),
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        # H.264 вместо AV1/VP9: на процессоре без видеокарты декодируется в разы быстрее (анализ и монтаж)
        # при равных: 60 кадр/с лучше 30 (для игр в профиле «Максимум» клипы выходят в 60)
        "format_sort": ["vcodec:h264", "res:1080", "fps", "acodec:m4a"],
        "merge_output_format": "mp4", "noplaylist": True, "quiet": True, "no_warnings": True,
        "progress_hooks": [hook],
        **YTDL_NET,
    }
    host = _host(url)
    if any(host == h or host.endswith("." + h) for h in CHUNKED_HOSTS):
        # качаем кусками по 10 МБ: если сервер замер, заново запрашивается только этот кусок
        opts["http_chunk_size"] = 10 << 20
    if for_guest:
        opts.update(guest.YTDL_GUEST_OPTS)
    elif cfg.YTDLP_COOKIES and Path(cfg.YTDLP_COOKIES).exists():
        opts["cookiefile"] = cfg.YTDLP_COOKIES
    try:
        with YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
            if info and (info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming")):
                # иначе yt-dlp будет «скачивать» стрим часами, пока он не закончится
                raise RuntimeError("Это прямой эфир, а не готовое видео. " + (
                    "Пришли ссылку на запись или файл." if for_guest else
                    "Включи живой режим: /live и эту ссылку (или ник канала) — клипы пойдут по ходу стрима."))
            if info:   # хватит ли места на диске — до скачивания, пока ничего не занято
                fmts = info.get("requested_formats") or [info]
                size = sum(int(f.get("filesize") or f.get("filesize_approx") or 0) for f in fmts)
                disk.ensure(outdir, size, cleanup=cache_cleanup)
            if progress:
                progress("⬇️ Скачиваю видео… 0%")
            if info and info.get("title"):   # по названию ИИ узнаёт фильм для подписи нарезки
                (outdir / "title.txt").write_text(str(info["title"])[:200], encoding="utf-8")
            if info:   # чей это ролик/стрим — кампания стримера ставится только на его клипы
                owner = " ".join(str(info.get(k) or "") for k in ("uploader", "channel", "uploader_id", "channel_id"))
                (outdir / "owner.txt").write_text((owner + " " + url)[:400], encoding="utf-8")
            for attempt in range(1, YTDL_ATTEMPTS + 1):
                try:
                    y.process_ie_result(info, download=True)
                    break
                except pipeline.Cancelled:
                    raise
                except Exception as e:
                    if stopped["v"] or not _net_fail(e) or attempt == YTDL_ATTEMPTS:
                        raise
                    log.warning("ytdl: сеть оборвалась (%s), попытка %d из %d", e, attempt, YTDL_ATTEMPTS)
                    if progress:   # заодно сторож видит, что задача жива
                        progress(f"⬇️ Сайт отвечает медленно — докачиваю, попытка {attempt + 1} из {YTDL_ATTEMPTS}…")
                    time.sleep(10 * attempt)
    except pipeline.Cancelled:
        raise
    except Exception as e:
        if stopped["v"]:
            raise pipeline.Cancelled() from None
        if "not a bot" in str(e) or "Sign in" in str(e):
            raise RuntimeError("YouTube не даёт скачать с сервера (просит вход). "
                               "Скачай видео на телефон и пришли сюда файлом — до 2 ГБ.") from None
        if _net_fail(e):
            log.warning("ytdl network failure: %s", e)
            raise RuntimeError(f"Сайт {host or 'с видео'} слишком долго не отдаёт видео, {YTDL_ATTEMPTS} попытки "
                               "не помогли. Попробуй позже или пришли видео файлом (до 2 ГБ).") from None
        raise
    files = sorted((f for f in outdir.glob("source.*") if f.suffix not in (".part", ".ytdl", ".temp")),
                   key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("Не удалось скачать видео по ссылке")
    return files[0]


def src_key(url: str) -> str:
    """Ключ исходника в кэше: у YouTube — id ролика (youtu.be, watch?v=, &t=… — одно видео), иначе сама ссылка."""
    url = fix_url(url).strip()
    m = live._YT_VID.search(url)
    return srccache.key_for("yt", m.group(1)) if m else srccache.key_for("url", url)


def whole(ck: str, src: Path):
    """Скачанный файл открывается как видео? Битый не оставляем в кэше — иначе повтор взял бы его же."""
    try:
        ok = pipeline.media.probe(src)["duration"] > 0
    except Exception as e:
        log.warning("скачанный файл не открылся: %s", e)
        ok = False
    if not ok:
        shutil.rmtree(srccache.dir_for(ck), ignore_errors=True)
        raise RuntimeError("Видео скачалось с ошибкой, файл не открывается. Нажми «Попробовать ещё раз» — скачаю заново.")


async def _fetch_url(job: dict, workdir: Path, progress, set_status, cache_keys: list) -> Path:
    """Скачать по ссылке — или взять уже скачанное из кэша (перерезка, та же ссылка ещё раз)."""
    if not srccache.on() or is_guest(job.get("uid")):   # гость: без кэша владельца и без его куков
        return await asyncio.to_thread(ytdl, job["url"], workdir, progress, is_guest(job.get("uid")))
    ck = src_key(job["url"])
    srccache.IN_USE.add(ck)
    cache_keys.append(ck)
    src = srccache.lookup(ck)
    if src:
        await set_status("♻️ Это видео уже скачано на ПК — режу без повторной загрузки.", force=True)
        return src
    src = await asyncio.to_thread(ytdl, job["url"], srccache.dir_for(ck), progress)
    await asyncio.to_thread(whole, ck, src)
    srccache.mark_done(ck, src, {"url": job["url"]})
    return src


def fmt_hms(t: float) -> str:
    t = int(max(0, t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def fmt(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


TAGS = {"mlbb": "#mlbb #mobilelegends #shorts", "pubg": "#pubgmobile #pubg #shorts",
        "movie": "#фильм #кино #shorts", "auto": "#shorts"}
TYPE_ICON = {"kill": "🔥 Килл-момент", "tip": "💡 Совет", "funny": "😂 Смешной момент"}


PUBTEXT: dict[str, dict] = {}   # текст публикации клипа: один вызов ИИ и для подписи в Telegram, и для YouTube


def pub_text(r: dict, st: dict, segments, lang) -> dict:
    key = str(r.get("path"))
    if key not in PUBTEXT:
        if len(PUBTEXT) > 50:
            PUBTEXT.clear()
        lang = st.get("subs") if st.get("subs") in ai.LANG_NAMES else (lang if lang in ai.LANG_NAMES else "ru")
        game = r.get("content") in pipeline.GAMES   # кампания стримера — только для игровых клипов
        ai.down(reset=True)
        PUBTEXT[key] = ai.publish_text(r, segments, r.get("content", "auto"), lang,
                                       st.get("camp_tags", "") if game else "")
        if cfg.LLM_ON and ai.down():   # название и описание — заглушки: просим проверить
            PUBTEXT[key] = {**PUBTEXT[key], "lost": True}
    return PUBTEXT[key]


def guest_settings(st: dict) -> dict:
    """Гость режет со своими настройками (/settings гостя хранятся под его ID), но без кампаний
    владельца и без ника владельца из .env (WATERMARK) — только свой /watermark."""
    return {**st, "_camps": {}, "camp_id": "", "camp_label": "", "camp_tags": "", "camp_min": 0, "camp_req": {},
            "_guest": True}


def caption_for(r: dict, st: dict, segments, lang) -> str:
    kind = TYPE_ICON.get(r.get("type", ""), "") if r.get("content") in pipeline.GAMES else ""
    r = {**r, "title": (r.get("title") or "").replace("*", "")}
    head = (f"<b>{html.escape(r['title'] or r.get('text') or 'Клип ' + str(r['index']))}</b>\n"
            + (f"{kind}\n" if kind else "")
            + (f"⏱ {fmt(r['start'])}–{fmt(r['end'])} из оригинала\n" if not r.get("text") else ""))
    if st.get("pubtext") != "on":
        return head + "\n" + ((st.get("camp_tags", "") if r.get("content") in pipeline.GAMES else "") + " " + TAGS.get(r.get("content", "auto"), "#shorts")).strip()
    game = r.get("content") in pipeline.GAMES
    p = dict(pub_text(r, st, segments, lang))
    if game and st.get("camp_id"):
        p["title"], p["desc"] = camp_dress(p["title"], p["desc"], st)
        p["tags"] = ai.fit_tags(p.get("tags", ""), st.get("camp_tags", ""))
    if p.get("lost"):
        head += "⚠️ ИИ не отвечал — проверь название\n"
    body = (f"\n📋 <b>Для публикации</b> (нажми, чтобы скопировать)\nНазвание:\n"
            f"<code>{html.escape(p['title'])}</code>\nОписание:\n"
            f"<code>{html.escape(p['desc'])}\n\n{html.escape(p['tags'])}</code>\n"
            f"{html.escape(ai.pack_check(p, r.get('cover_text', '') if r.get('content') == 'movie' else ''))}")
    camp = get_camps(st["_uid"]).get(st.get("camp_id", "")) if game and st.get("_uid") and st.get("camp_id") else None
    if camp:
        body += (f"\n\n💰 {html.escape(camp['name'])}: просмотры в течение {html.escape(camp.get('window') or '—')}, "
                 f"выплаты — {html.escape(camp.get('contact') or '—')}")
    return (head + body)[:1024]


def short_caption(cid: str, r: dict) -> str:
    """Подпись клипа в две строки: название, длина и канал. Простыня текста — по кнопке «📋 Детали»."""
    try:
        meta = json.loads((OUTBOX / f"{cid}.json").read_text())
    except (OSError, ValueError):
        meta = {}
    title = re.sub(r"\s*#\S+", "", meta.get("title") or r.get("title") or r.get("text") or "Клип").strip()
    dur = int(round(float(r.get("dur") or (r["end"] - r["start"]))))
    ch = meta.get("chan") or yt_chan(cid)
    who = f" · {meta['camp']}" if meta.get("camp") else ""
    return (f"<b>{html.escape(title[:90])}</b>\n⏱ {dur} с · {CHAN_ICON[ch][:1]} {html.escape(chan_name(ch))}"
            f"{html.escape(who)}" + ("\n⚠️ ИИ не отвечал — проверь название" if meta.get("ai_lost") else ""))[:1024]


async def send_details(bot: Bot, chat: int, cid: str):
    """Кнопка «📋 Детали»: название и описание (нажми — скопируется) + обложка."""
    mf = OUTBOX / f"{cid}.json"
    if not mf.exists():
        await bot.send_message(chat, "Клип уже вышел или удалён — деталей больше нет.")
        return
    meta = json.loads(mf.read_text())
    text = (f"📋 <b>Для публикации</b> (нажми, чтобы скопировать)\nНазвание:\n"
            f"<code>{html.escape(meta.get('title', ''))}</code>\nОписание:\n"
            f"<code>{html.escape(meta.get('desc', ''))}</code>")
    jpg = OUTBOX / f"{cid}.jpg"
    if jpg.exists() and len(text) <= 1024:
        try:
            await bot.send_photo(chat, FSInputFile(jpg), caption=text)
            return
        except Exception as e:
            log.warning("детали с обложкой: %s", e)
    await bot.send_message(chat, text[:4000])


def take_owner_first(job: dict) -> dict:
    """Видео гостя ждёт, пока в очереди есть задачи владельца: ПК один, владелец — первым.
    Гостевое видео остаётся первым среди ждущих; счётчики очереди не меняются (одно взяли — одно вернули)."""
    if not is_guest(job.get("uid")):
        return job
    dq = queue._queue
    own = next((j for j in dq if not is_guest(j.get("uid"))), None)
    if own is None:
        return job
    dq.remove(own)
    dq.appendleft(job)
    return own


async def send_test_clip(bot: Bot, chat: int, r: dict, st: dict, A: dict, job: dict):
    """🧪 Клип пробы: файл, обложка и отчёт с замерами. Ни YouTube, ни подборки, ни истории, ни проверки дублей."""
    if r["path"].stat().st_size > UPLOAD_LIMIT:
        mb = UPLOAD_LIMIT // 1024 // 1024
        await bot.send_message(chat, f"🧪 Клип {r['index']} вышел больше {mb} МБ — Telegram не даст его отправить.")
        return
    preset = (job.get("over") or {}).get("content") or r.get("content") or "auto"
    m = loud = None
    try:
        m = await asyncio.to_thread(testrun.measure, r["path"], r.get("speech") or [], r.get("body_end"))
        loud = await asyncio.to_thread(testrun.lufs, r["path"])
    except Exception as e:
        log.warning("замер пробы не вышел: %s", e)
    title = html.escape((r.get("title") or "").replace("*", "") or f"Клип {r['index']}")
    await bot.send_video(chat, FSInputFile(r["path"]), caption=f"🧪 <b>Тест</b> · {title}"[:1024],
                         width=r.get("w", 1080), height=r.get("h", 1920),
                         duration=int(r.get("dur") or (r["end"] - r["start"])), supports_streaming=True,
                         request_timeout=600)
    if r.get("cover") and Path(r["cover"]).exists():
        try:
            await bot.send_photo(chat, FSInputFile(r["cover"]), caption="🖼 Обложка (тест)")
        except Exception as e:
            log.warning("обложка пробы не ушла: %s", e)
    await bot.send_message(chat, testrun.report_text(r, m, preset, time.time() - (job.get("_t0") or time.time()), loud))


async def wait_selftest(bot: Bot, job: dict) -> bool:
    """Видео пришло во время самопроверки: ждём её конца, а не режем параллельно.
    False — пока ждали, видео отменили."""
    STATE.update(busy=True, cancel=False, job=job, stage="жду конца самопроверки", stage_t=time.time())
    jobs_sync()
    try:
        await bot.edit_message_text("⏳ Идёт самопроверка бота (3–6 мин) — начну это видео сразу после неё.",
                                    chat_id=job["chat_id"], message_id=job["status_id"])
    except Exception:
        pass
    while SELFTEST["on"]:
        if STATE.get("cancel"):
            # самопроверка ещё идёт — бот остаётся занятым, её finally сам освободит
            STATE.update(busy=True, cancel=False, job=None, stage="")
            if job.get("live_key"):   # отменённый клип эфира: его файлы больше не нужны
                shutil.rmtree(job.get("workdir", ""), ignore_errors=True)
            jobs_sync()
            try:
                await bot.edit_message_text("🛑 Отменено.", chat_id=job["chat_id"], message_id=job["status_id"])
            except Exception:
                pass
            return False
        await asyncio.sleep(2)
    return True


async def worker_forever(bot: Bot):
    """Нарезка не должна встать навсегда из-за одной неожиданной ошибки."""
    while True:
        try:
            await worker(bot)
        except Exception:
            log.exception("worker упал — запускаю снова")
            await asyncio.sleep(5)


async def worker(bot: Bot):
    loop = asyncio.get_running_loop()
    while True:
        job = take_owner_first(await queue.get())
        if SELFTEST["on"] and not await wait_selftest(bot, job):
            queue.task_done()
            continue
        job["_t0"] = time.time()
        STATE.update(busy=True, cancel=False, job=job, stage_t=time.time())
        jobs_sync()
        chat, sid_msg = job["chat_id"], job.get("status_id")
        last = {"t": 0.0, "text": ""}
        notes: list[str] = []   # заметки по этому видео: строками под ходом работы, а не отдельными сообщениями
        session_kept = False
        workdir = local_src = None
        cache_keys: list[str] = []   # исходники из кэша, которые эта задача держит

        async def set_status(text: str, force=False, kb=None):
            if text != STATE.get("stage"):
                STATE["stage_t"] = time.time()
            STATE["stage"] = text
            full = "\n\n".join([text, *notes])
            text = full if len(full) <= 4000 else text
            if text == last["text"] or (not force and time.time() - last["t"] < 3):
                return
            last.update(t=time.time(), text=text)
            try:
                await bot.edit_message_text(text, chat_id=chat, message_id=sid_msg, reply_markup=kb)
            except TelegramBadRequest:
                pass
            except TelegramForbiddenError:   # бота заблокировали — клипы отправить некому
                log.warning("чат %s закрыл доступ боту — останавливаю его видео", chat)
                if STATE.get("job") is job:
                    STATE["cancel"] = True
            except Exception as e:   # нет связи: строка хода работы не должна ронять нарезку
                log.warning("ход работы не показан: %s", e)

        async def note(text: str):
            notes.append(text)
            await set_status(STATE.get("stage") or "🔄 Работаю…", force=True)

        def progress(text: str):
            if STATE["cancel"]:
                raise pipeline.Cancelled()
            STATE["stage_t"] = time.time()   # поток жив и сообщает о себе — это не зависание
            asyncio.run_coroutine_threadsafe(set_status(text), loop)

        def cancelled():
            return STATE["cancel"]

        async def send_clip(r, st, A):
            if r["path"].stat().st_size > UPLOAD_LIMIT:
                await bot.send_message(chat, f"Клип {r['index']} слишком большой для отправки.")
                return
            if st.get("_test"):
                return await send_test_clip(bot, chat, r, st, A, job)
            st = pipeline._with_detected(st, A)   # кампания только на клипах своего стримера
            rep = (job.get("over") or {}).get("_replace")
            if rep and not job.get("_replaced"):   # перерезка: старый клип — не повтор, его место займёт новый
                job["_replaced"] = True
                jobs_sync()
                await asyncio.to_thread(forget_old, rep)
            cap = await asyncio.to_thread(caption_for, r, st, A["segments"], A["lang"])
            pp = passport(r)
            if pp and len(cap) + len(pp) + 1 <= 1024:
                cap += "\n" + pp
            guest_clip = is_guest(st.get("_uid"))   # гостю — только файл, на каналы владельца ничего
            yt = None if guest_clip else await asyncio.to_thread(yt_prepare, r, A, st)
            if yt and job.get("swap"):
                kept = swap_clip(job, yt["id"], r)
                job["_replaced"] = job["ready"] = True   # клип уже заменён — после перезапуска не повторяем
                jobs_sync()
                if not kept:
                    await bot.send_message(chat, "Пока я перерезал клип, старый вариант уже вышел. Второй ролик "
                                                 "того же момента не выкладываю.", disable_notification=True)
                    return
            if rep and (rep.get("vid") or rep.get("skip")) and job.get("_replaced") is True:
                job["_replaced"] = "done"
                if yt:   # старый ролик удалим, когда новый выйдет на YouTube (ui.publish), не раньше
                    mf = OUTBOX / f"{yt['id']}.json"
                    meta = store.read_json(mf, {}) or {}
                    if rep.get("vid"):
                        meta["replace"] = rep
                    if rep.get("skip"):
                        meta["skip"] = rep["skip"]
                    mf.write_text(json.dumps(meta, ensure_ascii=False))
                elif rep.get("vid"):
                    await bot.send_message(chat, "ℹ️ Публикация выключена — старый ролик на канале не трогаю. "
                                                 f"Удалить вручную: https://youtube.com/shorts/{rep['vid']}")
            kb = None
            if yt and (yt["mode"] == "button" or yt["block"]):
                kb = yt_kb(yt["id"], yt["adult"])
            elif not guest_clip and not st.get("_src_name"):   # эфиры не перерезаем: там кусок, а не видео
                kb = recut_only_kb(A, r.get("title") or r.get("text") or "", clip_key(r, A, st))
            if yt:
                # один клип — одно сообщение: название и 1 строка, остальное (описание, теги, обложка) — «📋 Детали»
                cap = short_caption(yt["id"], r)
                if not (kb and any(b.callback_data == f"ui:det:{yt['id']}" for row in kb.inline_keyboard for b in row)):
                    rows = (kb.inline_keyboard if kb else []) + [details_row(yt["id"])]
                    kb = InlineKeyboardMarkup(inline_keyboard=rows)
                if yt["block"]:   # short_caption короткая — строка влезает всегда
                    cap += ("\n🔞 Похоже на откровенный контент (" + html.escape(", ".join(yt["reasons"])[:200])
                            + "). Сам публиковать не стал — реши кнопкой ниже.")
            dup = ("\n♻️ Уже выложен на YouTube, второй раз не загружаю: " + html.escape(r["yt_dup"])
                   if r.get("yt_dup") else "")
            if len(cap) + len(dup) <= 1024:   # длиннее Telegram не примет, и упала бы вся нарезка
                cap, dup = cap + dup, ""
            if yt and (yt["mode"] == "button" or yt["block"]) and cards.for_chat(chat):
                cards.new_clip(chat)   # клип ждёт решения: одно сообщение на всех, а не видео за видео
            else:
                await bot.send_video(chat, FSInputFile(r["path"]), caption=cap, width=r.get("w", 1080),
                                     height=r.get("h", 1920),
                                     duration=int(r.get("dur") or (r["end"] - r["start"])), supports_streaming=True,
                                     request_timeout=600, reply_markup=kb)
            if dup:
                await bot.send_message(chat, dup.strip(), disable_web_page_preview=True)
            if not yt and r.get("cover") and Path(r["cover"]).exists():   # с публикацией обложка — в «Деталях»
                try:   # Telegram иногда не переваривает картинку — это не повод ронять всю нарезку
                    await bot.send_photo(chat, FSInputFile(r["cover"]), caption="🖼 Обложка к клипу")
                except Exception as e:
                    log.warning("обложка фото не ушла (%s) — шлю файлом", e)
                    try:
                        await bot.send_document(chat, FSInputFile(r["cover"]), caption="🖼 Обложка к клипу")
                    except Exception:
                        pass
            if job.get("type") == "new":   # после перезапуска этот клип уже не режем заново
                job.setdefault("sent", []).append([round(r["start"], 1), round(r["end"], 1)])
                job.setdefault("sent_spans", []).extend([round(a, 1), round(b, 1)] for a, b in
                                                        r.get("spans") or [(r["start"], r["end"])])
                job.setdefault("sent_len", []).append(round(float(r.get("dur") or r["end"] - r["start"]), 1))
                jobs_sync()
            if not guest_clip:   # гостевые клипы не попадают в недельную подборку владельца
                adult = yt["adult"] if yt else (await asyncio.to_thread(clip_safety, r, A))["adult"]
                camp = st.get("camp_id") if r.get("content") in pipeline.GAMES else ""
                await asyncio.to_thread(digest.archive, r, adult, camp or "", st.get("_uid") or 0)   # для подборки (/digest)
            if yt and not yt["block"] and yt["mode"] == "auto" and not job.get("swap"):   # без сообщения на каждый клип — расписание видно в 📋 Очередь
                await ui.pub_enqueue(bot, yt["id"], chat, silent=True)
            if job.get("type") == "live":   # клип отправлен и стоит в плане — после перезапуска его не режем
                job["ready"] = True
                jobs_sync()

        def on_clip_factory(st, A):
            def on_clip(r):
                asyncio.run_coroutine_threadsafe(send_clip(r, st, A), loop).result()
            return on_clip

        try:
            if job["type"] == "new":
                workdir = cfg.DATA_DIR / "jobs" / uuid.uuid4().hex[:10]
                workdir.mkdir(parents=True, exist_ok=True)
                ACTIVE_WORKDIRS.add(str(workdir.resolve()))
                if cfg.LLM_ON and _ask_owner(job) and not (job.get("over") or {}).get("no_ai_ok"):
                    await set_status("🤖 Проверяю, отвечает ли ИИ…", force=True)
                    alive = await asyncio.to_thread(ai.alive)
                    if cancelled():
                        raise pipeline.Cancelled()
                    if not alive:
                        key = _ask_save(job, "ai", ASK_AI_S)
                        await set_status(
                            "⚠️ Ни один ИИ сейчас не отвечает: кончился лимит или нет связи. Без него бот хуже выбирает "
                            "моменты и не пишет названия.\n\nЯ подожду: проверяю каждые полчаса и начну сам.",
                            force=True, kb=InlineKeyboardMarkup(inline_keyboard=[
                                [InlineKeyboardButton(text="⏳ Подождать", callback_data=f"ask:{key}:a:wait")],
                                [InlineKeyboardButton(text="✂️ Резать без ИИ", callback_data=f"ask:{key}:a:go")]]))
                        continue
                await set_status("⬇️ Скачиваю видео…", force=True)
                if job["src"] == "url":
                    src = await _fetch_url(job, workdir, progress, set_status, cache_keys)
                    ban = film_banned((src.parent / "title.txt").read_text(encoding="utf-8")
                                      if (src.parent / "title.txt").exists() else job["url"])
                    if ban:
                        raise RuntimeError(f"«{ban}» в списке /banfilm — на него была блокировка Content ID, "
                                           "не режу, чтобы не ловить новые заявки и страйк.")
                    try:   # в 📋 Очереди — название видео, а не ссылка
                        job["label"] = (src.parent / "title.txt").read_text(encoding="utf-8").strip()[:60] or job["label"]
                        jobs_sync()
                    except OSError:
                        pass
                else:
                    ban = film_banned(job.get("file_name", ""))   # фильм файлом — тот же запрет, что и по ссылке
                    if ban:
                        raise RuntimeError(f"«{ban}» в списке /banfilm — на него была блокировка Content ID, "
                                           "не режу, чтобы не ловить новые заявки и страйк.")
                    tg_file = await bot.get_file(job["file_id"])
                    fsize = int(tg_file.file_size or 0)
                    if LOCAL and os.path.isabs(tg_file.file_path) and os.path.exists(tg_file.file_path):
                        # файл уже на диске сервера — место нужно только под монтаж и клипы
                        await asyncio.to_thread(disk.ensure, cfg.DATA_DIR, fsize, cache_cleanup, factor=disk.FACTOR_HAVE)
                        src = local_src = Path(tg_file.file_path)  # файл уже на диске сервера
                    elif srccache.on():
                        ck = srccache.key_for("tg", job["file_id"])
                        srccache.IN_USE.add(ck)
                        cache_keys.append(ck)
                        src = srccache.lookup(ck)
                        if src:
                            await set_status("♻️ Этот файл уже есть на ПК — режу без повторной загрузки.", force=True)
                            await asyncio.to_thread(disk.ensure, cfg.DATA_DIR, fsize, cache_cleanup,
                                                    factor=disk.FACTOR_HAVE)
                        else:
                            await asyncio.to_thread(disk.ensure, cfg.DATA_DIR, fsize, cache_cleanup)   # до скачивания
                            src = srccache.dir_for(ck) / "source.mp4"
                            await bot.download_file(tg_file.file_path, destination=src)
                            await asyncio.to_thread(whole, ck, src)
                            srccache.mark_done(ck, src, {"tg": job["file_id"], "name": job.get("file_name", "")})
                    else:
                        await asyncio.to_thread(disk.ensure, cfg.DATA_DIR, fsize, cache_cleanup)   # до скачивания
                        src = workdir / "source.mp4"
                        await bot.download_file(tg_file.file_path, destination=src)
                st = {**get_settings(job["uid"]), **job.get("over", {}), "_uid": job["uid"],
                      "_camps": {} if is_guest(job["uid"]) else get_camps(job["uid"]),   # кампания — по стримеру видео
                      "_src_file": job.get("file_name", "")}   # имя файла — подсказка «это MLBB/PUBG»
                if is_guest(job["uid"]):
                    st = guest_settings(st)
                test = bool((job.get("over") or {}).get("test"))
                if test:   # 🧪 проба: монтаж как обычно, но без кампаний, выкладки и истории
                    st = testrun.sanitize(st, clips_given="clips" in (job.get("over") or {}))
                if st.get("review") == "on" and not cfg.LLM_ON:
                    await note("⚠️ Для «Обзора» нужен ключ Claude API. Режу без комментариев.")
                per_hour = 0 if test or is_guest(job["uid"]) or st.get("ranges") or st.get("pick", "best") != "best" \
                    or st.get("content") != "movie" else int(st.get("per_hour") or 0)
                if per_hour:
                    if (await asyncio.to_thread(pipeline.media.probe, src))["duration"] < season.MIN_DUR:
                        st["clips"], per_hour = per_hour, 0   # одна серия — обычная нарезка
                    elif not st.get("hero") and not job.get("sent"):
                        if await _ask_hero(bot, chat, job, src, workdir, progress):
                            await set_status("🦸 Жду, кого выберешь: фото с кнопками — ниже. "
                                             "Пока режу другие видео.", force=True)
                            continue
                        await note("🦸 Главных героев по лицам не нашёл — беру лучшие сцены всего сезона.")
                A = await asyncio.to_thread(pipeline.analyze, src, st, progress)
                A["src_path"] = str(src)
                A["src_url"] = job.get("url", "")   # для кнопки «🔁 Перерезать» под клипом
                if job["src"] != "url":   # файл из Telegram тоже можно перерезать
                    A["src_tg"], A["src_name"] = job.get("file_id", ""), job.get("file_name", "")
                if cancelled():
                    raise pipeline.Cancelled()
                if _ask_owner(job) and pipeline.needs_camp(st, A):
                    who = A.get("src_owner") or A.get("src_title") or job.get("label", "")
                    key = _ask_save(job, "camp", ASK_CAMP_S, who)
                    await set_status(f"👀 Чей это стрим? <b>{html.escape(who[:80])}</b>\nОт этого зависят ник на видео и теги "
                                     "кампании. Не ответишь за 10 минут — нарежу без стримера.",
                                     force=True, kb=ask_camp_kb(key, job["uid"]))
                    continue
                # «качество» как у YouTube: широкий фильм 1280×536 — это 720p, а не 536p
                vw, vh = A["info"]["w"], A["info"]["h"]
                low = int(max(min(vw, vh), max(vw, vh) * 9 / 16))
                if low < 700 and not job.get("lowq_ok"):
                    await note(f"⚠️ Исходник всего {low}p — клипы будут мягкими. "
                               "Если есть версия 720p/1080p, лучше пришли её.")
                if not test and A.get("film_guess") and pipeline._with_detected(st, A).get("content") == "movie":
                    await _film_guess_msg(bot, chat, src, A, note)
                mode = st.get("kino_rights", "smart")
                if (not test and mode != "off" and not is_guest(job["uid"]) and not job.get("sent")
                        and pipeline._with_detected(st, A).get("content") == "movie"):
                    title = A.get("src_title") or pipeline.film_name(A) or job.get("file_name") or job.get("label", "")
                    v = await asyncio.to_thread(rights.check, title)
                    if v["level"] in ("high", "medium"):
                        job["film_risk"] = v["level"]   # переживёт перезапуск посреди фильма
                    if v["level"] == "high" and mode == "smart" and not (job.get("over") or {}).get("rights_ok"):
                        key = rights_hold(job)
                        await bot.send_message(chat, rights.text(v) + "\n\n⏸ Не режу, чтобы канал не ловил блокировки. "
                                               "Режим меняется командой /rights.",
                                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                                                   text="Всё равно резать", callback_data=f"rightsok:{key}")]]))
                        await set_status("⏸ Остановил: у фильма высокий риск блокировки.", force=True)
                        continue
                    if v["level"] != "notfilm":
                        await note(rights.text(v))
                A["film_risk"] = job.get("film_risk", "")
                ask_yt = False   # спросить YouTube о фильме, когда выбраны сцены
                if pipeline._with_detected(st, A).get("content") == "movie":
                    known = job.get("film_probe")
                    if known is None and not is_guest(job["uid"]):
                        known = await asyncio.to_thread(probe.saved, src) or None
                    if known == "block" and not test and not (job.get("over") or {}).get("probe_ok"):
                        await _hold_film(bot, chat, job, set_status)
                        continue
                    ask_yt = known is None and film_probe_on(job, st)
                    st["_rights"] = A["film_probe"] = known or ""
                    if known is None and not ask_yt and not test and not is_guest(job["uid"]):
                        await note("🧪 Права на фильм не проверены: проверка или публикация на YouTube выключена. "
                                   "Режу ролики до 59 секунд.")
                if test:
                    clips = await asyncio.to_thread(pipeline.choose, A, st, int(st.get("clips") or 1), [])
                    if not clips:
                        raise RuntimeError("Не удалось найти подходящие фрагменты")
                    t0 = job.get("_t0") or time.time()
                    res = await asyncio.to_thread(pipeline.render, src, workdir, st, A, clips, progress,
                                                  on_clip_factory(st, A), cancelled)
                    await set_status(f"✅ Тест готов: {len(res)} клип(ов) за {testrun._mmss(time.time() - t0)}. "
                                     "Никуда не выложено, клипы удалены."
                                     + (" Исходник полежит на ПК — повторная проба без скачивания."
                                        if cache_keys else ""), force=True)
                    continue   # сессию не держим: «ещё клипы» и выкладка — только в обычной нарезке
                if (not per_hour and A["dur"] >= season.AUTO_DUR and not is_guest(job["uid"])
                        and "clips" not in (job.get("over") or {}) and not st.get("ranges")
                        and st.get("pick", "best") == "best"
                        and pipeline._with_detected(st, A).get("content") == "movie"):
                    per_hour = min(int(st.get("clips") or season.PER_HOUR), 20)   # сезон без подписи
                if st.get("hero") and st["hero"][1] >= 0 and not season.apply_hero(A, st["hero"]):
                    await note("🦸 Выбранный герой не сохранился — беру лучшие сцены всего сезона.")
                if per_hour:
                    st["_season"] = True
                s = {"uid": job["uid"], "chat": chat, "src": src, "workdir": workdir, "st": st, "A": A,
                     "used": [], "clips": [], "sel": set(), "local_src": local_src}
                sid = keep_session(s)
                session_kept = True
                if st.get("pick") == "top":
                    await _do_top(s, sid, progress, send_clip, set_status)
                    continue
                sent = [tuple(x) for x in job.get("sent", [])]
                total = int(st.get("clips", 5))
                # 0 = «все клипы» (так же работает «По порядку»): после перезапуска режем остальное, а не бросаем
                want = 0 if total == 0 else total - len(sent)
                if sent and total and want <= 0 and not per_hour:
                    await set_status("✅ Все клипы этого видео уже были готовы до перезапуска.", force=True)
                    continue
                prev = [] if st.get("ranges") else srccache.used_spans(src)   # уже нарезанное из этого видео раньше

                async def select():
                    if per_hour:
                        return await asyncio.to_thread(season.choose, A, st, per_hour, sent, prev, progress,
                                                       job.get("sent_len", []))
                    busy = [tuple(x) for x in job.get("sent_spans") or sent]   # между кусками одного клипа место свободно
                    return await asyncio.to_thread(pipeline.choose, A, st, want, busy, None, prev)
                if ask_yt:   # до ответа выбираем как для чистого фильма; ответ другой — выберем короче
                    st["_rights"] = "clean"
                clips = await select()
                if clips and ask_yt:
                    state = await _probe_film(bot, chat, job, src, clips, A["dur"], workdir, progress, cancelled, note)
                    if state == "block":
                        await _hold_film(bot, chat, job, set_status)
                        continue
                    A["film_probe"] = st["_rights"] = state
                    if state != "clean" and not st.get("ranges"):   # куски, которые задал владелец, не трогаем
                        clips = await select()
                if per_hour:
                    if sent and not clips:
                        await set_status("✅ Все клипы этого сезона уже были готовы до перезапуска.", force=True)
                        continue
                    cap = int(float(st.get("kino_cap", 5) or 0))
                    await note(f"📺 Сезон: {len(season.parts(A['dur']))} частей примерно по часу, сцен — {len(clips)}."
                               + (f"\nЗащита от страйков: не больше {cap} мин с каждого часа. Поэтому сцен может быть "
                                  f"меньше {per_hour} на час. Меняется в настройках кино: «Фильм: ≤{cap} мин»."
                                  if cap else ""))
                if prev and not sent:
                    await note(f"♻️ Из этого видео уже резал — беру новые моменты, "
                               f"повторов не будет ({len(prev)} кусков уже занято).")
                if not clips and prev:
                    raise RuntimeError("Новых ярких моментов в этом видео не осталось — всё уже нарезано. "
                                       "Перерезать конкретный клип — кнопкой «🔁» под ним.")
                if sent:   # продолжение после перезапуска: готовые клипы не повторяем
                    s["used"] += sent
                    await note(f"♻️ Продолжаю «{html.escape(job.get('label', 'видео'))}»: "
                               f"{len(sent)} клип(ов) уже было, режу ещё {len(clips)}.")
                if not clips and A.get("hero_t") is not None:
                    raise RuntimeError("Подходящих сцен с этим героем не нашёл. Пришли сезон ещё раз и выбери другого "
                                       "или «Без героя» — разбор уже готов, второй раз будет быстрее.")
                if not clips:
                    raise RuntimeError("Не удалось найти подходящие фрагменты")
                if st.get("confirm") == "on" and not st.get("ranges"):
                    s["clips"], s["sel"] = clips, set(range(len(clips)))
                    await _send_previews(bot, chat, src, clips, workdir)
                    await set_status(f"👀 Нашёл {len(clips)} моментов. Отметь нужные и жми «Монтировать».\n\n"
                                     + plan_text(clips),
                                     force=True, kb=pick_kb(sid))
                    STATE["stage"] = f"👀 Жду твоего выбора: {len(clips)} моментов"
                    continue
                await _do_render(s, sid, clips, progress, on_clip_factory, set_status, cancelled)
            elif job["type"] == "live":
                workdir, src = job["workdir"], job["src"]
                st = {**get_settings(job["uid"]), "_uid": job["uid"], "review": "off", "ranges": None,
                      "_camps": get_camps(job["uid"]),
                      "_src_name": job.get("channel", ""),
                      "_live": job.get("live_key") not in ("night", "recut")}   # эфир — быстро, ночной режим — максимум
                old = job.get("old")
                if old:
                    st = recut_style(st, job)
                if st.get("mode", "auto") == "auto":
                    st["mode"] = "game"  # стрим: вебка сверху, игра снизу (нет вебки — весь кадр)
                A = await asyncio.to_thread(pipeline.analyze, src, st, progress)
                A["src_path"] = str(src)
                span = job.get("span") or (0.0, A["dur"])   # файл с запасом: сам момент — только его часть
                if old:
                    A["game"] = A.get("game") or (old.get("cut") or {}).get("game", "")
                    if job.get("add"):
                        span = pieces.longer(old["piece"], A["segments"], clip_limit(old), job["add"])
                clips = await asyncio.to_thread(pipeline.choose, A, {**st, "ranges": [span]}, 1)
                if not clips:
                    raise RuntimeError("Кусок эфира оказался пустым")
                md = job.get("mood") or {}
                for c in clips:
                    if old:
                        c["text"], c["mood"] = (old.get("cut") or {}).get("text", ""), md
                        continue
                    name = job["channel"].split(" ", 1)[-1]
                    c["text"] = f"{md['emoji']} {md['label']} · {name}" if md.get("kind") else f"🔴 Эфир {job['channel']}"
                    c["mood"] = md
                await asyncio.to_thread(pipeline.render, src, workdir, st, A, clips, progress,
                                        on_clip_factory(st, A), cancelled)
                try:   # сам клип — уже сообщение в чате; «✅ готов» на каждый клип только засоряет
                    await bot.delete_message(chat, sid_msg)
                except Exception:
                    await set_status(f"✅ Клип из эфира <b>{html.escape(job['channel'])}</b> готов.", force=True)
            elif job["type"] == "digest":
                await _do_digest(bot, job, progress, set_status)
            else:
                sid = job["sid"]
                s = SESSIONS.get(sid)
                if not s:
                    raise RuntimeError("Видео уже удалено с сервера — пришли его снова.")
                session_kept = True
                s["ts"] = time.time()
                if job["type"] == "go":
                    clips = [c for i, c in enumerate(s["clips"]) if i in s["sel"]]
                    await _do_render(s, sid, clips, progress, on_clip_factory, set_status, cancelled)
                elif job["type"] == "more":
                    s["st"].pop("_season", None)   # «ещё 3» — обычная нарезка со своим лимитом минут
                    clips = await asyncio.to_thread(pipeline.choose, s["A"], {**s["st"], "ranges": None},
                                                    3, s["used"], None, srccache.used_spans(s["src"]))
                    if not clips:
                        await set_status("Больше ярких моментов не нашёл 🤷", force=True, kb=after_kb(sid))
                        continue
                    await _do_render(s, sid, clips, progress, on_clip_factory, set_status, cancelled)
                elif job["type"] == "top":
                    await _do_top(s, sid, progress, send_clip, set_status)
        except pipeline.Cancelled:
            await set_status("🛑 Отменено." + (" Старый клип на месте." if job.get("swap") and not job.get("_replaced") else ""), force=True)
        except Exception as e:
            log.exception("job failed")
            retry = None
            if job.get("type") == "new":
                rk = uuid.uuid4().hex[:8]
                RETRY_JOBS[rk] = dict(job)
                while len(RETRY_JOBS) > 30:
                    RETRY_JOBS.pop(next(iter(RETRY_JOBS)))
                retry = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="🔁 Попробовать ещё раз", callback_data=f"retry:{rk}")]])
            await set_status("❌ " + friendly_error(e) + ("\nСтарый клип на месте." if job.get("swap")
                                                         and not job.get("_replaced") else ""),
                             force=True, kb=retry)
        finally:
            for ck in cache_keys:
                srccache.IN_USE.discard(ck)
            if workdir:
                ACTIVE_WORKDIRS.discard(str(Path(workdir).resolve()))
            if not session_kept and workdir:
                shutil.rmtree(workdir, ignore_errors=True)
                if local_src:
                    try:
                        local_src.unlink(missing_ok=True)
                    except OSError as e:   # Windows ещё держит файл
                        log.warning("исходник не удалён: %s", e)
            STATE.update(busy=False, cancel=False, job=None, stage="", stage_t=time.time(), last=time.time(), warned=False)
            jobs_sync()
            queue.task_done()


def _own_piece(j: dict, running: bool):
    """Пути клипа эфира после чтения из файла. Оборванному — новая папка: в старую ещё может дописывать прошлый ffmpeg."""
    j["src"], j["workdir"] = Path(j["src"]), Path(j["workdir"])
    if not running:
        return
    d = cfg.DATA_DIR / "jobs" / uuid.uuid4().hex[:10]
    try:
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy(j["src"], d / j["src"].name)
        j["src"], j["workdir"] = d / j["src"].name, d
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        log.warning("клип эфира: режу в прежней папке (%s)", e)


async def restore_jobs(bot: Bot):
    """Поднять очередь видео, прерванную перезапуском (/update, падение, выключение ПК)."""
    jobs = jobs_load()
    if not jobs:
        return
    by_chat: dict[int, list[str]] = {}
    keep = []
    for j in jobs:
        uid, running = j.get("uid"), j.get("running")
        if uid and cfg.ALLOWED_USERS and uid not in cfg.ALLOWED_USERS and uid not in GUESTS:
            continue   # доступ убрали из .env — его видео больше не режем
        if j.get("type") == "live" and not Path(j.get("src") or "").is_file():
            by_chat.setdefault(j["chat_id"], []).append(
                f"⛔ {html.escape(j.get('channel') or 'клип')} — убрал: кусок видео не сохранился")
            continue
        if j.pop("running", False):   # на нём бот и оборвался
            done = len(j.get("sent", []))   # был прогресс (новые клипы) — это не «зависшее» видео, счёт заново
            j["resumed"] = 1 if done > j.get("last_sent", -1) else j.get("resumed", 0) + 1
            j["last_sent"] = done
        label = html.escape(j.get("label") or j.get("channel") or "видео")
        if j.get("resumed", 0) > 3:   # видео трижды роняло бота — не крутим по кругу
            by_chat.setdefault(j["chat_id"], []).append(f"⛔ {label} — убрал: 3 раза обрывалось на нём")
            continue
        if j.get("type") == "live":
            await asyncio.to_thread(_own_piece, j, running)
        keep.append(j)
    RESTORING[:] = keep
    for chat, lines in by_chat.items():
        try:
            await bot.send_message(chat, "♻️ <b>Бот перезапустился</b>\n" + "\n".join(lines))
        except Exception:
            pass
    for j in keep:   # у каждого видео — своё сообщение с ходом работы
        if j.get("type") == "live":   # у клипа эфира оно уже есть: «Монтирую клип…»
            queue.put_nowait(j)
            RESTORING.remove(j)
            continue
        try:
            done = len(j.get("sent", []))
            m = await bot.send_message(j["chat_id"], f"♻️ {html.escape(j.get('label', 'видео'))} — снова в очереди"
                                       + (f", готово клипов: {done}" if done else ""), disable_notification=True)
            j["status_id"] = m.message_id
        except Exception:
            pass
        queue.put_nowait(j)
        RESTORING.remove(j)
    jobs_sync()


def passport(r: dict) -> str:
    """Короткий «монтажный паспорт» под клипом: что бот сделал с роликом."""
    a = r.get("applied") or {}
    bits = [f"{int(round(float(r.get('dur') or (r['end'] - r['start']))))} с"]
    if a.get("cut_pauses"):
        bits.append(f"паузы −{a['cut_pauses']:g} с")
    if a.get("subs"):
        bits.append("субтитры " + (a.get("subs_lang") or "").upper())
    if a.get("teaser"):
        bits.append("тизер в начале")
    if a.get("hero"):
        bits.append("эдит про героя" + (f" ({a['track']})" if a.get("track") else ""))
    if a.get("music"):
        bits.append(f"музыка: {a['music']}")
    return "🎬 " + " · ".join(bits) if bits else ""


FILM_GUESS: dict = {}   # ключ → (анализ видео, исходник): кнопка «это не тот фильм»


async def _film_guess_msg(bot: Bot, chat: int, src: Path, A: dict, note):
    """Какой фильм узнали по кадрам. Уверенно — название идёт в описание, кнопка «это не тот»."""
    name = A["film_guess"] + (f" ({A['film_year']})" if A.get("film_year") else "")
    if not pipeline.film_name(A):
        return await note(f"🎥 Похоже на «{html.escape(name)}», но не уверен — "
                          "в описание название не беру.")
    key = uuid.uuid4().hex[:8]
    FILM_GUESS[key] = (A, src)
    while len(FILM_GUESS) > 50:
        FILM_GUESS.pop(next(iter(FILM_GUESS)))
    await bot.send_message(chat, f"🎥 Похоже на «{html.escape(name)}» — ставлю в описание и теги.",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                               text="❌ Это не тот фильм", callback_data=f"notfilm:{key}")]]))


@router.callback_query(F.data.startswith("job:"))
async def on_job_fix(c: CallbackQuery):
    """Поправить видео, которое ждёт в очереди: тип, выбор моментов, убрать."""
    _, qid, act = c.data.split(":", 2)
    job = next((j for j in list(queue._queue) if j.get("qid") == qid), None)
    if not job:
        run = STATE.get("job") or {}
        return await c.answer("Уже режу его — поправить можно кнопкой «🔁 Перерезать» под клипом."
                              if run.get("qid") == qid else "Этого видео уже нет в очереди", show_alert=True)
    over = job.setdefault("over", {})
    if act == "drop":
        queue._queue.remove(job)
        queue.task_done()   # иначе ночной разбор вечно ждал бы, пока очередь освободится
        jobs_sync()
        await c.answer("Убрал")
        return await c.message.edit_text("🗑 Убрал из очереди.")
    if act == "pick":
        over["confirm"] = "off" if over.get("confirm") == "on" else "on"
    elif act in ("mlbb", "pubg", "movie"):
        if over.get("content") == act:
            over.pop("content", None)
            over.pop("content_lock", None)
        else:
            over.update(content=act, content_lock=1)
        if act != "movie":
            over.pop("per_hour", None)   # это игра, а не сезон
    jobs_sync()
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=job_kb(qid, over))
    except TelegramBadRequest:
        pass


RETRY_JOBS: dict = {}   # ключ → копия упавшей задачи: кнопка «🔁 Попробовать ещё раз»


@router.callback_query(F.data.startswith("retry:"))
async def on_retry(c: CallbackQuery):
    job = RETRY_JOBS.pop(c.data.split(":", 1)[1], None)
    if not job:
        return await c.answer("Задача устарела — пришли видео заново", show_alert=True)
    await c.answer("Ставлю заново")
    await c.message.edit_reply_markup(reply_markup=None)
    job = {k: v for k, v in job.items() if k not in ("status_id", "running")}
    if not job.get("film_probe"):   # YouTube в прошлый раз не ответил — спросим ещё раз
        job.pop("film_probe", None)
    job["qid"] = uuid.uuid4().hex[:8]
    await enqueue(c.message, job, uid=job.get("uid") or c.from_user.id)


@router.callback_query(F.data.startswith("notfilm:"))
async def on_notfilm(c: CallbackQuery):
    got = FILM_GUESS.pop(c.data.split(":", 1)[1], None)
    if not got:
        return await c.answer("Уже поздно — нарезка закончилась", show_alert=True)
    A, src = got
    A["film_conf"] = 0.0   # следующие клипы этой нарезки — без названия
    srccache.patch_analysis(src, film_conf=0.0)
    await c.answer("Понял, без названия")
    try:
        await c.message.edit_text(c.message.html_text + "\n\n✖️ Не тот — дальше без названия фильма.",
                                  reply_markup=None)
    except Exception:
        pass


async def _do_render(s, sid, clips, progress, on_clip_factory, set_status, cancelled):
    st, A = s["st"], s["A"]
    send = on_clip_factory(st, A)

    def on_clip(r):   # занятое место запоминаем сразу: оборвётся на середине — готовые моменты не повторим
        send(r)
        srccache.add_used(s["src"], r.get("spans") or [(r["start"], r["end"])])

    res = await asyncio.to_thread(pipeline.render, s["src"], s["workdir"], st, A, clips, progress, on_clip, cancelled)
    # у сюжетного ролика из фильма заняты все его куски, а не только главный
    spans = [(b[0], b[1]) for c in clips for b in (c.get("beats") or [(c["start"], c["end"], "")]) if b[2] != "hook"]
    s["used"] += spans
    if res:
        srccache.add_used(s["src"], spans)   # следующая нарезка этого видео возьмёт другие моменты
    await set_status(f"✅ Готово! {len(res)} шортс(ов).{late_note(st)} Что дальше?", force=True, kb=after_kb(sid))


def late_note(st: dict) -> str:
    return ("\n⚠️ Стример не выбран: на клипах нет его ника и тегов, кампания их не засчитает."
            if st.get("camp_late") else "")


async def _do_top(s, sid, progress, send_clip, set_status):
    st, A = s["st"], s["A"]
    r = await asyncio.to_thread(pipeline.compile_top, s["src"], s["workdir"], st, A, progress)
    r.update(index=1, total=1)
    await send_clip(r, st, A)
    r["path"].unlink(missing_ok=True)
    await set_status(f"✅ Топ-5 готов!{late_note(st)} Что дальше?", force=True, kb=after_kb(sid))


async def _send_previews(bot, chat, src, clips, workdir=None):
    def grab():
        out = []
        for i, c in enumerate(clips[:10]):
            p = Path(workdir or src.parent) / f"prev_{i}.jpg"   # не в кэш исходников
            t = c["start"] + min(3.0, (c["end"] - c["start"]) / 2)
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src),
                            "-frames:v", "1", "-vf", "scale=640:-2", str(p)])
            out.append(p)
        return out
    frames = await asyncio.to_thread(grab)
    media = []
    for i, (c, p) in enumerate(zip(clips, frames)):
        if p.exists():
            cap = f"{i + 1}. {fmt(c['start'])}–{fmt(c['end'])} {html.escape((c.get('title') or '').replace('*', ''))}"
            media.append(InputMediaPhoto(media=FSInputFile(p), caption=cap))
    if media:
        await bot.send_media_group(chat, media)
    if len(clips) > 10:
        rest = [f"{i + 1}. {fmt(c['start'])}–{fmt(c['end'])} {html.escape((c.get('title') or '').replace('*', ''))}"
                for i, c in enumerate(clips[10:], 10)]
        for i in range(0, len(rest), 30):   # в сезоне сцен десятки — одним сообщением не влезут
            await bot.send_message(chat, "\n".join(rest[i:i + 30]))


_LOCK = None


class RetryRequests(BaseRequestMiddleware):
    """Интернет на ПК иногда пропадает: отправки не падают, а ждут связь и повторяют (до часа).
    Так клипы и итоги, готовые во время обрыва, доходят позже, а не теряются."""

    async def __call__(self, make_request, bot, method):
        if isinstance(method, GetUpdates):    # приём обновлений aiogram повторяет сам
            return await make_request(bot, method)
        t0, delay = time.time(), 3
        while True:
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (TelegramNetworkError, TelegramServerError) as e:
                if time.time() - t0 > 3600:
                    raise
                log.warning("Telegram недоступен (%s), повтор через %d с", type(e).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)


def friendly_error(e: Exception) -> str:
    """Понятный текст вместо технической простыни (подробности остаются в журнале, /log)."""
    t = str(e)
    low = t.lower()
    if "мало места на диске" in low:
        return html.escape(t)
    if re.search(r"(ffmpeg|ffprobe) завис", low):
        what = "ffmpeg завис на монтаже — эту задачу остановил, очередь идёт дальше"
    elif "ffmpeg" in low:
        what = "Не получилось смонтировать клип"
    elif "распознав" in low:
        what = "Не получилось распознать речь"
    elif any(k in low for k in ("http error", "unable to download", "yt-dlp", "streamlink", "403", "404")):
        what = "Не получилось скачать видео — ссылка недоступна или видео закрыто"
    elif _net_fail(e) and "сайт" not in low:
        what = "Сайт с видео слишком долго не отвечал — скачивание оборвалось. Попробуй ещё раз позже"
    elif "no space" in low or "errno 28" in low:
        what = "На компьютере закончилось место на диске"
    elif isinstance(e, MemoryError) or "memory" in low:
        what = "Компьютеру не хватило памяти"
    else:
        first = next((ln for ln in t.splitlines() if ln.strip() and ln.strip() != "ERROR:"), type(e).__name__)
        return f"Ошибка: {html.escape(first[:150])}\nПодробности — /log"
    return f"{what}. Подробности — /log"


def online() -> bool:
    """Есть ли интернет: без него загрузка и отправка стоят, но это не зависание."""
    import socket
    for host in ("api.telegram.org", "www.youtube.com", "1.1.1.1"):
        try:
            socket.create_connection((host, 443), timeout=5).close()
            return True
        except OSError:
            continue
    return False


PC_SLEPT = 120   # отметка раз в 20 секунд; пауза дольше этой — ПК был в спящем режиме


async def heartbeat(beat: Path, bot: Bot):
    tick = time.time()
    while True:
        gap, tick = time.time() - tick, time.time()
        if gap > PC_SLEPT:   # ПК спал: это время задача не стояла, а спала вместе с ним
            STATE["stage_t"] = min(tick, STATE.get("stage_t", tick) + gap)
        try:
            beat.touch()
        except OSError:
            pass
        stuck = time.time() - STATE.get("stage_t", time.time())
        if STATE["busy"] and stuck > 1800 and not await asyncio.to_thread(online):
            log.warning("нет интернета — жду, задачу не прерываю")
            STATE["stage_t"] = time.time() - 1200   # появится связь — ещё 10 минут, чтобы задача сдвинулась
        elif STATE["busy"] and stuck > 1800:   # задача 30 минут без движения — зависла в потоке
            log.error("задача зависла (%d с без прогресса) — перезапуск", stuck)
            job = STATE.get("job") or {}
            try:
                await asyncio.wait_for(bot.send_message(job.get("chat_id"), "⚠️ Задача зависла на этапе «"
                                       + re.sub(r"<[^>]+>", "", STATE.get("stage") or "") +
                                       "» — перезапускаю бота."
                                       + (" Продолжу это видео сам." if job.get("type") == "new" else "")), 30)
            except Exception:
                pass
            tunnel.kill_old()
            os._exit(6)
        await asyncio.sleep(20)


def clean_leftovers():
    """После перезапуска старые задания никто не доделает — убираем их, чтобы не копились на диске.
    Клипы эфира из сохранённой очереди остаются: их доделаем."""
    keep = saved_workdirs()
    for sub in ("jobs", "night", "live"):
        d = cfg.DATA_DIR / sub
        if d.exists():
            for x in d.iterdir():
                if str(x.resolve()) in keep:
                    continue
                shutil.rmtree(x, ignore_errors=True) if x.is_dir() else x.unlink(missing_ok=True)
    pieces.sweep(OUTBOX)


from . import ui  # noqa: E402  (в конце: ui использует функции этого файла)
ui.B = sys.modules[__name__]
from . import cards, pace, probe, tunnel, verdict, webapp  # noqa: E402


async def main():
    global _LOCK
    if not cfg.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан в .env")
    if SUPERVISED:   # на ПК бот должен быть один: вторая копия сразу выходит (start_bot.bat видит код 5)
        import socket
        _LOCK = socket.socket()
        try:
            _LOCK.bind(("127.0.0.1", 47831))
        except OSError:
            log.warning("бот уже запущен — выхожу")
            raise SystemExit(5)
    session = None
    if LOCAL:
        session = AiohttpSession(api=TelegramAPIServer.from_base(cfg.BOT_API_URL, is_local=True),
                                 timeout=900)
    from aiogram.client.default import DefaultBotProperties
    bot = Bot(cfg.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    bot.session.middleware(RetryRequests())
    clean_leftovers()
    try:   # до запуска выкладки
        _migrate_tg_nick()
    except Exception:
        log.exception("контакт в описаниях")
    if SUPERVISED:   # на ПК: сторож перезапустит бота, если тот намертво зависнет
        beat = cfg.DATA_DIR / "heartbeat"
        beat.touch()
        subprocess.Popen([sys.executable, "-m", "app.watchdog", str(os.getpid()), str(beat)],
                         cwd=Path(__file__).resolve().parent.parent,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        asyncio.create_task(heartbeat(beat, bot))
    dp = Dispatcher()
    _init_guests()
    _lock_access()
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(panel.nav)   # открыли раздел под Главной — не затирать его обновлением
    dp.include_router(ui.router)   # новое меню — первым, чтобы /start и ввод текста попадали к нему
    dp.include_router(router)
    asyncio.create_task(worker_forever(bot))
    asyncio.create_task(janitor())
    asyncio.create_task(autostop(bot))
    asyncio.create_task(yt_worker(bot))
    await asyncio.to_thread(sweep_jobs, 0)   # после перезапуска сессий нет — все старые папки задач мусор
    await restore_jobs(bot)
    await night_resume(bot)
    await ui.resume_publishing(bot)
    asyncio.create_task(auto_selftest(bot))
    asyncio.create_task(ask_loop(bot))
    asyncio.create_task(views_snapshots())
    asyncio.create_task(campfix_auto(bot))
    asyncio.create_task(ig_auto(bot))
    _migrate_camps()
    _migrate_censor()
    _migrate_movie_music()
    _migrate_movie_music_on()
    _migrate_movie_music_off()
    _migrate_kino_outro()
    _migrate_game_subs()
    _migrate_kino_mark()
    _migrate_streamer_mark()
    asyncio.create_task(digest_scheduler(bot))
    asyncio.create_task(vod_auto(bot))
    asyncio.create_task(asyncio.to_thread(outro.ensure_music))   # музыка для эдита про героя
    asyncio.create_task(pace.loop(bot))
    asyncio.create_task(probe.loop(bot))
    asyncio.create_task(ui.scheduler(bot))
    asyncio.create_task(ui.autopilot(bot))
    asyncio.create_task(ui.live_home(bot))
    asyncio.create_task(webapp.start(bot, cfg.BOT_TOKEN))
    asyncio.create_task(verdict.loop(bot))
    asyncio.create_task(cards.feed(bot, lambda: next(iter(cfg.ALLOWED_USERS), 0)))
    try:   # команды в меню «/» — чтобы не набирать их руками
        from aiogram.types import BotCommand, BotCommandScopeDefault, BotCommandScopeAllPrivateChats
        cmds = [BotCommand(command=c, description=d) for c, d in MENU_COMMANDS]
        # Telegram показывает самый «узкий» набор: личные чаты и язык ru важнее общего.
        # Если там остался старый список (например, только /start) — перезаписываем везде.
        for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
            for lang in (None, "ru", "en", "uz"):
                await bot.set_my_commands(cmds, scope=scope, language_code=lang)
        for u in cfg.ALLOWED_USERS:  # и для конкретного чата владельца
            try:
                from aiogram.types import BotCommandScopeChat
                await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=u))
            except Exception:
                pass
        for u in GUESTS:   # гостям — только их команды
            await _guest_menu(bot, u)
        log.info("Меню команд обновлено: %d команд", len(cmds))
    except Exception as e:
        log.warning("set_my_commands failed: %s", e)
    log.info("Bot started (local API: %s, LLM: %s)", LOCAL, ai.llm_name() or False)
    if SUPERVISED:   # домашний ПК: сообщаем, что бот снова в строю (после перезагрузки или /update)
        for u in cfg.ALLOWED_USERS:
            try:
                await bot.send_message(u, "✅ Бот запущен на ПК и готов к работе.", reply_markup=ui.REPLY_KB)
            except Exception:
                pass
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
