"""Новый интерфейс бота: одно главное меню на кнопках (сообщение меняется на месте, чат не засоряется).

🤖 Автопилот — бот сам проверяет список стримеров и режет того, кто в эфире; клипы приходят на проверку.
✂️ Нарезать — подсказка, как прислать видео, и выбор «сразу монтаж / сначала выбираю моменты».
🎞 Подборки — длинное видео 16:9 из клипов за неделю.
📤 Публикация — куда выкладывать (YouTube, TikTok, Instagram), проверка перед выкладкой, расписание.
📊 Статистика — сколько нарезано и выложено, подписчики и просмотры канала.
⚙️ Настройки — только понятные главные пункты, остальное спрятано в «Все настройки».
"""
import asyncio
import html
import json
import logging
import os
import shutil
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton as Btn, InlineKeyboardMarkup, KeyboardButton,
                           Message, ReplyKeyboardMarkup)

from . import config as cfg
from . import store
from . import digest, live, outro, panel, pieces, pubsched, qa, social, srccache, ytapi, ytupload

log = logging.getLogger(__name__)
router = Router()
B = None   # модуль бота (app.bot запускается как __main__) — подставляет сам bot.py при старте

PLAT_NAMES = {"yt": "YouTube", "tt": "TikTok", "ig": "Instagram"}
NO_GAME_IG = "В Instagram идут только фильмы, игры туда не отправляю"


def allowed(p: str, chan: str) -> bool:
    """Правило владельца: в Instagram — только фильмы."""
    return p != "ig" or chan == "kino"


def nowhere(meta: dict) -> bool:
    """Игровому клипу «только соцсеть» идти больше некуда: остался один Instagram. На YouTube его слать тоже нельзя."""
    only = meta.get("only")
    return bool(only) and "yt" not in only and not allowed("ig", B.meta_chan(meta)) and not _side_left(meta)


def ig_campaign(meta: dict) -> bool:
    """Свежий клип кампании, которая разрешает только Instagram, а не копия для него: о таком владельцу надо сказать."""
    return meta.get("only") == ["ig"] and bool(meta.get("camp") and meta.get("key")) \
        and not (meta.get("done") or meta.get("skip")) and nowhere(meta)
SCHED_LABELS = {"waves": "волнами", "now": "сразу"}
PUBQ = cfg.DATA_DIR / "pubqueue.json"
RETRYQ = cfg.DATA_DIR / "pubretry.json"   # клипы, отложенные из-за суточного лимита YouTube: [cid, chat, когда]
PUBLOG = cfg.DATA_DIR / "publog.jsonl"
BROKEN = cfg.DATA_DIR / "plat_broken.json"   # площадки, выключенные после сбоя: {"ig": {"t": unix, "why": текст}}
SCHED_NEXT = cfg.DATA_DIR / "sched_next.json"   # по каналу: {"wave": ключ волны, "sent": вышло в ней, "last": unix}
AWAIT: dict[int, str] = {}          # ждём от пользователя текст: ник стримера, ссылку на канал, ник на видео
AUTO = {"key": None}                 # какой эфир запустил автопилот
CHAN_CACHE = {"t": 0.0, "text": ""}


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def back(to="home") -> Btn:
    return Btn(text="⬅️ Назад", callback_data=f"ui:{to}")


def now_local() -> datetime:
    return datetime.now(timezone(timedelta(hours=cfg.TZ_OFFSET)))


# ---------- очередь публикаций и расписание ----------

def _q() -> list:
    return store.read_json(PUBQ, []) or []


def _q_save(q: list):
    store.write_json(PUBQ, q)


def sched_mode() -> str:
    """«now» — сразу; иначе волнами (старое «равномерно» тоже сюда)."""
    return "now" if B.get_global().get("sched", "waves") == "now" else "waves"


def wave_cfg() -> tuple:
    """(времена волн, роликов на канал за волну, шаг в минутах) — общие для обоих каналов."""
    g = B.get_global()

    def _int(k, d):
        try:
            return max(1, int(g.get(k) or d))
        except (TypeError, ValueError):
            return d
    return (pubsched.parse_times(g.get("waves") or pubsched.DEFAULT_TIMES),
            _int("wave_n", pubsched.DEFAULT_N), _int("wave_gap", pubsched.DEFAULT_GAP))


KINO_DAY = 1              # роликов в сутки на YouTube-канал кино, пока владелец не выбрал другое (0 — без предела)
KINO_DAYS = (1, 2, 3, 0)
CAPPED_DAYS = 30          # столько дней живёт клип в очереди канала с дневным пределом
_KINO_TITLE = re.compile(r"#(кино|фильм|сериал)(?!\w)", re.I)


def day_cap(chan: str) -> int:
    """Сколько роликов в сутки можно на YouTube этого канала; 0 — без предела."""
    if chan != "kino" or "yt" not in (B.get_global().get("platforms_kino") or ["yt"]):
        return 0
    try:
        n = int(B.get_global().get("kino_day", KINO_DAY))
    except (TypeError, ValueError):
        return KINO_DAY
    return n if n in KINO_DAYS else KINO_DAY


def pub_chan(x: dict) -> str:
    """Канал записи журнала. У старых записей его нет — узнаём по тегам в названии."""
    return x.get("chan") or ("kino" if _KINO_TITLE.search(x.get("title") or "") else "game")


def day_sent(chan: str) -> int:
    """Сколько роликов сегодня (местные сутки) вышло на YouTube канала — по журналу, поэтому переживает перезапуск."""
    now = now_local()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    n, maybe, sure = 0, set(), set()   # «мог выйти» тоже занимает место; подтвердился — второй раз не считаем
    try:
        lines = PUBLOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    for ln in reversed(lines):
        try:
            x = json.loads(ln)
            if x["ts"] < start - 3600:   # записи идут по времени: дальше только прошлые дни
                break
        except (ValueError, KeyError, TypeError):
            continue
        if x["ts"] >= start and x.get("plat") == "yt" and not x.get("fixed") and pub_chan(x) == chan:
            if x.get("ok"):
                n += 1
                sure.add(x.get("title"))
            elif x.get("maybe"):
                maybe.add(x.get("title"))
    return n + len(maybe - sure)


def day_left(chan: str) -> int | None:
    """Сколько ещё можно сегодня; None — предела нет."""
    cap = day_cap(chan)
    return max(0, cap - day_sent(chan)) if cap else None


def plan_times(chan: str, count: int) -> list:
    """Когда выйдут ближайшие ролики канала на YouTube: волны, лимит YouTube и дневной предел."""
    times, n, gap = wave_cfg()
    cap = day_cap(chan)
    return pubsched.upcoming(now_local(), _state(_next_load(), chan), times, n, gap, count, ytupload.limit_until(chan),
                             cap, day_sent(chan) if cap else 0) if count else []


def _state(nxt: dict, chan: str) -> dict:
    st = (nxt or {}).get(chan)
    return st if isinstance(st, dict) else {}   # старый формат (число) — с чистого листа


def _hm(sec: float) -> str:
    h, m = divmod(int(sec // 60), 60)
    return f"{h} ч {m:02d} мин" if h else f"{m} мин"


def _next_load() -> dict:
    return store.read_json(SCHED_NEXT, {}) or {}


def _fmt_ts(ts: float) -> str:
    n = now_local()
    t = datetime.fromtimestamp(ts, n.tzinfo)
    if t <= n:
        return "сейчас"
    return t.strftime("%H:%M") + ("" if t.date() == n.date() else " завтра" if (t.date() - n.date()).days == 1
                                  else t.strftime(" %d.%m"))


def eta(chan: str, pos: int) -> str:
    """Примерно когда выйдет ролик, стоящий pos-м (с 1) в очереди канала."""
    if sched_mode() == "now":
        left = day_left(chan)
        return "в ближайшие минуты" if left is None or pos <= left else "в другой день — на сегодня предел YouTube-канала выбран"
    ts = plan_times(chan, pos)
    return _fmt_ts(ts[-1].timestamp()) if len(ts) >= pos else "позже"


def _meta(cid: str) -> dict:
    try:
        return store.read_cached(B.OUTBOX / f"{cid}.json")
    except AttributeError:   # папка ещё не задана (бот не поднялся)
        return {}


def made_ts(cid: str) -> float:
    """Когда клип сделан: «made» из меты (новые клипы), иначе время файла mp4 (клипы, лежавшие до этого)."""
    m = _meta(cid).get("made")
    if m:
        return float(m)
    try:
        return (B.OUTBOX / f"{cid}.mp4").stat().st_mtime
    except (OSError, AttributeError):
        return 0.0


def side_only(meta: dict) -> bool:
    """Клипу осталась только соцсеть (Instagram/TikTok): на YouTube он уже вышел или туда и не шёл.
    Такие клипы не занимают слоты YouTube — у них свой счёт в волне."""
    left = _side_left(meta)
    return bool(left) and "yt" not in left or nowhere(meta)


def chan_queue(chan: str, q: list | None = None) -> list:
    """Клипы канала, которые ждут выхода на YouTube, в порядке выхода."""
    return pubsched.order([x for x in (_q() if q is None else q)
                           if B.yt_chan(x[0]) == chan and not side_only(_meta(x[0]))], _meta, made_ts)


PUBLISHING = {"cid": None}   # какой клип выкладывается прямо сейчас; stop — бот перезапускается, новых не начинать
OUT: set = set()   # клипы, вышедшие с этого запуска: их перерезка второй раз тот же момент не выложит
FORCED: set = set()   # клипы, которые владелец велел выложить сейчас, не дожидаясь пробы канала
STOPS = cfg.DATA_DIR / "yt-stops.json"   # канал → когда его в последний раз видели остановленным
EXPIRED = cfg.DATA_DIR / "expired-day.json"   # {"day": "YYYY-MM-DD", "n": удалено по сроку за день}


def _gint(key: str, default: int) -> int:
    try:
        return max(1, int(B.get_global().get(key) or default))
    except (TypeError, ValueError):
        return default


def _drop_queued(cids: set):
    """Убрать клипы из очереди публикации и с диска (видео, мета, обложка)."""
    if not cids:
        return
    _q_save([x for x in _q() if x[0] not in cids])
    for c in cids:
        for ext in ("mp4", "json", "jpg"):
            (B.OUTBOX / f"{c}.{ext}").unlink(missing_ok=True)
        pieces.drop(c)


def _busy_cids() -> set:
    return {c for c, _ in list(B.YTQ._queue)} | {PUBLISHING["cid"]}


Q_SINCE_DEFAULT = "21.12.2026"   # «только новые»: всё нарезанное раньше — неактуально


def since_ts() -> float:
    """Дата отсечки (q_since, ДД.ММ.ГГГГ, 00:00 по местному времени): клипы старше неё удаляются."""
    raw = str(B.get_global().get("q_since") or Q_SINCE_DEFAULT).strip()
    try:
        d = datetime.strptime(raw, "%d.%m.%Y").replace(tzinfo=timezone(timedelta(hours=cfg.TZ_OFFSET)))
        return d.timestamp()
    except ValueError:
        return 0.0


def expire_old(now: float | None = None) -> int:
    """Срок годности: клип в очереди публикации старше q_ttl_days (7) — удаляем. Публикуемый — не трогаем.
    Число удалённых копим за день для сводки, отдельных сообщений не шлём."""
    now = now or time.time()
    ttl = _gint("q_ttl_days", 7) * 86400
    # при дневном пределе клип ждёт дольше не по своей вине: неделя запаса не должна пропадать
    life = {ch: max(ttl, CAPPED_DAYS * 86400) if day_cap(ch) else ttl for ch in B.CHAN_ICON}
    since = since_ts()
    busy = _busy_cids()
    # канал стоял из-за страйка или проверки личности — клипы ждали не по своей вине: срок не идёт,
    # а после снятия паузы у них есть ещё ttl, чтобы выйти
    stops = store.read_json(STOPS, {}) or {}
    if (stopped := {ch: now for ch in B.CHAN_ICON if yt_stopped(ch)}):
        stops = {**stops, **stopped}
        store.write_json(STOPS, stops)
    old = {c for c, _ in _q() if c not in busy and made_ts(c)
           and (now - made_ts(c) > life.get(B.yt_chan(c), ttl) and now - float(stops.get(B.yt_chan(c)) or 0) > ttl
                or made_ts(c) < since)}
    _drop_queued(old)
    if old:
        day = now_local().strftime("%Y-%m-%d")
        d = store.read_json(EXPIRED, {}) or {}
        d = {"day": day, "n": (d.get("n", 0) if d.get("day") == day else 0) + len(old)}
        store.write_json(EXPIRED, d)
        log.info("очередь: устарели и удалены %d клипов", len(old))
    return len(old)


def keep_fresh(n: int) -> int:
    """Чистка завала по кнопке: в каждом канале оставить n самых свежих (кампании — в приоритете)."""
    q, busy, drop = _q(), _busy_cids(), set()
    for ch in B.CHAN_ICON:
        mine = chan_queue(ch, q)
        drop |= {c for c, _ in mine[n:] if c not in busy}
    _drop_queued(drop)
    return len(drop)


async def pub_enqueue(bot: Bot, cid: str, chat: int, silent: bool = False):
    """Одобренный клип: сразу в публикацию или в очередь по расписанию. Второе нажатие «Выложить»
    на тот же клип второй раз в очередь его не ставит."""
    waiting = {c for c, _ in list(B.YTQ._queue)} | {c for c, _ in _q()} | {PUBLISHING["cid"]}
    if cid in waiting:
        await bot.send_message(chat, "Этот клип уже в очереди на публикацию.")
        return
    mf = B.OUTBOX / f"{cid}.json"
    if nowhere(_meta(cid)):
        if not silent:
            await bot.send_message(chat, f"{NO_GAME_IG}. Больше этому клипу выходить некуда.")
        return
    try:   # пометка «одобрен» — после перезапуска бот сам доопубликует его
        meta = json.loads(mf.read_text())
        if not meta.get("approved"):
            meta["approved"] = True
            meta.pop("yt_tries", None)
            mf.write_text(json.dumps(meta, ensure_ascii=False))
    except Exception:
        pass
    me, chan = _meta(cid), B.yt_chan(cid)
    if sched_mode() == "now" and not (side_off(me, chan) if side_only(me)
                                      else to_yt(me, chan) and (yt_held(chan) or day_cap(chan))):
        await B.YTQ.put((cid, chat))
        return
    q = _q()
    pos = len(q)
    if me.get("series"):   # часть сцены фильма встаёт перед своими более поздними частями
        for i, (c, _) in enumerate(q):
            o = _meta(c)
            if o.get("series") == me["series"] and o.get("part", 0) > me.get("part", 0):
                pos = i
                break
    q.insert(pos, [cid, chat])
    _q_save(q)
    if side_only(me):
        if not silent:
            off = side_off(me, chan)
            await bot.send_message(chat, f"⏸ Поставил в очередь, но пока не выйдет: {off}." if off
                                   else "🗓 Поставил в очередь: выйдет в ближайшую волну.")
        return
    mine = chan_queue(chan, q)
    n = next((k for k, x in enumerate(mine, 1) if x[0] == cid), len(mine))
    if not silent:
        when = eta(chan, n)
        when = when if when.startswith(("в ", "позже")) else f"в {when}"
        await bot.send_message(chat, f"🗓 В очереди {B.CHAN_ICON[chan]}: {n}-й из {len(mine)}. "
                                     f"Выйдет примерно {when}.")


def q_counts() -> str:
    q = _q()
    return " · ".join(f"{B.CHAN_ICON[ch]} {len(chan_queue(ch, q))}" for ch in B.CHAN_ICON)


def _retry_load() -> list:
    return store.read_json(RETRYQ, []) or []


CLAIMS = cfg.DATA_DIR / "yt-claims.json"


async def _quiet_watch(bot: Bot):
    """Ежедневная проверка: сообщение только если есть новые заявки или страйк."""
    try:
        before = json.loads(CLAIMS.read_text()) if CLAIMS.exists() else {}
    except Exception:
        before = {}
    chat = B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    paused_before = {c for c in ytupload.CHANNELS if ytupload.paused(c)}

    class _Mute:   # копим текст, отправляем сами только при тревоге
        async def send_message(self, *a, **k):
            pass
    text = await copyright_watch(_Mute(), chat)
    try:
        after = json.loads(CLAIMS.read_text())
    except Exception:
        after = {}
    new_pause = {c for c in ytupload.CHANNELS if ytupload.paused(c)} - paused_before
    if chat and (new_pause or any(after.get(c, 0) > before.get(c, 0) for c in after)):
        await bot.send_message(chat, text)


async def copyright_watch(bot: Bot, chat: int = 0) -> str:
    """Проверка заявок и страйков по всем каналам. При страйке — пауза загрузок на этот канал."""
    try:
        last = json.loads(CLAIMS.read_text())
    except Exception:
        last = {}
    chat = chat or B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    lines = []
    for chan, ch in ytupload.CHANNELS.items():
        r = await asyncio.to_thread(ytupload.copyright_check, chan)
        if not r["ok"]:
            lines.append(f"⚠️ {ch['name']}: не проверил ({html.escape(r['error'])})")
            continue
        new = r["claims"] - last.get(chan, r["claims"])   # первая проверка — только запоминаем
        last[chan] = r["claims"]
        if r["strike"]:
            ytupload.set_pause(chan, "в Studio найдено предупреждение за авторские права")
            lines.append(f"🛑 {ch['name']}: похоже на СТРАЙК («{html.escape(r.get('strike_text', '')[:120])}»). "
                         "Загрузки на этот канал остановлены. Открой Studio → «Авторские права» и посмотри, какое "
                         "видео и от кого. Не загружай этот фильм снова.")
        elif new > 0:
            lines.append(f"⚠️ {ch['name']}: новых заявок Content ID: {new} (всего {r['claims']}). Это ещё не страйк: "
                         "обычно правообладатель просто забирает доход с ролика. Но этот фильм лучше больше не резать.")
        else:
            lines.append(f"✅ {ch['name']}: страйков нет, заявок Content ID: {r['claims']}")
    CLAIMS.write_text(json.dumps(last))
    text = "🛡 <b>Авторские права</b>\n" + "\n".join(lines)
    if chat:
        await bot.send_message(chat, text)
    return text


LIMIT_SEEN = cfg.DATA_DIR / "yt-limit-seen.json"   # каналы, о чьём лимите уже сказали


async def _limit_watch(bot: Bot):
    try:
        seen = set(json.loads(LIMIT_SEEN.read_text()))
    except Exception:
        seen = set()
    now = {c for c in ytupload.CHANNELS if ytupload.limit_until(c)}
    opened = seen - now
    if now != seen:
        LIMIT_SEEN.write_text(json.dumps(sorted(now)))
    chat = B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    if opened and chat:
        names = ", ".join(f"«{ytupload.CHANNELS[c]['name']}»" for c in opened)
        n = len(_retry_load())
        await bot.send_message(chat, f"✅ Лимит YouTube снят: {names} снова принимает загрузки."
                                     + (f" Отложенные клипы ({n}) выкладываю сам." if n else ""))


EXPIRE_RUN = {"t": 0.0}


async def scheduler(bot: Bot):
    while True:
        await asyncio.sleep(60)
        try:   # раз в день в 10:00 — проверка авторских прав; пишем только если что-то нашлось
            n = now_local()
            f = cfg.DATA_DIR / "yt-claims-day.txt"
            if n.hour == 10 and (f.read_text() if f.exists() else "") != n.strftime("%Y-%m-%d"):
                f.write_text(n.strftime("%Y-%m-%d"))
                asyncio.create_task(_quiet_watch(bot))
        except Exception:
            log.exception("copyright daily")
        try:   # раз в час — срок годности клипов в очереди
            if time.time() - EXPIRE_RUN["t"] > 3600:
                EXPIRE_RUN["t"] = time.time()
                expire_old()
        except Exception:
            log.exception("expire")
        try:   # раз в день в 22:00 — одна короткая сводка вместо уведомлений о каждой публикации
            n = now_local()
            f = cfg.DATA_DIR / "summary-day.txt"
            if n.hour == 22 and (f.read_text() if f.exists() else "") != n.strftime("%Y-%m-%d"):
                f.write_text(n.strftime("%Y-%m-%d"))
                chat = B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
                if chat:
                    await bot.send_message(chat, daily_summary(), disable_notification=True)
        except Exception:
            log.exception("daily summary")
        try:   # канал вышел из суточного лимита — говорим владельцу один раз
            await _limit_watch(bot)
        except Exception:
            log.exception("limit watch")
        try:   # отложенные из-за лимита — когда время пришло, снова в публикацию (по одному в минуту)
            rq = _retry_load()
            due = [x for x in rq if x[2] <= time.time()]
            if due:
                rq.remove(due[0])
                store.write_json(RETRYQ, rq)
                await B.YTQ.put((due[0][0], due[0][1]))
        except Exception:
            log.exception("retry queue")
        try:
            await _dispatch()
        except Exception:
            log.exception("scheduler")


async def _dispatch():
    """Раз в минуту: каждому каналу, у которого подошло время, — следующий ролик в публикацию."""
    q = _q()
    if not q or PUBLISHING.get("stop"):
        return
    lost = {c for c, _ in q if not (B.OUTBOX / f"{c}.mp4").exists()} - _busy_cids()
    if lost:   # файла уже нет — выкладывать нечего, слот волны на такой клип не тратим
        log.info("очередь: убрал %d клипов без видеофайла", len(lost))
        _drop_queued(lost)
        q = _q()
    if stray := {c for c, _ in q if nowhere(_meta(c))}:   # игры «только Instagram»: из очереди убираем, файл не трогаем
        log.info("очередь: %d игровых клипов только для Instagram — не выкладываю", len(stray))
        q = [x for x in q if x[0] not in stray]
        _q_save(q)
    if sched_mode() == "now":   # расписание выключили — выкладываем всё, что ждало
        ready, probing = [], {B.yt_chan(c) for c in _busy_cids() if c}
        left = {ch: day_left(ch) for ch in B.CHAN_ICON}   # предел в сутки; то, что уже выкладывается, тоже считаем
        for c in _busy_cids() - {None}:
            if left.get(B.yt_chan(c)) and to_yt(_meta(c), B.yt_chan(c)):
                left[B.yt_chan(c)] -= 1
        if any(v is not None for v in left.values()):   # выйдут не все — значит, по порядку очереди
            q = [x for ch in B.CHAN_ICON for x in chan_queue(ch, q)] + [x for x in q if side_only(_meta(x[0]))]
        for x in q:
            m, ch = _meta(x[0]), B.yt_chan(x[0])
            if side_only(m):
                if not side_ready(m, ch):
                    continue
                if side_off(m, ch):   # проба сломанной площадки — одним клипом, а не всеми сразу
                    if ch in probing:
                        continue
                    probing.add(ch)
            elif to_yt(m, ch) and yt_held(ch):
                continue
            elif to_yt(m, ch) and _broken_at("yt", ch):   # канал недавно не принял клип — пробуем одним
                if ch in probing:
                    continue
                probing.add(ch)
            if not side_only(m) and to_yt(m, ch) and left.get(ch) is not None:
                if not left[ch]:
                    continue
                left[ch] -= 1
            ready.append(x)
        _q_save([x for x in q if x not in ready])
        for cid, chat in ready:
            await B.YTQ.put((cid, chat))
        return
    g, now = B.get_global(), time.time()
    nxt = _next_load()
    publishing = {B.yt_chan(c) for c, _ in list(B.YTQ._queue)}
    if PUBLISHING["cid"]:
        publishing.add(B.yt_chan(PUBLISHING["cid"]))
    changed = False
    now_dt = now_local()
    times, n, gap = wave_cfg()
    for chan in B.CHAN_ICON:
        if g.get(f"pause_{chan}") == "on" or chan in publishing:   # канал стоит или ещё выкладывает прошлый ролик
            continue
        side = [x for x in q if B.yt_chan(x[0]) == chan and side_only(_meta(x[0]))
                and side_ready(_meta(x[0]), chan)]
        main = chan_queue(chan, q)
        # YouTube ждёт (лимит, сбой, на сегодня хватит); кому он не нужен — выходят
        if ytupload.limit_until(chan) > now or yt_held(chan) or day_left(chan) == 0:
            main = [x for x in main if not to_yt(_meta(x[0]), chan)]
        # слоты YouTube и соцсетей считаются отдельно: клип «только Instagram» не отнимает выход на YouTube
        for slot, mine, per in ((chan, main, n),
                                (f"{chan}_side", pubsched.order(side, _meta, made_ts), min(n, SIDE_PER_WAVE))):
            st = _state(nxt, slot)
            key = pubsched.due(now_dt, st, times, per, gap) if mine else None
            if not key:
                continue
            cid, chat = mine[0]
            q = [x for x in q if x[0] != cid]
            _q_save(q)
            nxt[slot] = pubsched.after_send(st, key, now_dt.timestamp())
            changed = True
            DISPATCHED[cid] = slot
            await B.YTQ.put((cid, chat))
            break   # по одному ролику канала за раз, второй счёт — в следующую минуту
    if changed:
        store.write_json(SCHED_NEXT, nxt)


def _log_pub(plat: str, title: str, res: dict, pattern: str = "", camp: str = "", uid: int = 0, chan: str = ""):
    x = {"ts": time.time(), "plat": plat, "title": title, "ok": res.get("ok"),
         "url": res.get("url", ""), "pattern": pattern, "camp": camp}
    if chan:
        x["chan"] = chan
    if res.get("published") and not res.get("ok"):   # «Опубликовать» нажато, но вышел ли клип — неизвестно
        x["maybe"] = True
    if uid:   # чьи кампании: замер просмотров (views_snapshots) берёт их по этому uid
        x["uid"] = uid
    with PUBLOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(x, ensure_ascii=False) + "\n")


DISPATCHED: dict = {}   # клипы, выпущенные _dispatch по слоту расписания (cid → чей слот)


def _give_back(cid: str):
    """Клип, выпущенный по расписанию, не вышел — его слот достаётся следующему."""
    slot = DISPATCHED.pop(cid, None)
    if slot:
        nxt = _next_load()
        nxt[slot] = pubsched.give_back(_state(nxt, slot))
        store.write_json(SCHED_NEXT, nxt)


def put_back(cid: str, chat: int):
    """Клип не вышел, но должен: снова в очередь, а его слот — волне."""
    _give_back(cid)
    _q_save([[cid, chat]] + [x for x in _q() if x[0] != cid])


LEGACY = cfg.DATA_DIR / "qa_legacy.json"   # старые клипы, не прошедшие проверку: {"cids": [...], "msg": {chat: id}}


def _legacy_expect(meta: dict) -> dict:
    """Требования к старому клипу (без meta["expect"]) по текущим настройкам и кампаниям того, кто нарезал."""
    main = next(iter(cfg.ALLOWED_USERS), 0) or B.get_global().get("auto_chat", 0)
    owner = meta.get("uid") or main
    st = {**(B.get_settings(owner) if owner else B.DEFAULTS), "content": meta.get("content", "")}
    camps = B.get_camps(owner) if owner else {}
    c = camps.get(meta.get("camp") or "")
    if c and meta.get("content") in B.pipeline.GAMES:
        st.update(camp_id=meta["camp"], camp_label=c.get("label") or "", camp_tags=c.get("tags") or "")
    exp = B.qa_expect(st, camps)
    if meta.get("content") == "movie":   # у старых фильмов знак кино-канала старого вида (KINO CHRONOGATETV) —
        exp["label"] = ""                # это свой знак, не ошибка; проверяем только чужие надписи
    return exp


def _legacy_text(n: int, meta: dict) -> str:
    probs = "; ".join(meta.get("qa") or [])[:200]
    return (f"🛑 <b>Старые клипы не прошли проверку: {n}</b>\n"
            "Их нарезали до исправления знака — на части неправильная надпись (например, «KINO CHRONOGATETV» "
            "на играх). Не выкладываю их, остальная очередь идёт дальше.\n\n"
            f"Последний: «{html.escape(meta.get('title', '')[:60])}» — {html.escape(probs)}\n\n"
            "🔁 <b>Перерезать все</b> — нарежу те же куски заново, с правильной надписью, и они встанут в очередь.\n"
            "📤 <b>Выложить как есть</b> — если проверка ошиблась (например, сменился ник).\n"
            "🗑 <b>Удалить все</b> — просто убрать их.")


def _legacy_kb(n: int):
    return kb([Btn(text=f"🔁 Перерезать все ({n})", callback_data="ui:legacy:recut")],
              [Btn(text="📤 Выложить как есть", callback_data="ui:legacy:ok"),
               Btn(text="🗑 Удалить все", callback_data="ui:legacy:del")])


async def _legacy_hold(bot: Bot, chat: int, cid: str, meta: dict):
    d = store.read_json(LEGACY, {}) or {}
    cids = [x for x in d.get("cids", []) if (B.OUTBOX / f"{x}.mp4").exists() and x != cid] + [cid]
    d["cids"] = cids

    def save():   # пока ждали Telegram, другой клип могли исправить: обратно в список его не возвращаем
        now = (store.read_json(LEGACY, {}) or {}).get("cids", [])
        store.write_json(LEGACY, {**d, "cids": [x for x in cids if x == cid or x in now]})
    text, mid = _legacy_text(len(cids), meta), (d.get("msg") or {}).get(str(chat))
    try:   # одно сообщение на все: правим его, а не шлём новое
        if not mid:
            raise ValueError
        await bot.edit_message_text(text, chat_id=chat, message_id=mid, reply_markup=_legacy_kb(len(cids)))
    except Exception as e:
        if "not modified" in str(e):   # тот же текст — сообщение уже актуально
            return save()
        try:
            m = await bot.send_message(chat, text, reply_markup=_legacy_kb(len(cids)))
            d.setdefault("msg", {})[str(chat)] = m.message_id
        except Exception as e:
            log.warning("legacy msg: %s", e)
    save()


def legacy_forget(cid: str):
    """Клип исправлен: кнопки сообщения о старых клипах («Удалить все») его больше не касаются."""
    d = store.read_json(LEGACY, {}) or {}
    if cid in d.get("cids", []):
        store.write_json(LEGACY, {**d, "cids": [x for x in d["cids"] if x != cid]})


def _legacy_drop(cids: list[str]):
    _q_save([x for x in _q() if x[0] not in cids])
    for c in cids:
        drop_files(c)


def legacy_groups(metas: dict) -> tuple[dict, list]:
    """Старые клипы → по одной перерезке на исходник: {(src, content): [метаданные, куски]}; без ссылки — отдельно."""
    groups, bad = {}, []
    for cid, m in metas.items():
        km = re.search(r"\|(\d+(?:\.\d+)?)\|(\d+(?:\.\d+)?)$", m.get("key") or "")
        src = m.get("src_url") or m.get("src_tg")
        # фильм склеен из нескольких кусков, а в ключе — только общий промежуток: перерезка по нему дала бы
        # другой, длинный ролик; такие — только «выложить как есть» или «удалить»
        if m.get("content") == "movie" or not (src and km and m.get("content")
                                                and float(km.group(2)) > float(km.group(1))):
            bad.append(cid)
            continue
        g = groups.setdefault((src, m["content"]), {"meta": m, "ranges": [], "cids": []})
        g["ranges"].append([float(km.group(1)), float(km.group(2))])
        g["cids"].append(cid)
    for g in groups.values():
        g["ranges"].sort()
    return groups, bad


def plain_error(p: str, err: str) -> str:
    """Ошибка площадки простым русским языком: что случилось и что делать. Без технических логов."""
    e = (err or "").lower()
    name = PLAT_NAMES.get(p, p)
    if "не тот канал" in e:
        return (f"{name}: в окне бота выбран не тот канал, поэтому ничего не загрузил. Нажми кнопку входа и "
                "выбери нужный: аватар → «Сменить аккаунт».")
    if "не подтвердил" in e:
        return (f"{name} не подтвердил публикацию. Проверь профиль: клип мог выйти, "
                "поэтому второй раз его туда не отправляю.")
    if "создать" in e or "вёрстк" in e or "верстк" in e:
        return (f"{name} поменял вид страницы — бот не находит, куда нажать. "
                "Это чинится в коде бота: напиши Claude «почини Instagram».")
    if any(x in e for x in ("err_timed_out", "err_connection", "timeout", "net::", "не удается", "unreachable")):
        extra = " TikTok в Узбекистане заблокирован — без VPN не откроется." if p == "tt" else ""
        return f"{name} не открылся (нет связи с сайтом).{extra}"
    if any(x in e for x in ("login", "войд", "вход", "session", "сесси", "авториз")):
        return f"{name}: аккаунт вышел. Войди заново: ⚙️ Настройки → 🔑 Аккаунты."
    first = (err or "неизвестная ошибка").splitlines()[0][:120]
    return f"{name}: не получилось выложить ({first})."


def broken() -> dict:
    return store.read_json(BROKEN, {}) or {}


SIDE_PER_WAVE = 2   # клипов «только соцсеть» за волну сверх обычных: Instagram режет охват за пачки
YT_PROBE_H, YT_PROBE_MAX, YT_TRIES = 0.25, 6, 3   # YouTube пробуем чаще: через 15 мин, дальше вдвое реже, до 6 ч
PROBE_H = 3   # через сколько часов после сбоя площадки пробуем её сами; дальше вдвое реже, но не реже раза в сутки


def _plat_key(p: str, chan: str) -> str:
    """У игр и кино разные аккаунты соцсетей: сбой одного не выключает другой и не включает его обратно."""
    return f"{p}.{chan}" if chan else p


def _broken_at(p: str, chan: str) -> dict | None:
    b = broken()   # запись без канала — старая, она про оба аккаунта
    return b.get(_plat_key(p, chan)) or b.get(p)


def plat_label(key: str) -> str:
    p, _, chan = key.partition(".")
    return PLAT_NAMES.get(p, p) + (f" ({B.CHAN_ICON.get(chan, chan)})" if chan else "")


def next_probe(p: str, chan: str = "") -> float:
    """Когда сломанную площадку пора попробовать снова (unix); 0 — она не выключена."""
    x = _broken_at(p, chan)
    first, most = (YT_PROBE_H, YT_PROBE_MAX) if p == "yt" else (PROBE_H, 24)
    return float(x.get("t") or 0) + min(most, first * 2 ** min(int(x.get("n") or 0), 5)) * 3600 if x else 0.0


def _want(meta: dict, chan: str) -> list:
    """Все площадки клипа, работают они сейчас или нет. skip — туда клип ушёл отдельно, кнопкой."""
    only = meta.get("only")
    if only == ["yt"] and not meta.get("camp"):   # пометка старых версий после сбоя YouTube: стирала соцсети
        only = None
    want = only or [p for p in B.get_global().get("platforms_kino" if chan == "kino" else "platforms") or []
                    if allowed(p, chan)] or ["yt"]
    return [p for p in want if allowed(p, chan) and p not in (meta.get("skip") or [])]


def _plats(meta: dict, chan: str) -> list:
    """Куда клип пойдёт сейчас. Выключенные площадки пропускаем, YouTube — всегда, кроме клипа «только соцсеть»."""
    return [p for p in _want(meta, chan) if plat_ready(p, chan)] or ([] if side_only(meta) else ["yt"])


def social_left(meta: dict, chan: str) -> list:
    """Соцсети, куда клип ещё не вышел. TikTok, выключенный в настройках, не ждём."""
    if meta.get("adult"):
        return []
    return [p for p in _want(meta, chan) if p != "yt" and p not in (meta.get("done") or [])
            and (p != "tt" or B.get_global().get("tt_on"))]


def can_ig(meta: dict, chan: str) -> bool:
    """Показывать ли под клипом «В Instagram»: фильм, не 18+, ещё не там, кампания стримера не против."""
    if not allowed("ig", chan) or meta.get("rights") or meta.get("adult") or "ig" in (meta.get("done") or []) + (meta.get("skip") or []):
        return False
    return not meta.get("camp") or not meta.get("only") or "ig" in meta["only"]


def send_to_ig(cid: str) -> tuple[str, str]:
    """Кнопка «В Instagram»: (какой клип выкладывать, почему нельзя). YouTube клипа не меняется —
    в Instagram уходит копия, а сам клип туда второй раз не пойдёт."""
    mf = B.OUTBOX / f"{cid}.json"
    meta = store.read_json(mf, {}) or {}
    if not meta or not (B.OUTBOX / f"{cid}.mp4").exists():
        return "", "Клип уже вышел или удалён. Вышедшие можно отправить так: 📤 Публикация → 📲 Старые клипы"
    chan = B.meta_chan(meta)
    if not can_ig(meta, chan):
        return "", (NO_GAME_IG if not allowed("ig", chan) else "YouTube нашёл в клипе чужой контент — в Instagram не отправляю" if meta.get("rights")
                    else "18+ в Instagram не выкладываю" if meta.get("adult") else "Этот клип в Instagram уже отправлен"
                    if "ig" in (meta.get("done") or []) + (meta.get("skip") or [])
                    else "Кампания этого стримера не разрешает Instagram")
    if cid in _busy_cids():
        return "", "Клип выкладывается прямо сейчас — нажми чуть позже"
    if [p for p in _want(meta, chan) if p not in (meta.get("done") or [])
            and (p != "tt" or B.get_global().get("tt_on"))] == ["ig"]:   # больше ему никуда не надо
        meta.update(only=["ig"], approved=True)
        mf.write_text(json.dumps(meta, ensure_ascii=False))
        _q_save([x for x in _q() if x[0] != cid])
        return cid, ""
    new = f"{cid}ig"
    copy = {k: v for k, v in meta.items() if k not in ("key", "replace", "drop_old", "yt_sent", "yt_tries", "done",
                                                       "trying", "skip", "qa", "series", "part", "parts")}
    # сначала пометка, потом копия: пока файл копируется, сам клип мог бы уйти в Instagram по расписанию
    mf.write_text(json.dumps({**meta, "skip": (meta.get("skip") or []) + ["ig"]}, ensure_ascii=False))
    try:
        shutil.copy(B.OUTBOX / f"{cid}.mp4", B.OUTBOX / f"{new}.mp4")
        (B.OUTBOX / f"{new}.json").write_text(json.dumps({**copy, "only": ["ig"], "approved": True}, ensure_ascii=False))
    except OSError as e:
        (B.OUTBOX / f"{new}.mp4").unlink(missing_ok=True)
        mf.write_text(json.dumps(meta, ensure_ascii=False))
        return "", f"Не получилось скопировать клип: {str(e)[:100]}"
    return new, ""


def to_yt(meta: dict, chan: str) -> bool:
    return "yt" in _plats(meta, chan) and "yt" not in (meta.get("done") or [])


def yt_stopped(chan: str) -> str:
    """Канал YouTube стоит, пока владелец сам не разберётся; пусто — не стоит."""
    if ytupload.paused(chan):
        return "загрузки остановлены из-за авторских прав"
    return "Google просит подтвердить личность" if ytupload.needs_verify(chan) else ""


def yt_held(chan: str) -> str:
    """Почему сейчас не отдаём клипы на YouTube этого канала; пусто — можно."""
    t = next_probe("yt", chan)
    return yt_stopped(chan) or (f"прошлый клип не приняли, проба — {_fmt_ts(t)}" if t > time.time() else "")


def plat_ready(p: str, chan: str = "") -> bool:
    """Можно ли сейчас выкладывать на площадку. Сломанную пускаем одним клипом, когда пришло время пробы."""
    if p == "yt":
        return True
    if p == "tt" and not B.get_global().get("tt_on"):   # TikTok выключен (заблокирован в Узбекистане)
        return False
    return next_probe(p, chan) <= time.time()


def _side_left(meta: dict) -> list:
    return [p for p in meta.get("only") or [] if p not in (meta.get("done") or []) + (meta.get("skip") or [])
            and allowed(p, B.meta_chan(meta))]


def side_ready(meta: dict, chan: str = "") -> bool:
    """Есть ли куда выложить клип прямо сейчас: клип «только Instagram» ждёт, пока Instagram выключен."""
    return not side_only(meta) or any(plat_ready(p, chan) for p in _side_left(meta))


def side_off(meta: dict, chan: str = "") -> str:
    """Почему клип «только соцсеть» ждёт; пусто — ему есть куда выйти."""
    out = []
    for p in _side_left(meta):
        if plat_ready(p, chan) and not next_probe(p, chan):
            return ""   # хотя бы одна площадка работает
        if p == "tt" and not B.get_global().get("tt_on"):
            out.append("TikTok выключен в настройках")
        elif t := next_probe(p, chan):
            out.append(f"{PLAT_NAMES[p]} не работает, проба — {_fmt_ts(t)}")
    return ", ".join(out)


def side_line(chan: str, q: list) -> str:
    """Строка экрана очереди про клипы, которым осталась только соцсеть; пусто — таких нет."""
    metas = [m for c, _ in q if B.yt_chan(c) == chan and side_only(m := _meta(c))]
    if not metas:
        return ""
    why = sorted({w for m in metas if (w := side_off(m, chan))})
    return f"   📲 только в соцсети: {len(metas)}" + (f" · {'; '.join(why)}" if why else "")


def mark_broken(p: str, err: str, chan: str = "") -> bool:
    """Площадка сломалась — выключаем её до следующей пробы. True, если выключили только что (пишем один раз)."""
    b = broken()
    old = _broken_at(p, chan)
    b[_plat_key(p, chan)] = {"t": time.time(), "why": plain_error(p, err), "n": int(old.get("n") or 0) + 1 if old else 0}
    store.write_json(BROKEN, b)
    return not old


def unbreak(p: str, chan: str = ""):
    b = broken()
    for k in [k for k in b if k in (p, _plat_key(p, chan)) or (not chan and k.startswith(p + "."))]:
        b.pop(k)
    store.write_json(BROKEN, b)


async def publish(bot: Bot, cid: str, chat: int):
    PUBLISHING["cid"] = cid
    try:
        await _publish(bot, cid, chat)
    finally:
        PUBLISHING["cid"] = None


async def _track_off(bot: Bot, chat: int, meta: dict, answer: str):
    """Претензия на клип чистого фильма с известным треком — виноват, скорее всего, трек: больше его не берём."""
    if answer not in ("claim", "block") or not meta.get("track") or meta.get("probe") != "clean":
        return
    tid, name = meta["track"]
    outro.set_rights(tid, answer, "претензия на готовый клип")
    try:
        await bot.send_message(chat, f"🎵 Трек «{html.escape(name)}» больше не ставлю в эдит: YouTube нашёл чужой контент "
                                     "в клипе с ним, а сам фильм проверку прошёл.",
                               reply_markup=kb([Btn(text="Вернуть трек", callback_data=f"ui:track:{tid}")]))
    except Exception as e:
        log.warning("сообщение о треке: %s", e)


async def _rights_stop(bot: Bot, chat: int, cid: str, meta: dict, mf: Path, res: dict):
    """Проверка YouTube нашла чужой контент: клип остаётся у владельца, на другие площадки тоже не идёт."""
    block = res["rights"] == "block"
    meta.update(approved=False, rights=res["rights"],
                qa=["YouTube заблокирует: авторские права" if block else "YouTube нашёл чужой контент"])
    for k in ("qa_ok", "rights_ok"):
        meta.pop(k, None)
    mf.write_text(json.dumps(meta, ensure_ascii=False))
    _give_back(cid)
    film = clip_film(meta["title"]) if meta.get("content") == "movie" and "|" in meta["title"] else ""
    text = (f"🛡 <b>Не выложил «{html.escape(meta['title'][:60])}»</b>\n"
            + ("YouTube до публикации нашёл чужой контент и заблокировал бы ролик."
               if block else "YouTube до публикации нашёл чужой контент. Ролик будет виден, но доход уйдёт правообладателю.")
            + ("" if res.get("again") else "\nЧерновик удалил." if res.get("draft_deleted") else "\nЧерновик остался в Studio — удали его там."))
    if film:
        text += f"\n\nБольше не резать и не выкладывать: <code>/banfilm {html.escape(film)}</code>"
    row = [] if block else [Btn(text="📤 Выложить всё равно", callback_data=f"ui:qa_ok:{cid}")]
    try:
        await bot.send_message(chat, text, reply_markup=kb(row) if row else None)
    except Exception:   # клип уже отложен и виден в «Публикации»: обычный «Повторить» тут только навредит
        log.exception("%s: сообщение о правах не ушло", cid)


def clip_film(title: str) -> str:
    """Фильм из названия клипа «крючок | Фильм #теги»."""
    return re.sub(r"\s*#.*$", "", title.rsplit("|", 1)[-1]).strip()


def _hold_ban(mf: Path, meta: dict, ban: str):
    meta.update(approved=False, qa=[f"«{ban}» в списке /banfilm"])
    meta.pop("qa_ok", None)
    mf.write_text(json.dumps(meta, ensure_ascii=False))


def drop_files(cid: str):
    """Удалить клип. Windows не отдаёт файл, пока его читает проверка или докачивает телефон, — тогда
    дожидаемся в фоне: без данных (json) клипа для бота уже нет."""
    (B.OUTBOX / f"{cid}.json").unlink(missing_ok=True)
    pieces.drop(cid)

    def rest(tries: int) -> bool:
        for n in range(tries):
            try:
                for ext in ("mp4", "jpg"):
                    (B.OUTBOX / f"{cid}.{ext}").unlink(missing_ok=True)
                return True
            except OSError:
                if n + 1 < tries:
                    time.sleep(2)
        if tries > 1:
            log.warning("не удалил клип %s: файл занят", cid)
        return False
    if not rest(1):
        threading.Thread(target=rest, args=(60,), daemon=True).start()


def allow(cid: str, qa: bool = True):
    """Владелец посмотрел и решил выложить: замечания больше не держат клип. qa=False — он видел только
    претензию правообладателя, а проверка качества ещё не закончена."""
    mf = B.OUTBOX / f"{cid}.json"
    meta = store.read_json(mf, {}) or {}
    if qa:
        meta["qa_ok"] = True
    if meta.get("rights") == "claim":   # блокировку пропустить нельзя
        meta.pop("rights")
        meta["rights_ok"] = True
    mf.write_text(json.dumps(meta, ensure_ascii=False))


def hold_banned() -> int:
    """Фильм запретили: его готовые клипы убираем из очереди разом. Возвращает, сколько их."""
    held, busy = set(), _busy_cids()
    for mf in B.OUTBOX.glob("*.json"):
        meta = store.read_json(mf, {}) or {}
        if mf.stem not in busy and meta.get("content") == "movie" and (ban := B.film_banned(clip_film(meta.get("title", "")))):
            _hold_ban(mf, meta, ban)
            held.add(mf.stem)
    if held:   # только из очереди: сами файлы остаются
        _q_save([x for x in _q() if x[0] not in held])
    return len(held)


def _dress(meta: dict) -> tuple[str, list]:
    """Дописывает в название и описание клипа теги его кампании. Возвращает (теги, чего не хватало)."""
    # кампании того, кто нарезал клип; у старых клипов uid нет — как раньше, владелец
    main = next(iter(cfg.ALLOWED_USERS), 0) or B.get_global().get("auto_chat", 0)
    owner = meta.get("uid") or main
    camp = B.get_camps(owner).get(meta["camp"], {}) if owner else {}
    if not (camp.get("tags") or "").strip() and main and owner != main:   # нет кампании или тегов — у владельца
        camp = B.get_camps(main).get(meta["camp"], {})
    tags = camp.get("tags", "")
    miss = B.camp_check(meta, {"camp_tags": tags})
    if any("описании" in x for x in miss):
        meta["desc"] = (meta.get("desc", "").rstrip() + "\n" + tags).strip()
    if any("названии" in x for x in miss):
        meta["title"], _ = B.camp_dress(meta["title"], meta.get("desc", ""),
                                        {"camp_id": meta["camp"], "camp_tags": tags, "camp_req": {}})
    return tags, miss


def qa_need(meta: dict) -> dict | None:
    """Требования, по которым клип проверят перед выкладкой: с текущими тегами стримера. None — неизвестны."""
    m = dict(meta)
    exp = m.get("expect") or (_legacy_expect(m) if m.get("content") else None)
    if not exp:
        return None
    exp = dict(exp)
    if m.get("camp"):   # теги — текущие у стримера (их могли поменять после нарезки)
        exp["tags"] = _dress(m)[0]
    return {**exp, "title": m.get("title", ""), "desc": m.get("desc", "")}


async def _publish(bot: Bot, cid: str, chat: int):
    f, mf = B.OUTBOX / f"{cid}.mp4", B.OUTBOX / f"{cid}.json"
    if not f.exists():
        await bot.send_message(chat, "Клип уже удалён (старше 7 дней).")
        return
    meta = json.loads(mf.read_text())
    g = B.get_global()
    chan = B.meta_chan(meta)
    if nowhere(meta):   # игра «только Instagram» — не выкладываем никуда
        _give_back(cid)
        _q_save([x for x in _q() if x[0] != cid])
        log.info("%s не выложил: игры в Instagram не идут", cid)
        return
    if meta.get("content") == "movie" and (ban := B.film_banned(clip_film(meta.get("title", "")))):
        # фильм запретили уже после нарезки: клип не выкладываем и слот канала не тратим
        _hold_ban(mf, meta, ban)
        _give_back(cid)
        await bot.send_message(chat, f"🚫 Не выложил «{html.escape(meta.get('title', '')[:60])}»: "
                                     f"«{html.escape(ban)}» в списке /banfilm.", disable_notification=True)
        return
    if meta.get("rights") and not meta.get("rights_ok"):   # уже проверяли: не загружаем второй раз, ждём решения
        return await _rights_stop(bot, chat, cid, meta, mf, {"rights": meta["rights"], "again": True})
    if B.recutting(meta, cid):   # иначе вышли бы оба: и старый, и новый
        mf.write_text(json.dumps({**meta, "approved": False}, ensure_ascii=False))
        _give_back(cid)
        log.info("%s не выложил: клип перерезается", cid)
        return
    if meta.get("camp"):   # условия кампании стримера: без обязательных тегов просмотры не засчитают
        _, miss = _dress(meta)
        if miss:
            mf.write_text(json.dumps(meta, ensure_ascii=False))
            log.info("кампания %s: дописал в описание %s", meta["camp"], ", ".join(miss))
    # у фильмов свои площадки и свои аккаунты TikTok/Instagram (отдельный профиль браузера) — ниши не смешиваются
    side = side_only(meta)
    if not side_ready(meta, chan):   # клип только для соцсети, а она выключена: молча ждёт, на YouTube не уходит
        _give_back(cid)
        _q_save([x for x in _q() if x[0] != cid] + [[cid, chat]])
        log.info("%s ждёт в очереди: %s", cid, side_off(meta, chan))
        return
    plats = _plats(meta, chan)
    if not plats:   # клип только для соцсети, а она сейчас стоит — ждёт её, на YouTube не идёт
        return put_back(cid, chat)
    by_hand = cid in FORCED
    FORCED.discard(cid)
    if not by_hand and to_yt(meta, chan) and yt_held(chan):
        put_back(cid, chat)   # клип шёл следом за тем, который не приняли
        return
    if not by_hand and to_yt(meta, chan) and day_left(chan) == 0:
        put_back(cid, chat)   # на сегодня хватит: повтор после лимита или перезапуска предел не обходит
        return
    if not meta.get("expect") and not meta.get("qa_ok") and not meta.get("done") and meta.get("content"):
        # клип нарезан до появления проверки (в очереди их много, на части — старый неправильный знак):
        # требования берём из текущих настроек того, кто нарезал
        meta.update(expect=_legacy_expect(meta), legacy=True)
    if meta.get("expect") and not meta.get("qa_ok") and not meta.get("done"):
        # проверка по требованиям перед выкладкой: надпись стримера/канала на видео, теги, длина, монтаж
        exp = qa_need(meta)
        if not (qr := verdict.ready(meta, exp)):   # проверили заранее, требования те же — второй раз не нужно
            qr = await asyncio.to_thread(qa.check, f, exp)
            meta["pre"] = verdict.pack(exp, qr)
        if not qr["ok"] and verdict.own_tags(meta):   # не хватало тегов, а чей клип — видно на видео
            qr = verdict.ready(meta, qa_need(meta))
            legacy_forget(cid)
            log.info("%s: клип кампании %s, дописал теги", cid, meta["camp"])
        if meta.get("legacy") and qr["ok"] and not qr.get("ai"):
            # надпись старого клипа не прочитана (ИИ недоступен) — вслепую не выпускаем: в общую пачку,
            # там можно выложить как есть (по кругу в очередь не возвращаем — иначе крутится вечно)
            qr = {**qr, "ok": False, "problems": ["надпись не проверена — ИИ недоступен"]}
        if not qr["ok"] and meta.get("legacy"):
            # старых клипов с ошибкой может быть сотня: не шлём по сообщению на каждый, а копим в одно
            # и сразу освобождаем слот канала — следующий клип выйдет без пропуска
            meta.update(approved=False, qa=qr["problems"])
            mf.write_text(json.dumps(meta, ensure_ascii=False))
            _give_back(cid)
            await _legacy_hold(bot, chat, cid, meta)
            return
        if not qr["ok"]:
            meta.update(approved=False, qa=qr["problems"])
            mf.write_text(json.dumps(meta, ensure_ascii=False))
            _give_back(cid)
            text = (f"🛑 <b>Не выложил «{html.escape(meta['title'][:60])}»</b> — не прошёл проверку:\n"
                    + "\n".join(f"• {html.escape(p)}" for p in qr["problems"])
                    + "\n\nПерережь или выложи как есть.")
            kbd = kb(B.recut_row(cid), [Btn(text="📤 Выложить всё равно", callback_data=f"ui:qa_ok:{cid}")])
            try:
                if qr.get("shot") and len(text) <= 1000:
                    await bot.send_photo(chat, BufferedInputFile(qr["shot"], "qa.jpg"), caption=text, reply_markup=kbd)
                else:
                    await bot.send_message(chat, text, reply_markup=kbd)
            except Exception as e:   # без сообщения клип молча застрял бы — шлём хотя бы текст
                log.warning("qa msg: %s", e)
                try:
                    await bot.send_message(chat, text[:4000], reply_markup=kbd)
                except Exception as e2:
                    log.warning("qa msg fallback: %s", e2)
            return
        meta["qa_ok"] = True
        meta.pop("qa", None)   # прошлые замечания больше не верны
        if not qr.get("ai"):
            meta["qa_note"] = "надписи на видео не проверены — ИИ недоступен"
        mf.write_text(json.dumps(meta, ensure_ascii=False))
    # что идёт сейчас, видно на Главной; вышло — строка в сообщении дня; отдельно пишем только о проблемах
    lines, failed, waiting, limited = [], [], [], 0.0   # waiting — соцсети, которые сейчас не приняли клип
    item = {"id": cid, "t": now_local().strftime("%H:%M"), "icon": B.CHAN_ICON[chan].split()[0], "title": meta["title"],
            "url": "", "plats": [], "marks": []}
    warn, tell = [], False   # tell — владельцу надо проверить самому
    yt_err = ""
    unsure = None   # YouTube: «Опубликовать» нажато, но вышел ли клип — неизвестно

    def save():   # целиком или никак: с битым файлом клип пропал бы из всех списков
        tmp = mf.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False))
        try:
            os.replace(tmp, mf)
        except OSError:   # Windows: файл в этот миг кто-то читает
            shutil.move(tmp, mf) if not mf.exists() else mf.write_text(tmp.read_text())
            tmp.unlink(missing_ok=True)

    async def drop_old():   # перерезка вышла публично — убираем старый ролик; оборвётся — доделаем после перезапуска
        try:
            await B.delete_old_video(bot, chat, meta["drop_old"])
        except Exception as e:
            log.warning("старый ролик: %s", e)
        meta.pop("drop_old")
        save()

    def sent(vid: str):   # до нажатия «Опубликовать»: если бот упадёт сразу после, второй раз не выложит
        meta["yt_sent"] = {"vid": vid, "t": time.time()}
        save()

    async def say(tail: str = "", **kw):
        await bot.send_message(chat, f"<b>{html.escape(meta['title'][:80])}</b>\n" + "\n".join(lines) + tail,
                               disable_web_page_preview=True, **kw)

    async def to_day():
        if item["plats"]:
            try:
                await panel.published(bot, chat, now_local().strftime("%Y-%m-%d"), item, warn)
            except Exception as e:   # клип уже вышел — сбой Telegram не повод считать публикацию упавшей
                log.warning("сообщение дня: %s", e)
    for p in plats:
        if p in meta.get("done", []):   # уже вышло в прошлой попытке (бот упал на следующей площадке)
            lines.append(f"✅ {PLAT_NAMES[p]}: уже отправлял раньше")
            if p == "yt" and meta.get("drop_old"):
                await drop_old()
            continue
        if p != "yt" and meta.get("adult"):
            lines.append(f"⏭ {PLAT_NAMES[p]}: пропустил — клип 18+")
            continue
        if p == "yt" and meta.get("yt_sent"):
            # в прошлый раз «Опубликовать» уже нажали — второй раз не грузим (стримеры запрещают повторы)
            vid, sure = await asyncio.to_thread(_find_sent, chan, meta)
            if not vid:
                unsure = {"vid": meta["yt_sent"].get("vid", ""), "old": True}
                continue
            res = {"ok": True, "url": f"https://youtube.com/shorts/{vid}", "dup": True, "sure": sure}
        elif p == "yt":
            try:
                res = await asyncio.to_thread(ytupload.upload, f, meta["title"], meta["desc"], meta["adult"],
                                              g.get("yt_vis", "PUBLIC"), None, chan, B.OUTBOX / f"{cid}.jpg",
                                              on_publish=sent, **({"rights_ok": True} if meta.get("rights_ok") else {}))
            except Exception as e:   # браузер занят или не открылся
                log.warning("youtube: %s", e)
                res = {"ok": False, "error": str(e)[:300], "published": bool(meta.get("yt_sent"))}
            if not res["ok"] and not res.get("published") and meta.pop("yt_sent", None):
                save()   # «Опубликовать» так и не нажалось — повторять можно
        elif p in meta.get("trying", []):   # бот перезапустился посреди этой площадки
            meta["done"] = meta.get("done", []) + [p]
            save()
            digest.posted(f, p)
            lines.append(f"❓ {PLAT_NAMES[p]}: выкладка оборвалась перезапуском — проверь профиль. "
                         "Повторять этот клип сам не буду.")
            tell = True
            continue
        else:
            meta["trying"] = [p]
            save()
            res = await asyncio.to_thread(social.upload, p, f, meta["desc"], chan)
            meta.pop("trying", None)
            save()
        _log_pub(p, meta["title"], res, meta.get("pattern", ""), meta.get("camp", ""), meta.get("uid") or 0, chan)
        if res.get("thumb_off"):
            await _thumb_off(bot, chat, chan, res)
        if p == "yt" and res.get("rights_seen"):
            verdict.note_rights(cid, meta, res["rights_seen"])
            if not meta.get("rights_ok"):   # владелец уже решил выложить с претензией — трек не трогаем
                await _track_off(bot, chat, meta, res["rights_seen"])
        if p == "yt" and res.get("rights"):   # YouTube сам нашёл чужое до публикации — клип не вышел, канал цел
            return await _rights_stop(bot, chat, cid, meta, mf, res)
        if p == "yt" and res.get("ok"):
            try:   # запоминаем: этот клип этого видео уже на канале — повторно не выкладываем
                B.note_published(meta.get("key", ""), res.get("url", ""))
            except Exception as e:
                log.warning("журнал выложенных клипов: %s", e)
        if res["ok"] and p == "yt" and not res.get("thumb") and not res.get("dup") \
                and (B.OUTBOX / f"{cid}.jpg").exists() and ytapi.available(chan):
            # Studio не приняла обложку — ставим через YouTube API
            try:
                vid = B._yt_id(res.get("url", ""))
                await asyncio.to_thread(ytapi.set_thumbnail, chan, vid, B.OUTBOX / f"{cid}.jpg")
                res["thumb"] = True
            except Exception as e:
                log.warning("ytapi thumbnail: %s", e)
        if res["ok"] and p == "yt" and res.get("dup") and not res.get("sure") \
                and meta.get("replace"):
            rep = meta.pop("replace")
            await bot.send_message(chat, "ℹ️ Исправленный клип вышел, но публичный ли он — не проверил, поэтому "
                                         f"старый оставил. Удалить вручную: https://youtube.com/shorts/{rep.get('vid', '')}")
        if res["ok"] and p == "yt" and meta.get("replace"):
            rep = meta.pop("replace")
            if not res.get("private_fallback") and g.get("yt_vis", "PUBLIC") == "PUBLIC":
                # перерезка: исправленный вышел публично — теперь убираем старый ролик с неправильным знаком
                meta["drop_old"] = rep   # удаляем ниже, когда на диске уже есть отметка «вышел»
            else:   # новый не публичный — старый не трогаем, иначе пропадут просмотры
                await bot.send_message(chat, "ℹ️ Исправленный клип вышел не публично — старый оставил. "
                                             f"Удалить вручную: https://youtube.com/shorts/{rep.get('vid', '')}")
        if p != "yt" and (res["ok"] or res.get("unsure")):   # «Старые клипы» второй раз его туда не пошлют
            digest.posted(f, p)
        if res["ok"]:
            meta["done"] = meta.get("done", []) + [p]   # сразу на диск: после сбоя повтор эту площадку пропустит
            save()
            if p == "yt" and meta.get("drop_old"):
                await drop_old()
            note = " (18+ не нашёл — загрузил приватно)" if res.get("private_fallback") else ""
            if res.get("dup"):
                note += " · уже был на канале (прошлая попытка всё же вышла) — повтор не загружал"
            elif p == "yt":
                note += " · с обложкой" if res.get("thumb") else (
                    f" · ⚠️ без обложки: Studio пишет «{html.escape(res['thumb_why'])}»" if res.get("thumb_why")
                    else " · ⚠️ обложка не встала — YouTube взял кадр из видео")
                note += " · ⚠️ без описания" if res.get("no_desc") else ""
            lines.append(f"✅ {PLAT_NAMES[p]}: {res.get('url') or 'готово'}{note}")
            item["plats"].append(PLAT_NAMES[p])
            item["url"] = item["url"] or res.get("url") or ""
            if res.get("private_fallback"):
                item["marks"].append("18+ не нашёл — загрузил приватно")
            if res.get("rights_unknown"):
                item["marks"].append("права YouTube проверить не успел")
            if res.get("no_desc"):
                item["marks"].append("без описания")
            if p == "yt" and not res.get("thumb") and not res.get("dup"):
                item["marks"].append("без обложки")
                if res.get("thumb_why"):
                    warn.append(f"⚠️ Обложки: Studio пишет «{html.escape(res['thumb_why'])}»")
            if _broken_at(p, chan):   # проба удалась
                unbreak(p, chan)
                lines.append(f"▶️ {PLAT_NAMES[p]} снова работает — включил обратно.")
                warn.append(f"▶️ {plat_label(_plat_key(p, chan))} снова работает — включил обратно.")
        elif p != "yt" and not res.get("limit"):
            # Instagram/TikTok упал: площадку выключаем до починки и пишем ОДИН раз, а не под каждым клипом.
            # Клип при этом не «застревает» — YouTube отработал как обычно.
            log.warning("%s: %s (снимок: %s)", p, res.get("error"), res.get("shot"))
            if res.get("unsure"):   # клип мог выйти: второй раз его туда не отправляем, следующая проба — другим
                meta["done"] = meta.get("done", []) + [p]
                mf.write_text(json.dumps(meta, ensure_ascii=False))
                lines.append(f"❓ {PLAT_NAMES[p]}: публикацию не подтвердил — проверь профиль. "
                             "Повторять этот клип сам не буду.")
                tell = True
            else:
                waiting.append(p)
            if mark_broken(p, res.get("error", ""), chan):
                await bot.send_message(
                    chat, f"⏸ <b>{plat_label(_plat_key(p, chan))} выключен.</b>\n{html.escape(plain_error(p, res.get('error', '')))}\n\n"
                          f"YouTube работает как обычно. Сам попробую снова через {PROBE_H} ч одним клипом: "
                          "получится — включу обратно. Не хочешь ждать — нажми кнопку.",
                    reply_markup=kb([Btn(text=f"▶️ Включить {PLAT_NAMES[p]} снова", callback_data=f"ui:plat_on:{p}:{chan}")]))
        elif p == "yt" and res.get("published"):
            unsure = {"vid": res.get("draft_id", "")}
        else:
            failed.append(p)
            yt_err = res["error"] if p == "yt" else yt_err
            limited = res.get("limit") or limited
            why = res["error"] if res.get("limit") else plain_error(p, res["error"])
            if not res.get("limit") and "Черновик остался" in res["error"]:
                why += " Черновик остался" + res["error"].split("Черновик остался", 1)[1]
            lines.append(f"{'⏳' if res.get('limit') else '❌'} {PLAT_NAMES[p]}: {html.escape(why)}")
    await to_day()
    if unsure:
        meta["approved"] = False
        save()
        if unsure.get("old"):   # в этот раз ничего не загружали
            _give_back(cid)
        link = f" Ролик должен быть здесь: https://youtube.com/shorts/{unsure['vid']}" if unsure["vid"] else ""
        lines.append("❓ YouTube не подтвердил публикацию — клип мог выйти." + link)
        await say("\n\nПосмотри на канале и нажми кнопку. Сам второй раз не выложу.", reply_markup=kb(
            [Btn(text="✅ Уже вышел", callback_data=f"ui:sent_ok:{cid}"),
             Btn(text="📤 Не вышел — выложить", callback_data=f"ui:sent_no:{cid}")]))
        return
    if waiting and not failed and side:   # клип только для соцсети: не теряем, ждёт следующей пробы
        _give_back(cid)
        _q_save([x for x in _q() if x[0] != cid] + [[cid, chat]])
        log.info("%s: %s не принял клип — вернул в очередь", cid, ", ".join(waiting))
        if tell:
            await say()
        return
    if failed and limited and failed == ["yt"] and sched_mode() == "waves":
        # лимит YouTube при равномерной выкладке: клип первым обратно в очередь своего канала,
        # канал ждёт снятия лимита, второй канал продолжает выходить
        mf.write_text(json.dumps(meta, ensure_ascii=False))
        _q_save([[cid, chat]] + [x for x in _q() if x[0] != cid])
        _give_back(cid)
        pos = next((k for k, x in enumerate(chan_queue(chan), 1) if x[0] == cid), 1)
        await say(f"\n\n🗓 Вернул в очередь {B.CHAN_ICON[chan]}: {pos}-й, "
                  f"выйдет после снятия лимита (~{eta(chan, pos)}).")
        return
    if failed and limited and failed == ["yt"]:   # только лимит — откладываем, бот сам повторит
        mf.write_text(json.dumps(meta, ensure_ascii=False))
        rq = [x for x in _retry_load() if x[0] != cid] + [[cid, chat, limited + 60]]
        store.write_json(RETRYQ, rq)
        await say(f"\n\n🗓 Отложенных клипов: {len(rq)}.", disable_notification=True)
        return
    if "yt" in failed and not limited:
        # клип возвращаем в очередь, а канал пробуем снова сами: чаще всего сбой Studio разовый
        stopped = yt_stopped(chan)
        login = bool(stopped) or any(x in yt_err.lower() for x in ("не выполнен вход", "не тот канал"))
        fresh = not stopped and mark_broken("yt", yt_err, chan)
        if not login:
            meta["yt_tries"] = int(meta.get("yt_tries") or 0) + 1
        if meta.get("yt_tries", 0) >= YT_TRIES:   # дело, видимо, в самом клипе — остальных не держим
            meta.update(approved=False)
            meta.pop("yt_tries")
            save()
            _give_back(cid)
            return await say(f"\n\nYouTube не принял клип {YT_TRIES} раза, сам больше не пробую. "
                             "Клип не удалён — реши кнопкой ниже.", reply_markup=B.yt_kb(cid, meta["adult"]))
        save()
        put_back(cid, chat)
        log.info("%s: YouTube не принял — вернул в очередь (%s)", cid, yt_held(chan))
        if fresh or stopped or by_hand:
            tail = (f"\n\n🗓 Вернул в очередь. {stopped[0].upper() + stopped[1:]} — остальные клипы канала ждут."
                    if stopped else f"\n\n🔁 Вернул в очередь. Попробую снова сам: {_fmt_ts(next_probe('yt', chan))}.")
            row = [Btn(text="🔑 Войти (окно на ПК)", callback_data=f"ytlogin:{chan}")] \
                if login and not ytupload.paused(chan) else []
            if not stopped:
                row.append(Btn(text="▶️ Не ждать", callback_data=f"ui:plat_on:yt:{chan}"))
            await say(tail, reply_markup=kb(row) if row else None)
        return
    if failed:
        mf.write_text(json.dumps(meta, ensure_ascii=False))
        markup = B.yt_kb(cid, meta["adult"])
        await say("\n\nКлип не удалён, но сам больше не выйдет. Повтори кнопкой ниже.", reply_markup=markup)
    else:
        # кнопка «🔁 Перерезать» под клипом должна работать и после выхода: исходник и ссылка на ролик
        yt_url = next((ln.split(": ", 1)[1].split(" ")[0] for ln in lines if ln.startswith("✅ YouTube: http")), "")
        try:
            srccache.save_recut(cid, {k: meta.get(k) for k in ("src_url", "src_tg", "src_name", "title", "key", "chan")}
                                | {"yt_url": yt_url})
        except Exception as e:
            log.warning("recut info: %s", e)
        if left := social_left(meta, chan):   # YouTube вышел, а соцсеть стоит — клип ждёт её, а не пропадает
            meta["only"] = left
            save()
            _q_save([x for x in _q() if x[0] != cid] + [[cid, chat]])
            log.info("%s ждёт только соцсеть: %s", cid, ", ".join(left))
            if tell:
                await say()
            return
        OUT.add(cid)
        f.unlink(missing_ok=True)
        mf.unlink(missing_ok=True)
        (B.OUTBOX / f"{cid}.jpg").unlink(missing_ok=True)
        pieces.drop(cid)
        if tell or not item["plats"]:   # надо проверить профиль или клип не вышел нигде — об этом говорим
            await say()


async def _thumb_off(bot: Bot, chat: int, chan: str, res: dict):
    """Studio несколько раз подряд не взяла обложку — один раз показываем владельцу почему."""
    why = f"Studio пишет: «{html.escape(res['thumb_why'])}». " if res.get("thumb_why") else ""
    text = (f"🖼 <b>{B.CHAN_ICON[chan]}: YouTube не принимает обложки</b>\n{why}Скорее всего, канал не подтверждён "
            "по телефону. Открой youtube.com/verify под этим каналом. Клипы выходят как обычно, обложку "
            "снова попробую через сутки.")
    try:
        await bot.send_photo(chat, BufferedInputFile(Path(res["thumb_off"]).read_bytes(), "studio.png"), caption=text)
    except Exception as e:   # снимка нет или Telegram его не взял
        log.warning("снимок обложки: %s", e)
        try:
            await bot.send_message(chat, text)
        except Exception as e2:
            log.warning("сообщение про обложки: %s", e2)


# ---------- автопилот ----------

def is_live(login: str) -> bool:
    try:
        r = subprocess.run(["streamlink", "--json", f"https://www.twitch.tv/{login}"],
                           capture_output=True, text=True, timeout=60)
        return bool(json.loads(r.stdout or "{}").get("streams"))
    except Exception:
        return False


class _Ctx:
    """Подделка под сообщение, чтобы запустить живой режим без команды /live."""
    def __init__(self, bot: Bot, chat: int):
        self.bot, self.chat, self.from_user = bot, SimpleNamespace(id=chat), SimpleNamespace(id=chat)

    async def answer(self, text, **kw):
        return await self.bot.send_message(self.chat.id, text, **kw)


async def autopilot(bot: Bot):
    while True:
        await asyncio.sleep(180)
        try:
            g = B.get_global()
            names = g.get("auto_list") or []
            chat = g.get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
            if g.get("auto_on") != "on" or not names or not chat:
                continue
            cur = AUTO["key"]
            if any(k != cur for k in B.LIVE):      # идёт эфир, запущенный вручную — не мешаем
                continue
            if cur in B.LIVE and B.LIVE[cur].live_since:   # текущий стример ещё в эфире
                continue
            found = None
            for n in names:
                if await asyncio.to_thread(is_live, n):
                    found = n
                    break
            if not found:
                continue
            src = live.parse_source(found)
            if not src or (cur == src["key"] and cur in B.LIVE):
                continue
            if cur in B.LIVE:
                B.stop_live(cur)
            await bot.send_message(chat, f"🤖 Автопилот: <b>{html.escape(found)}</b> в эфире — начинаю резать.")
            await B.start_live(_Ctx(bot, chat), bot, src)
            AUTO["key"] = src["key"]
        except Exception:
            log.exception("autopilot")


# ---------- экраны ----------

EARN_LAST = cfg.DATA_DIR / "earn_last.json"   # итог последнего расчёта заработка: {"total", "ts"}


def _chan_line(ch: str, q: list) -> str:
    n = len(chan_queue(ch, q))
    g = B.get_global()
    lim = ytupload.limit_until(ch)
    if g.get(f"pause_{ch}") == "on":
        when = "⏸ пауза"
    elif lim:
        when = f"лимит до {_fmt_ts(lim)}"
    elif not n:
        when = "очередь пуста"
    else:
        when = f"след. в {eta(ch, 1)}"
    return f"{B.CHAN_ICON[ch]}: в очереди {n} · {when}"


def daily_summary() -> str:
    """Сводка дня: сколько вышло, что в очереди, какие площадки выключены. Деньги — в 💵 Деньги."""
    q = _q()
    lines = ["📊 <b>Итог дня</b>", f"✅ Вышло на YouTube сегодня: {_published_today()}"]
    if n := _fixed_today():
        lines.append(f"🏷 Исправлены теги: {n}")
    lines += [_chan_line(ch, q) for ch in ("game", "kino")]
    exp = store.read_json(EXPIRED, {}) or {}
    if exp.get("day") == now_local().strftime("%Y-%m-%d") and exp.get("n"):
        lines.append(f"🗑 Устарели и удалены: {exp['n']}")
    off = broken()
    if off:
        lines.append("⏸ Не работают, пробую снова сам: " + ", ".join(plat_label(p) for p in off))
    try:
        last = store.read_json(EARN_LAST, {}) or {}
        if last.get("total"):
            day = datetime.fromtimestamp(last["ts"], now_local().tzinfo).strftime("%d.%m")
            lines.append(f"💵 Заработок: {int(last['total']):,} ₽".replace(",", " ") + f" (посчитано {day})")
    except Exception:
        pass
    return "\n".join(lines)


def _yt_today() -> list[dict]:
    """Удачные записи журнала по YouTube за сегодня (по местному времени): и выходы, и правки тегов."""
    start = now_local().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    out = []
    try:
        with PUBLOG.open(encoding="utf-8") as f:
            for ln in f:
                try:
                    x = json.loads(ln)
                except ValueError:
                    continue
                if x.get("ok") and x.get("plat") == "yt" and x.get("ts", 0) >= start:
                    out.append(x)
    except OSError:
        pass
    return out


def _published_today() -> int:
    """Сколько роликов вышло сегодня. Правка тегов старого ролика (/campfix, fixed) — не выход."""
    return sum(1 for x in _yt_today() if not x.get("fixed"))


def _fixed_today() -> int:
    """У скольких роликов сегодня исправлены теги; один ролик — один раз. changed=False — теги и так были верные."""
    return len({x.get("url") for x in _yt_today() if x.get("fixed") and x.get("changed", True)})


def _next_wave() -> str:
    if sched_mode() == "now":
        return "сразу после одобрения"
    times, n, gap = wave_cfg()
    now = now_local()
    w = pubsched.current_wave(now, times, n, gap)
    if w is not None:
        return f"идёт волна {w.strftime('%H:%M')}"
    nxt = min(t for t in pubsched._starts(now, times, back=0, ahead=2) if t > now)
    return f"в {nxt.strftime('%H:%M')}" + ("" if nxt.date() == now.date() else " завтра")


def _no_tags(title: str) -> str:
    return re.sub(r"\s*#\S*", "", title).strip() or title


def _soon(q: list, limit: int = 5) -> list[str]:
    """Ближайшие выходы на YouTube обоих каналов по времени: «19:00 🎮 название»."""
    if sched_mode() == "now":
        return []
    g, out = B.get_global(), []
    for ch, icon in B.CHAN_ICON.items():
        if g.get(f"pause_{ch}") == "on" or ytupload.paused(ch):
            continue
        mine = chan_queue(ch, q)[:limit]
        plan = plan_times(ch, len(mine))
        out += [(t, icon.split()[0], c) for t, (c, _) in zip(plan, mine)]
    out.sort(key=lambda x: x[0])
    return [f"{_fmt_ts(t.timestamp())} {icon} {html.escape(_no_tags(_meta(c).get('title') or c)[:40])}" for t, icon, c in out[:limit]]


def home_view():
    """Главный экран: что происходит, что требует решения, и все разделы в одно нажатие."""
    g, st = B.get_global(), B.STATE
    run = st.get("job")
    lines = ["🏠 <b>Главная</b>", ""]
    if run:
        stage = html.escape(re.sub("<[^>]+>", "", st.get("stage") or "начинаю"))[:50]
        lines.append(f"✂️ <b>Режу:</b> {html.escape((run.get('label') or run.get('channel') or '')[:40])}\n"
                     f"      └ {stage}")
    else:
        lines.append("✂️ Сейчас ничего не режу — пришли ссылку или файл")
    if B.queue.qsize():
        names = [html.escape((j.get("label") or j.get("channel") or "видео")[:30]) for j in list(B.queue._queue)[:3]]
        lines.append(f"⏳ Ждут нарезки: <b>{B.queue.qsize()}</b> · {', '.join(names)}"
                     + ("…" if B.queue.qsize() > 3 else ""))
    if B.LIVE:
        lines.append("🔴 Эфир: " + ", ".join(html.escape(x.label) for x in B.LIVE.values()))
    lines.append(f"🚀 Автопилот: {'<b>включён</b>' if g.get('auto_on') == 'on' else 'выключен'}")
    q = _q()
    lines += ["", f"📤 <b>Публикация</b> · сегодня вышло: {_published_today()} · волна {_next_wave()}",
              *(x for ch in B.CHAN_ICON for x in (_chan_line(ch, q), side_line(ch, q)) if x)]
    if PUBLISHING["cid"]:
        lines.append(f"⬆️ <b>Выкладываю:</b> {html.escape(_meta(PUBLISHING['cid']).get('title', 'клип')[:50])}")
    if (soon := _soon(q)):
        lines += ["", "🗓 <b>Скоро выйдут</b>", *soon]
    e = store.read_json(EARN_LAST, {}) or {}
    if e.get("ts"):
        lines += ["", f"💵 Заработано: <b>{int(e.get('total', 0)):,} ₽</b>".replace(",", " ")
                  + f" <i>(посчитано {_ago(e['ts'])} назад)</i>"]
    rc = ready_clips()
    todo, rows = [], []
    if app := cards.app_btn():
        rows.append([app])
    if (n := sum(1 for x in rc if x[2] == "wait")):
        todo.append(f"✋ {n} клип(ов) ждут твоего «выложить»")
        rows.append([Btn(text=f"✅ Выложить все {n}", callback_data="ui:q_pub"),
                     Btn(text="👀 Посмотреть", callback_data="ui:queue")])
    if (n := sum(1 for x in rc if x[2] == "ask")):
        todo.append(f"❓ {n} клип(ов) — не прошли проверку или могли уже выйти")
        if len(rows) == bool(app):
            rows.append([Btn(text="👀 Посмотреть", callback_data="ui:queue")])
    if (n := sum(1 for x in rc if x[2] == "adult")):
        todo.append(f"🔞 {n} клип(ов) 18+ — выложить или нет")
        if len(rows) == bool(app):
            rows.append([Btn(text="👀 Решить", callback_data="ui:queue")])
    todo += [f"🛑 {ytupload.CHANNELS[c]['name']}: загрузки на паузе" for c in ytupload.CHANNELS if ytupload.paused(c)]
    if todo:
        lines += ["", "⚠️ <b>Нужно твоё решение</b>", *todo]
    rows += [[Btn(text="✂️ Нарезать", callback_data="ui:cut"), Btn(text="🚀 Автопилот", callback_data="ui:auto")],
             [Btn(text="🗓 Очередь", callback_data="ui:queue"), Btn(text="💵 Деньги", callback_data="ui:money")],
             [Btn(text="📤 Публикация", callback_data="ui:pub"), Btn(text="🎨 Настройки", callback_data="ui:set")],
             [Btn(text="⚙️ Ещё", callback_data="ui:more"), Btn(text="❓ Помощь", callback_data="ui:help"),
              Btn(text="🔄", callback_data="ui:home")]]
    return "\n".join(lines), kb(*rows)


def money_view(uid: int):
    camps, active = B.get_camps(uid), B.get_settings(uid).get("camp_id", "")
    e = store.read_json(EARN_LAST, {}) or {}
    lines = ["💵 <b>Деньги</b>", ""]
    if e.get("ts"):
        lines.append(f"Последний расчёт: <b>{int(e.get('total', 0)):,} ₽</b>".replace(",", " ")
                     + f" ({_ago(e['ts'])} назад)")
    else:
        lines.append("Заработок ещё не считали.")
    lines.append("")
    if camps:
        lines.append("Стримеры:")
        lines += [f"{'✅' if cid == active else '•'} {html.escape(c['name'])} — {html.escape(c.get('tags') or 'без тегов')}"
                  for cid, c in camps.items()]
        lines.append("<i>✅ — чьи теги ставятся на новые клипы игр (бот и сам узнаёт стримера по нику).</i>")
    else:
        lines.append("Кампаний нет — добавь стримера.")
    return "\n".join(lines), kb(
        [Btn(text="💵 Посчитать заработок", callback_data="ui:earn")],
        [Btn(text="🏷 Проверить теги", callback_data="ui:campfix"),
         Btn(text="🧹 Дубли", callback_data="dup:scan")],
        [Btn(text="🔎 Проверить канал: теги и надписи", callback_data="ui:audit")],
        [Btn(text="💰 Стримеры и условия", callback_data="ui:camps")])


def more_view():
    return ("⚙️ <b>Ещё</b>\n\n🎬 <b>Контент</b> — подборки и прошедшие стримы\n"
            "📊 <b>Канал</b> — статистика и теневой бан\n🛠 <b>Бот</b> — хранилище, проверки, обновление"), kb(
        [Btn(text="🎞 Подборки", callback_data="ui:digest"), Btn(text="🌙 Прошедшие стримы", callback_data="ui:vod")],
        [Btn(text="📊 Статистика", callback_data="ui:stats"), Btn(text="💾 Хранилище", callback_data="ui:store")],
        [Btn(text="🕵️ 🎮 Теневой бан", callback_data="ui:shadow:game"),
         Btn(text="🕵️ 🎥 Теневой бан", callback_data="ui:shadow:kino")],
        [Btn(text="🧪 Самопроверка", callback_data="ui:selftest"), Btn(text="🧪 Проверка YouTube", callback_data="ui:livetest")],
        [Btn(text="🔄 Обновить бота", callback_data="ui:update"), Btn(text="🛑 Остановить", callback_data="ui:stop")],
        [back()])


def store_view():
    items = srccache.listing()
    gb = sum(x["bytes"] for x in items) / 2 ** 30
    text = (f"💾 <b>Хранилище скачанных видео</b>\n\nЗанято {gb:.1f} из {srccache.MAX_GB:.0f} ГБ · "
            f"держу {srccache.KEEP_DAYS:g} дн. после последнего использования.\n"
            "Повторная нарезка отсюда — без скачивания и без нового распознавания речи; уже нарезанные моменты "
            "не повторяются.\n")
    rows = []
    for i, x in enumerate(items[:10], 1):
        age = (time.time() - x["ts"]) / 86400
        text += (f"\n{i}. {html.escape(x['title'][:45])} — {x['bytes'] / 2 ** 20:.0f} МБ, "
                 f"{'сегодня' if age < 1 else f'{age:.0f} дн. назад'}, нарезано кусков: {x['used']}")
        row = [Btn(text=f"{i}. 🗑", callback_data=f"ui:src_del:{x['key']}")]
        if x["origin"]:
            row.insert(0, Btn(text=f"{i}. ✂️ ещё клипы", callback_data=f"ui:src_more:{x['key']}"))
        rows.append(row)
    if not items:
        text += "\nПусто."
    elif len(items) > 10:
        text += f"\n… и ещё {len(items) - 10}"
    return text, kb(*rows, [back("more")])


def vod_view():
    on = B.get_global().get("vod_auto") == "on"
    names = B.vod_logins()
    text = ("🌙 <b>Прошедшие стримы</b> (Twitch и YouTube) — режу запись эфира, который уже закончился: читаю чат записи, "
            "нахожу самые яркие моменты и монтирую их (по " + str(B.cfg.NIGHT_CLIPS) + " клипов).\n\n"
            f"🤖 Сам после каждого стрима: <b>{'включено' if on else 'выключено'}</b> — раз в 20 минут смотрю, "
            "не закончился ли эфир у стримеров ниже.\n\n"
            "Стримеры (кампании и автопилот): " + (", ".join(html.escape(n) for n in names) or "нет"))
    rows = [[Btn(text=f"▶️ {n.replace('yt:', '▶ YouTube ')} — последний стрим", callback_data=f"ui:vod_go:{n}")]
            for n in names[:8] if len(f"ui:vod_go:{n}".encode()) <= 64]
    if len(names) > 1:
        rows.append([Btn(text="▶️ Все по очереди", callback_data="ui:vod_go:*")])
    rows += [[Btn(text=("⏸ Не резать самому" if on else "🤖 Резать самому после стрима"),
                  callback_data="ui:vod_toggle")], [back("more")]]
    return text, kb(*rows)


def auto_view():
    g = B.get_global()
    on = g.get("auto_on") == "on"
    names = g.get("auto_list") or []
    mode = B.YT_LABELS.get(g.get("yt_mode", "off"), "")
    text = ("🚀 <b>Автопилот</b>\n\nСам следит за стримерами из списка: как только начинается эфир — режу "
            "яркие моменты по всплескам чата и присылаю клипы сюда.\n\n"
            f"Статус: <b>{'🟢 включён' if on else '⚪️ выключен'}</b>\n"
            f"Публикация клипов: <b>{html.escape(mode)}</b> (меняется в 📤 Публикации)\n"
            "Стримеры: " + (", ".join(f"<b>{html.escape(n)}</b>" for n in names) or "список пуст"))
    rows = [[Btn(text=("⏸ Выключить" if on else "▶️ Включить"), callback_data="ui:auto_toggle")]]
    rows += [[Btn(text=f"❌ {n}", callback_data=f"ui:auto_del:{n}")] for n in names]
    rows += [[Btn(text="➕ Добавить стримера", callback_data="ui:auto_add")], [back()]]
    return text, kb(*rows)


def cut_view(uid: int):
    st = B.get_settings(uid)
    pick = st.get("confirm") == "on"
    text = ("✂️ <b>Нарезать</b>\n\n"
            "<b>1.</b> Пришли ссылку (YouTube, Twitch, TikTok…) или видеофайл до 2 ГБ.\n"
            "<b>2.</b> Тип — игра или фильм — определю сам. Ошибся — поправь кнопкой под «Принял!».\n"
            "<b>3.</b> Готовые клипы придут сюда, а одобренные встанут в волну публикации.\n\n"
            "<i>В подписи можно: <code>5</code> — сколько клипов, <code>1:20-2:05</code> — только этот кусок, "
            "<code>фильм</code> — резать как фильм, <code>сезон</code> — целый сезон одним видео. Несколько ссылок одним сообщением — по очереди.</i>\n\n"
            "<b>Как выбирать моменты:</b>")
    return text, kb([Btn(text=("✅ " if not pick else "") + "⚡ Сам, сразу монтаж", callback_data="ui:s:confirm:off"),
                     Btn(text=("✅ " if pick else "") + "👀 Покажи, выберу я", callback_data="ui:s:confirm:on")],
                    [Btn(text="🧪 Пробная нарезка (без выкладки)", callback_data="test:menu")],
                    [Btn(text="💾 Уже скачанные видео", callback_data="ui:store"),
                     Btn(text="🎨 Настройки", callback_data="ui:set")],
                    [back()])


def digest_view():
    t, k = B.digest_text(), B.digest_kb()
    return t, InlineKeyboardMarkup(inline_keyboard=k.inline_keyboard + [[back("more")]])


def pub_view():
    g = B.get_global()
    plats = [p for p in g.get("platforms") or [] if allowed(p, "game")] or ["yt"]
    kplats = g.get("platforms_kino") or ["yt"]
    mode = g["yt_mode"]
    sched = sched_mode()
    text = ("📤 <b>Куда и как выкладывать</b>\n\n"
            f"Режим: {B.YT_LABELS[mode]} · {SCHED_LABELS[sched]}\n"
            "🎮 игры → " + " + ".join(PLAT_NAMES[p] for p in plats) + "\n"
            "🎥 фильмы → " + " + ".join(PLAT_NAMES[p] for p in kplats)
            + (wave_line() if sched == "waves" else kino_day_line()))
    off = [(p, ch, t) for ch, pp in (("game", plats), ("kino", kplats)) for p in ("ig", "tt")
           if p in pp and (t := next_probe(p, ch))]
    if off:
        text += "\n\n" + "\n".join(f"⏸ {plat_label(_plat_key(p, ch))} не работает после сбоя, "
                                    + (f"проба — {_fmt_ts(t)}" if t > time.time() else "пробую следующим клипом")
                                    for p, ch, t in off)
    modes = [Btn(text=("✅ " if mode == k else "") + v, callback_data=f"ui:g:yt_mode:{k}")
             for k, v in (("off", "выкл"), ("button", "на проверку"), ("auto", "сразу"))]
    pl = [Btn(text="🎮 " + ("✅" if p in plats else "◻️") + n, callback_data=f"ui:plat:{p}") for p, n in PLAT_NAMES.items()
          if allowed(p, "game")]
    kpl = [Btn(text="🎥 " + ("✅" if p in kplats else "◻️") + n, callback_data=f"ui:platk:{p}")
           for p, n in PLAT_NAMES.items()]
    sc = [Btn(text=("✅ " if sched == k else "") + v, callback_data=f"ui:g:sched:{k}") for k, v in SCHED_LABELS.items()]
    waves = wave_rows() if sched == "waves" else []
    again = [Btn(text=f"▶️ Включить {plat_label(_plat_key(p, ch))} сейчас", callback_data=f"ui:plat_on:{p}:{ch}")
             for p, ch, _ in off]
    app = cards.on()
    look = [Btn(text="🎬 Клипы на решение: " + ("одним окном" if app else "все в чат"),
                callback_data=f"ui:g:cards:{'off' if app else 'on'}")]
    return text, kb(modes, look, pl, kpl, *([b] for b in again), sc, *waves, *([kino_day_row()] if "yt" in kplats else []),
                    [Btn(text="🔑 Аккаунты и доступ", callback_data="ui:accounts"),
                     Btn(text="📲 Старые клипы", callback_data="ui:repost")],
                    [Btn(text="❓ Что здесь что", callback_data="ui:help_pub"), back()])


def _near(steps, cur, d):
    i = min(range(len(steps)), key=lambda k: abs(steps[k] - cur))
    return steps[max(0, min(len(steps) - 1, i + d))]


def kino_day_line() -> str:
    cap = day_cap("kino")
    return f"\n🎥 Кино на YouTube: не больше {cap} в сутки" if cap else ""


def kino_day_row() -> list:
    cur = day_cap("kino")
    return [Btn(text=("✅ " if cur == n else "") + (f"🎥 {n}/д" if n else "🎥 все"),
                callback_data=f"ui:g:kino_day:{n}") for n in KINO_DAYS]


def wave_line() -> str:
    times, n, gap = wave_cfg()
    return (f"\n🌊 Волны: {pubsched.fmt_times(times)} — в каждую по {n} на канал, шаг {gap} мин "
            f"({pubsched.per_day(times, n)} в сутки на канал)" + kino_day_line())


def wave_rows() -> list:
    times, n, gap = wave_cfg()
    cur = pubsched.enc_times(times)
    ps = pubsched.TIME_PRESETS
    nxt = ps[(ps.index(cur) + 1) % len(ps)] if cur in ps else ps[0]
    return [[Btn(text=f"🕐 {pubsched.fmt_times(times)} ▸ сменить", callback_data=f"ui:g:waves:{nxt}")],
            [Btn(text="➖", callback_data=f"ui:g:wave_n:{_near(pubsched.N_STEPS, n, -1)}"),
             Btn(text=f"{n} за волну", callback_data="ui:noop"),
             Btn(text="➕", callback_data=f"ui:g:wave_n:{_near(pubsched.N_STEPS, n, 1)}")],
            [Btn(text="➖", callback_data=f"ui:g:wave_gap:{_near(pubsched.GAP_STEPS, gap, -1)}"),
             Btn(text=f"шаг {gap} мин", callback_data="ui:noop"),
             Btn(text="➕", callback_data=f"ui:g:wave_gap:{_near(pubsched.GAP_STEPS, gap, 1)}")]]


def accounts_view():
    g = B.get_global()
    vis = [Btn(text=("✅ " if g["yt_vis"] == k else "") + v, callback_data=f"ui:g:yt_vis:{k}")
           for k, v in B.VIS_LABELS.items()]
    return ("🔑 <b>Аккаунты и доступ</b>\n\nВход — один раз, на ПК откроется окно. Ниже — кто увидит ролики на YouTube.",
            kb([Btn(text="🔑 YouTube: Игры", callback_data="ytlogin:game"),
                Btn(text="🔑 YouTube: Кино", callback_data="ytlogin:kino")],
               [Btn(text="🔑 🎮 TikTok", callback_data="ui:login:tt:game"),
                Btn(text="🔑 🎮 Instagram", callback_data="ui:login:ig:game")],
               [Btn(text="🔑 🎥 TikTok", callback_data="ui:login:tt:kino"),
                Btn(text="🔑 🎥 Instagram", callback_data="ui:login:ig:kino")],
               [Btn(text=("✅ " if ytapi.available("game") else "🔌 ") + "API: 🎮 Игры", callback_data="ui:apilogin:game"),
                Btn(text=("✅ " if ytapi.available("kino") else "🔌 ") + "API: 🎥 Кино", callback_data="ui:apilogin:kino")],
               vis, [Btn(text="🔎 Проверить входы", callback_data="ui:logins"), back("pub")]))


def _link_opens(vid: str) -> bool:
    """Ролик с этим id открывается по ссылке — значит, это уже не черновик."""
    import urllib.request
    try:
        with urllib.request.urlopen("https://www.youtube.com/oembed?format=json&url="
                                    f"https://www.youtube.com/watch?v={vid}", timeout=20) as r:
            return r.status == 200
    except Exception as e:
        log.info("ролик %s по ссылке не открылся: %s", vid, e)
        return False


def _find_sent(chan: str, meta: dict) -> tuple[str, bool]:
    """Клип, у которого уже нажали «Опубликовать»: (id ролика, точно ли он публичный). Пусто — не нашли."""
    from . import earn
    vid = meta["yt_sent"].get("vid", "")
    old = (meta.get("replace") or {}).get("vid", "")   # ролик, который этот клип заменяет, — не он сам
    want = "" if vid else earn.title_key(meta.get("title", ""))
    if want and earn.is_generic(want):   # общие названия у разных клипов одинаковые
        want = ""
    try:
        from yt_dlp import YoutubeDL
        url = f"https://www.youtube.com/channel/{ytupload.CHANNELS[chan]['id']}/shorts"
        with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": 30, "skip_download": True}) as y:
            for e in y.extract_info(url, download=False).get("entries") or []:
                if e.get("id") and e["id"] != old and (e["id"] == vid or want and earn.title_key(e.get("title")) == want):
                    return e["id"], True
    except Exception as e:
        log.warning("проверка дубля: %s", e)
    return (vid, False) if vid and _link_opens(vid) else ("", False)


def repost_view():
    items = [i for i in digest.pending(14) if not i.get("adult")]
    n = {ch: {p: sum(1 for i in items if (i["content"] == "movie") == (ch == "kino") and p not in i.get("posted", []))
              for p in ("ig", "tt") if allowed(p, ch)} for ch in ("game", "kino")}
    text = ("📲 <b>Старые клипы → Instagram / TikTok</b>\n\n"
            "Бот хранит копии нарезанных клипов 14 дней. Их можно выложить в соцсети, даже если на YouTube "
            "они уже вышли. Одно нажатие — 5 лучших клипов (Instagram и TikTok режут охват аккаунтам, "
            "которые заливают пачками). Каждый клип уходит один раз, 18+ не трогаем. Выходят по расписанию "
            "из 📤 Публикации.\n\n"
            f"🎮 игры: TikTok {n['game']['tt']}\n"
            f"🎥 фильмы: Instagram {n['kino']['ig']}, TikTok {n['kino']['tt']}\n\n"
            "Сначала войди в нужный аккаунт кнопкой «🔑» в Публикации.")
    rows = [[Btn(text=f"{'🎮' if ch == 'game' else '🎥'} → {PLAT_NAMES[p]} ({n[ch][p]})",
                 callback_data=f"ui:repost_go:{ch}:{p}") for p in ("ig", "tt") if allowed(p, ch)] for ch in ("game", "kino")]
    return text, kb(*rows, [Btn(text="⬅️ Назад", callback_data="ui:pub")])


async def repost_old(bot: Bot, chat: int, chan: str, plat: str) -> int:
    """Клипы из архива (14 дней) — в очередь публикации только на одну соцсеть."""
    if not allowed(plat, chan):
        return 0
    items = digest._load()
    here = [(f.stat().st_size, mf, m) for mf in B.OUTBOX.glob("*.json") if (f := mf.with_suffix(".mp4")).exists()
            and (m := store.read_json(mf, {}))]
    waits = {size for size, _, m in here if plat in _want(m, B.meta_chan(m))}   # сам туда пойдёт
    todo = [i for i in items if not i.get("adult")
            and (i["content"] == "movie") == (chan == "kino") and plat not in i.get("posted", [])
            and (digest.ARCHIVE / i["file"]).exists()
            and (digest.ARCHIVE / i["file"]).stat().st_size not in waits
            and i["ts"] >= max(time.time() - 14 * 86400, digest.MARKS_OK_SINCE)]
    todo = sorted(todo, key=lambda i: -float(i.get("score") or 0))[:5]   # по 5 лучших за нажатие: соцсети не любят пачки
    B.OUTBOX.mkdir(parents=True, exist_ok=True)
    for i in todo:
        cid = f"r{i['id']}{plat}"   # свой файл на каждую площадку — Instagram и TikTok не затирают друг друга
        shutil.copy(digest.ARCHIVE / i["file"], B.OUTBOX / f"{cid}.mp4")
        tags = B.YT_TAGS.get(i["content"]) or B.YT_TAGS[chan]
        title = (i.get("title") or ("Момент из фильма" if chan == "kino" else "Момент со стрима")).strip()
        meta = {"title": title, "desc": f"{title}\n\n{tags}", "adult": False, "reasons": [],
                "content": i["content"], "chan": chan, "only": [plat], "approved": True,
                **{k: i[k] for k in ("camp", "uid") if i.get(k)}}   # теги стримера допишет _dress
        (B.OUTBOX / f"{cid}.json").write_text(json.dumps(meta, ensure_ascii=False))
        i.setdefault("posted", []).append(plat)   # второй раз этот клип в эту соцсеть не уйдёт
        for size, mf, m in here:   # и сам клип, если ещё ждёт YouTube, туда же не пойдёт
            if size == (digest.ARCHIVE / i["file"]).stat().st_size and plat not in (m.get("skip") or []):
                m["skip"] = (m.get("skip") or []) + [plat]
                mf.write_text(json.dumps(m, ensure_ascii=False))
        await pub_enqueue(bot, cid, chat, silent=True)
    digest._save(items)
    return len(todo)


def _channel_stats() -> str:
    url = B.get_global().get("yt_channel")
    if not url:
        return "канал не указан"
    if time.time() - CHAN_CACHE["t"] < 1800 and CHAN_CACHE["text"]:
        return CHAN_CACHE["text"]
    try:
        from yt_dlp import YoutubeDL
        with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": 10, "skip_download": True}) as y:
            info = y.extract_info(url.rstrip("/") + "/shorts", download=False)
        subs = info.get("channel_follower_count")
        ents = info.get("entries") or []
        views = sum(e.get("view_count") or 0 for e in ents)
        text = (f"подписчиков: <b>{subs if subs is not None else '?'}</b> · "
                f"просмотры последних {len(ents)} Shorts: <b>{views:,}</b>".replace(",", " "))
    except Exception as e:
        text = f"не получилось прочитать канал ({html.escape(str(e)[:80])})"
    CHAN_CACHE.update(t=time.time(), text=text)
    return text


PATTERN_NAMES = {"cliff": "🪝 Обрыв/интрига", "action": "🎯 Одно действие", "detail": "🔎 Скрытая деталь"}
PAT_CACHE = {"t": 0.0, "text": ""}


def _pattern_stats(pubs) -> str:
    """Средние просмотры кино-Shorts по шаблону названия (сверяем заголовки с каналом «Кино»)."""
    if time.time() - PAT_CACHE["t"] < 1800:
        return PAT_CACHE["text"]
    mine = [(x.get("title", ""), x["pattern"]) for x in pubs if x.get("pattern") and x.get("ok") and x["plat"] == "yt"]
    text = ""
    if mine:
        try:
            from yt_dlp import YoutubeDL
            url = f"https://www.youtube.com/channel/{ytupload.CHANNELS['kino']['id']}/shorts"
            with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": 60, "skip_download": True}) as y:
                ents = y.extract_info(url, download=False).get("entries") or []
            norm = lambda t: re.sub(r"\W+", "", (t or "").lower())[:30]
            seen = {norm(e.get("title")): e.get("view_count") or 0 for e in ents}
            agg = {}
            for t, pat in mine:
                v = seen.get(norm(t))
                if v is not None:
                    agg.setdefault(pat, []).append(v)
            rows = sorted(((sum(v) / len(v), pat, len(v)) for pat, v in agg.items()), reverse=True)
            text = "\n".join(f"• {PATTERN_NAMES.get(p, p)}: ~{int(a):,} просм. в среднем ({n} шт.)".replace(",", " ")
                             for a, p, n in rows)
        except Exception as e:
            log.warning("pattern stats: %s", e)
    PAT_CACHE.update(t=time.time(), text=text)
    return text


def stats_view_sync():
    now = time.time()
    arch = digest._load()
    made_d = sum(1 for i in arch if now - i["ts"] < 86400)
    made_w = sum(1 for i in arch if now - i["ts"] < 7 * 86400)
    pubs = []
    if PUBLOG.exists():
        for ln in PUBLOG.read_text(encoding="utf-8").splitlines():
            try:
                x = json.loads(ln)
            except ValueError:
                continue
            if not x.get("fixed"):   # правка тегов (/campfix) — не публикация
                pubs.append(x)
    lines = []
    for p, n in PLAT_NAMES.items():
        d = sum(1 for x in pubs if x["plat"] == p and x["ok"] and now - x["ts"] < 86400)
        w = sum(1 for x in pubs if x["plat"] == p and x["ok"] and now - x["ts"] < 7 * 86400)
        if w:
            lines.append(f"• {n}: {d} за сутки · {w} за неделю")
    text = ("📊 <b>Статистика</b>\n\n"
            f"✂️ Нарезано: <b>{made_d}</b> за сутки · <b>{made_w}</b> за неделю\n"
            f"🗓 Ждут публикации по расписанию: {q_counts()}\n\n"
            "📤 Выложено:\n" + ("\n".join(lines) or "• пока ничего") + "\n\n"
            f"📺 Канал YouTube: {_channel_stats()}")
    pat = _pattern_stats(pubs)
    if pat:
        text += "\n\n🏷 Названия кино-клипов (какой шаблон заходит):\n" + pat
    pz = [(c, ytupload.paused(c)) for c in ytupload.CHANNELS]
    text += "".join(f"\n🛑 {ytupload.CHANNELS[c]['name']}: загрузки на паузе — {html.escape(r)}" for c, r in pz if r)
    rows = [[Btn(text="🔄 Обновить", callback_data="ui:stats_r"),
             Btn(text="🔗 Указать канал", callback_data="ui:chan")],
            [Btn(text="🛡 Проверить авторские права", callback_data="ui:cr")]]
    rows += [[Btn(text=f"▶️ Снять паузу: {ytupload.CHANNELS[c]['name']}", callback_data=f"ui:unpause:{c}")]
             for c, r in pz if r]
    return text, kb(*rows, [back("more")])


PUB_HELP = ("📤 <b>Как работает публикация</b>\n\n"
            "<b>Когда выкладывать клип:</b> «на проверку» — под каждым клипом кнопка, выкладываешь сам; "
            "«сразу» — без проверки.\n"
            "<b>Куда:</b> отметь соцсети. Вход в каждую — один раз, на ПК откроется окно.\n"
            "<b>Расписание:</b> «волнами» — в заданное время (по умолчанию 12:00 и 19:00) у каждого канала "
            "выходит пачка роликов (по умолчанию 5) через равный шаг (20 мин): 12:00, 12:20 … 13:20. Между "
            "волнами — тишина, чтобы ролики не отбивали просмотры друг у друга. Волна «сгорела» (ПК был выключен) — "
            "ролики не вываливаются разом, а ждут следующую. Сначала идут клипы кампаний стримеров.\n"
            "Упёрлись в лимит YouTube — этот канал ждёт следующую волну, второй выходит дальше.\n"
            "«▶️ следующий сейчас» — выложить один ролик вне волны.\n"
            "Клипы 18+ идут только на YouTube (с ограничением), в TikTok и Instagram — нет.\n"
            "Галочки — куда выкладывать, «🔑» — вход в аккаунт (один раз, окно на ПК).\n"
            "«📲 Старые клипы» — выложить в TikTok, а фильмы и в Instagram, уже нарезанное за 2 недели.")


SET_HELP = ("🎨 <b>Что значат настройки</b>\n\n"
            "<b>Что режешь</b> — бот сам подберёт кадр, длину клипа и эффекты под это видео.\n"
            "<b>Шт.</b> — сколько шортсов делать из одного видео.\n"
            "<b>Субтитры</b> — на каком языке подписывать речь в клипе.\n"
            "<b>Ник на видео</b> — твой @ник поверх клипа (защита от перезаливов).\n"
            "<b>🎥 Кино: защита</b> — сколько минут максимум брать из одного фильма (целый фильм «по частям» — "
            "главная причина страйков) и свой ИИ-комментарий с озвучкой поверх клипа: так ролик становится "
            "вашим разбором, а не перезаливом.\n"
            "<b>🎬 Эдит про героя</b> — в конце сцены 4–5 с: крупные планы того, кто выделился, "
            "склейки в бит. Стиль «быстрый со смазом» — как в рефе «Ярость»: вход вспышкой, 5 коротких планов "
            "героя и его напарника, в конце долгий план героя. Ещё: Ч/Б, кино-цвет, тёмный, вспышки или разный. "
            "Кадры героя бот ищет по всему фильму.\n"
            "<b>Кадр фильма</b> — квадрат или весь вертикальный экран, крупно по лицам.\n"
            "<b>🖼 Обложка</b> — к каждому клипу картинка: герой крупно + 2–4 слова от ИИ.\n"
            "<b>Речь</b> — «быстро»: бот сначала находит яркие места по звуку и движению и распознаёт "
            "речь только в них (в разы быстрее); «всё видео» — дольше, но ничего не пропустит.\n\n")


GAME_PRESETS = (("mlbb", "⚔️ MLBB"), ("pubg", "🔫 PUBG"), ("movie", "🎥 Фильм"), ("talk", "🎙 Разговор"))


def set_view(uid: int, kino: bool = False):
    st = B.get_settings(uid)
    cur = st.get("_preset_ui") or ("talk" if st["content"] == "auto" else st["content"])
    text = ("🎨 <b>Настройки нарезки</b>\n\n"
            "Обычно менять ничего не нужно: тип видео бот определяет сам.\n"
            "<b>Тип по умолчанию</b> — подсказка, если определить не вышло · <b>шт.</b> — клипов из одного видео · "
            "<b>субтитры</b> — язык подписей.\n\n"
            f"Ник на играх: {html.escape(st['mark']) or 'нет'} · знак на фильмах: "
            f"{html.escape(st.get('mark_kino') or '') or 'нет'}")
    games = [Btn(text=("✅ " if cur == k else "") + t, callback_data=f"ui:preset:{k}") for k, t in GAME_PRESETS]
    clips = [Btn(text=("✅ " if st["clips"] == n else "") + f"{n} шт.", callback_data=f"ui:s:clips:{n}")
             for n in (3, 5, 10)]
    subs = [Btn(text=("✅ " if st["subs"] == v else "") + t, callback_data=f"ui:s:subs:{v}")
            for t, v in (("RU", "ru"), ("UZ", "uz"), ("EN", "en"), ("Как в видео", "orig"), ("Нет", "none"))]
    asr = [Btn(text=("✅ " if st.get("asr", "fast") == k else "") + t, callback_data=f"ui:s:asr:{k}")
           for k, t in (("fast", "⚡ Речь: быстро"), ("full", "Речь: всё видео"))]
    cap = [Btn(text=("✅ " if int(st.get("kino_cap", 5) or 0) == n else "") + (f"Фильм: ≤{n} мин" if n else "без лимита"),
               callback_data=f"ui:s:kino_cap:{n}") for n in (3, 5, 10, 0)]
    rev = [Btn(text=("✅ " if st.get("kino_review", "off") == v else "") + t, callback_data=f"ui:s:kino_review:{v}")
           for v, t in (("off", "Комментарий: выкл"), ("on", "🎙 Комментарий: вкл"))]
    hero = [Btn(text=("✅ " if st.get("kino_outro", "auto") == k else "") + t, callback_data=f"ui:s:kino_outro:{k}")
            for k, t in (("auto", "🎬 Эдит: авто"), ("on", "всегда"), ("off", "выкл"))]
    es = st.get("edit_style", "whip")
    styles = [Btn(text=("✅ " if es == k else "") + t, callback_data=f"ui:s:edit_style:{k}")
              for k, t in (("whip", "⚡ Быстрый со смазом"), ("random", "🎲 Разный"), ("bw", "Ч/Б"),
                           ("teal", "Кино-цвет"), ("dark", "Тёмный"), ("flash", "Вспышки"))]
    frame = [Btn(text=("✅ " if st.get("kino_frame", "square") == k else "") + t, callback_data=f"ui:s:kino_frame:{k}")
             for k, t in (("square", "Кадр фильма: квадрат"), ("full", "📱 Весь экран"))]
    cov = [Btn(text=("✅ " if st.get("cover", "on") == k else "") + t, callback_data=f"ui:s:cover:{k}")
           for k, t in (("on", "🖼 Обложка: вкл"), ("off", "выкл"))]
    bed = [Btn(text=("✅ " if st.get("movie_music", "off") == k else "") + t, callback_data=f"ui:s:movie_music:{k}")
           for k, t in (("on", "🎵 Тихий бит под сценой: вкл"), ("off", "выкл"))]
    if kino:   # всё, что касается только фильмов, — отдельным экраном
        return ("🎥 <b>Настройки для фильмов</b>",
                kb(cap[:2], cap[2:], rev, hero, bed, styles[:3], styles[3:], frame, cov, asr,
                   [Btn(text="❓ Что здесь что", callback_data="ui:help_set"), back("set")]))
    return text, kb(games[:2], games[2:], clips, subs[:3], subs[3:],
                    [Btn(text="🎥 Для фильмов: лимит, эдит, кадр…", callback_data="ui:set_kino")],
                    [Btn(text="✏️ Изменить ник на видео", callback_data="ui:mark")],
                    [Btn(text="❓ Что здесь что", callback_data="ui:help_set"),
                     Btn(text="🔧 Для продвинутых", callback_data="menu:root")], [back()])


HELP = ("❓ <b>Как пользоваться</b>\n\n"
        "<b>Три способа работать:</b>\n"
        "🚀 <b>Автопилот</b> — сам режет эфиры стримеров из списка, клипы присылает на проверку.\n"
        "✂️ <b>Нарезать</b> — пришли ссылку или файл. Можно сразу монтаж или сначала выбрать моменты.\n"
        "🎞 <b>Подборки</b> — длинное видео 16:9 из лучших клипов недели (⚙️ Ещё → Подборки).\n\n"
        "<b>Где что:</b>\n"
        "🏠 Главная — сводка и все разделы.\n"
        "🗓 Очередь — что режется и когда выйдет: волны 12:00 и 19:00, по 5 роликов на канал.\n"
        "💵 Деньги — заработок по стримерам.\n"
        "📤 Публикация — куда выкладывать и расписание волн.\n"
        "🎨 Настройки — сколько клипов, субтитры, ник на видео.\n\n"
        "Кнопки внизу пропали — /menu. Что-то зависло — /stop.")


async def live_home(bot: Bot):
    """Закреплённая Главная обновляется сама: чаще, пока бот режет или выкладывает."""
    def owner() -> int:   # автопилот могли включить в группе — Главную с заработком туда не шлём
        chat = B.get_global().get("auto_chat") or 0
        return chat if chat > 0 else next(iter(cfg.ALLOWED_USERS), 0)
    await panel.loop(bot, home_view, owner,
                     lambda: bool(B.STATE.get("job") or PUBLISHING["cid"]))


async def show(target, view, edit=True):
    text, markup = view
    msg = target.message if isinstance(target, CallbackQuery) else target
    if msg and getattr(getattr(msg, "chat", None), "id", 1) < 0:
        markup = panel.for_chat(msg.chat.id, markup)
    if edit and isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest:
            pass
    else:
        msg = target.message if isinstance(target, CallbackQuery) else target
        await msg.answer(text, reply_markup=markup, disable_web_page_preview=True)



# ---------- 📋 Очередь: что режется, что ждёт, что готово, но не опубликовано ----------

def _ago(ts: float) -> str:
    m = int((time.time() - ts) / 60)
    return f"{m} мин" if m < 60 else (f"{m // 60} ч" if m < 1440 else f"{m // 1440} дн")


def ready_clips() -> list[tuple[str, dict, str]]:
    """Клипы в «исходящих»: (id, meta, состояние). Опубликованные оттуда удаляются — значит здесь
    всё, что ещё не вышло."""
    sched, busy = {c for c, _ in _q()}, _busy_cids()
    retry = {x[0]: x[2] for x in _retry_load()}
    out = []
    # по времени нарезки, а не записи json: его переписывает и фоновая проверка
    for ts, mf in sorted((made_ts(mf.stem), mf) for mf in B.OUTBOX.glob("*.json")) if B.OUTBOX.exists() else []:
        cid = mf.stem
        if not (B.OUTBOX / f"{cid}.mp4").exists():
            continue
        if not (meta := store.read_cached(mf)):
            continue
        if (stray := nowhere(meta)) and not ig_campaign(meta):   # игровая копия для Instagram: решать по ней нечего
            continue
        meta["_ts"] = ts
        if stray:   # кампания только для Instagram: покажем почему, а «Выложить все» его не возьмёт
            state = "ask"
        elif cid in busy:   # уже отдан в публикацию — решать по нему нечего
            state = "busy"
        elif cid in sched:
            state = "sched"
        elif cid in retry:
            state = "retry"
            meta["_when"] = retry[cid]
        elif meta.get("adult") and not meta.get("approved"):   # одобренный 18+ после перезапуска — в публикацию
            state = "adult"
        elif not meta.get("approved") and (meta.get("yt_sent") or meta.get("qa") and not meta.get("qa_ok")):
            state = "ask"   # не прошёл проверку или мог уже выйти — «Выложить все» такие не трогает
        else:
            state = "wait"
        out.append((cid, meta, state))
    return out


async def resume_publishing(bot: Bot):
    """После перезапуска: одобренные клипы, которые стояли в очереди публикации (она в памяти), — снова туда."""
    todo = [cid for cid, meta, state in ready_clips() if state == "wait" and meta.get("approved")]
    chat = B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
    for cid in todo:   # при равномерной выкладке — в очередь своего канала, а не все разом
        await pub_enqueue(bot, cid, chat, silent=True)
    if todo:
        log.info("доопубликую после перезапуска: %d", len(todo))


def queue_view():
    st = B.STATE
    lines = ["📋 <b>Очередь</b>"]
    run = st.get("job")
    if run:
        lines.append(f"\n🔄 <b>Сейчас:</b> {html.escape(run.get('label') or run.get('channel') or run.get('type', ''))}"
                     f" — {html.escape(re.sub('<[^>]+>', '', st.get('stage') or 'начинаю'))[:80]}")
    else:
        lines.append("\n💤 Сейчас ничего не режется.")
    if B.LIVE:
        lines.append("🔴 Эфиры: " + ", ".join(html.escape(x.label) for x in B.LIVE.values()))
    wait = list(B.queue._queue)
    if wait:
        lines.append(f"\n⏳ <b>Ждут нарезки ({len(wait)}):</b>")
        for i, j in enumerate(wait[:10], 1):
            lab = (j.get("label") or (f"🔴 кусок эфира {j['channel']}" if j.get("channel") else "")
                   or {"live": "🔴 кусок эфира", "digest": "🎞 подборка"}.get(j["type"], j["type"]))
            extra = f" (готово {len(j['sent'])})" if j.get("sent") else ""
            lines.append(f"{i}. {html.escape(lab[:45])}{extra}")
        if len(wait) > 10:
            lines.append(f"…и ещё {len(wait) - 10}")
    rc = ready_clips()
    names = {"busy": "⬆️ выкладываются сейчас", "wait": "✋ ждут публикации", "ask": "❓ нужно твоё решение", "sched": "🗓 по расписанию", "retry": "⏳ лимит YouTube, повторю сам",
             "adult": "🔞 похоже на 18+, ждут твоего решения"}
    if rc:
        lines.append(f"\n📦 <b>Нарезаны, но не опубликованы ({len(rc)}):</b>")
        for key, name in names.items():
            grp = [x for x in rc if x[2] == key]
            if not grp:
                continue
            lines.append(f"{name}: {len(grp)}")
            for cid, meta, _ in grp[-5:]:
                ch = B.CHAN_ICON[B.meta_chan(meta)].split()[0]
                lines.append(f"   {ch} {html.escape(meta.get('title', '')[:50])} · {_ago(meta['_ts'])} назад")
        lines.append("<i>Неопубликованные клипы хранятся 7 дней" + (
            f", кино — {CAPPED_DAYS}" if day_cap("kino") else "") + ".</i>")
    else:
        lines.append("\n📦 Неопубликованных клипов нет.")
    if B.YTQ.qsize():
        lines.append(f"📤 Публикуется прямо сейчас: {B.YTQ.qsize()}")
    sched_rows = []
    if sched_mode() == "waves":
        q, g = _q(), B.get_global()
        times, wn, gap = wave_cfg()
        lines.append(f"\n🌊 <b>Выкладка волнами</b>: {pubsched.fmt_times(times)}, по {wn} через {gap} мин")
        for ch in B.CHAN_ICON:
            n = len(chan_queue(ch, q))
            paused = g.get(f"pause_{ch}") == "on"
            lim = ytupload.limit_until(ch)
            cap = day_cap(ch)
            plan = plan_times(ch, min(n, wn))
            when = ("на паузе" if paused else held if (held := yt_held(ch)) else f"лимит YouTube до {_fmt_ts(lim)}" if lim and lim > time.time()
                    else (f"ближайшие {len(plan)}: " + ", ".join(_fmt_ts(t.timestamp()) for t in plan)) if plan
                    else "очередь пуста")
            lines.append(f"{B.CHAN_ICON[ch]}: в очереди {n} · {when}"
                         + (f" · не больше {cap} в сутки" if cap else "")
                         + (f" · запаса на {pubsched.stock_days(n, pubsched.per_day(times, wn, cap)):.1f} дн." if n else ""))
            if (extra := side_line(ch, q)):
                lines.append(extra)
            row = []
            if n and not paused:
                row.append(Btn(text=f"▶️ {B.CHAN_ICON[ch].split()[0]} следующий сейчас", callback_data=f"ui:q_next:{ch}"))
            row.append(Btn(text=("▶️ Снять паузу " if paused else "⏸ Пауза ") + B.CHAN_ICON[ch].split()[0],
                           callback_data=f"ui:q_pause:{ch}"))
            sched_rows.append(row)
    elif sched_mode() == "now":   # у канала с дневным пределом очередь есть и в режиме «сразу»
        for ch in B.CHAN_ICON:
            if (cap := day_cap(ch)) and (n := len(chan_queue(ch, _q()))):
                lines.append(f"\n{B.CHAN_ICON[ch]}: в очереди {n} · не больше {cap} в сутки · сегодня ещё {day_left(ch)}"
                             f", остальные завтра и дальше · запаса на {n / cap:.1f} дн.")
    rows = list(sched_rows)
    keep = _gint("q_keep", 30)
    if sched_mode() == "waves" and any(len(chan_queue(ch)) > keep for ch in B.CHAN_ICON):
        rows.append([Btn(text=f"🧹 Оставить {keep} свежих", callback_data="ui:q_keep")])
    if (n := len(cards.pending())):
        rows.append([Btn(text=f"👀 Решать по одному ({n})", callback_data="ui:card")])
    if any(x[2] == "wait" for x in rc):
        rows.append([Btn(text="📤 Выложить все, что ждут", callback_data="ui:q_pub")])
    if (n := sum(1 for x in rc if x[2] == "ask")):
        rows.append([Btn(text=f"❓ Проверить снова ({n})", callback_data="ui:q_ask")])
    if any(x[2] in ("sched", "retry") for x in rc) or B.YTQ.qsize():
        rows.append([Btn(text="❌ Отменить ожидающие публикации", callback_data="ui:q_unpub")])
    if wait:
        rows.append([Btn(text="🧹 Очистить ожидание нарезки", callback_data="ui:q_clear")])
    rows.append([Btn(text="📤 Куда выкладывать", callback_data="ui:pub"),
                 Btn(text="📺 Лимиты", callback_data="ui:limits")])
    rows.append([Btn(text="🔄 Обновить", callback_data="ui:queue")])
    return "\n".join(lines), kb(*rows)

# Постоянные кнопки внизу чата (вместо клавиатуры) — главные действия в одно нажатие.
QUICK = {"🏠 Главная": "home", "✂️ Нарезать": "cut", "🗓 Очередь": "queue", "💵 Деньги": "money",
         # старые кнопки — пока у кого-то не обновилась клавиатура
         "📥 Нарезать": "cut", "📋 Очередь": "queue", "⚙️ Ещё": "more", "🏠 Меню": "home", "🤖 Автопилот": "auto", "📤 Публикация": "pub",
         "🎞 Подборка": "digest", "📊 Статистика": "stats", "⚙️ Настройки": "set", "🛑 Стоп": "stop"}
REPLY_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=t) for t in ("🏠 Главная", "✂️ Нарезать")],
              [KeyboardButton(text=t) for t in ("🗓 Очередь", "💵 Деньги")]],
    resize_keyboard=True, is_persistent=True, input_field_placeholder="Ссылка или файл — нарежу")


async def open_screen(m: Message, key: str):
    uid = m.from_user.id
    AWAIT.pop(uid, None)
    views = {"auto": auto_view, "digest": digest_view, "pub": pub_view, "queue": queue_view,
             "more": more_view}
    if key == "home":
        await panel.open_home(m, home_view)
    elif key in views:
        await show(m, views[key](), edit=False)
    elif key == "money":
        await show(m, money_view(uid), edit=False)
    elif key == "cut":
        await show(m, cut_view(uid), edit=False)
    elif key == "set":
        await show(m, set_view(uid), edit=False)
    elif key == "stats":
        await show(m, await asyncio.to_thread(stats_view_sync), edit=False)
    elif key == "stop":
        await B.cancel(m)


@router.message(CommandStart())
async def start_cmd(m: Message):
    AWAIT.pop(m.from_user.id, None)
    await m.answer("👋 Привет! Я режу игры и фильмы в Shorts и сам выкладываю их волнами.\n"
                   "Пришли ссылку или видеофайл — начну. Все разделы — на 🏠 Главной.", reply_markup=REPLY_KB)
    await panel.open_home(m, home_view)


@router.message(Command("queue"))
async def queue_cmd(m: Message):
    await show(m, queue_view(), edit=False)


@router.message(Command("limits"))
async def limits_cmd(m: Message):
    await m.answer("📺 <b>Лимит загрузок YouTube</b>\n" + ytupload.limits_text() +
                   "\n\n<i>YouTube не показывает, сколько загрузок осталось. Бот считает свои загрузки за сутки "
                   "и запоминает, на скольких канал упёрся в прошлый раз. Загрузки вручную с телефона "
                   "или из Studio он не видит, они тоже тратят лимит.</i>")


@router.message(Command("menu"))
async def menu_cmd(m: Message):
    AWAIT.pop(m.from_user.id, None)
    await m.answer("🏠", reply_markup=REPLY_KB)   # вернуть кнопки внизу, если пропали
    await panel.open_home(m, home_view)


@router.message(Command("settings", "autopilot", "publish", "stats", "cut", "money", "more"))
async def screen_cmd(m: Message):
    cmd = (m.text or "").split()[0].lstrip("/").split("@")[0]
    await open_screen(m, {"settings": "set", "autopilot": "auto", "publish": "pub", "stats": "stats",
                          "cut": "cut", "money": "money", "more": "more"}[cmd])


@router.message(F.text.in_(set(QUICK)))
async def quick_button(m: Message):
    await open_screen(m, QUICK[m.text])


@router.message(F.text & ~F.text.startswith("/"), lambda m: m.from_user and m.from_user.id in AWAIT)
async def awaited_text(m: Message):
    kind, t = AWAIT.pop(m.from_user.id), m.text.strip()
    uid = m.from_user.id
    if B.KEY_RE.search(t):   # прислали ключ ИИ, а не ник/канал — ставим ключ и убираем его из чата
        return await B.aikey_pasted(m)
    if kind == "auto_add":
        login = live.parse_channel(t) if hasattr(live, "parse_channel") else t
        login = (login or t).lstrip("@").split("/")[-1].lower()
        names = B.get_global().get("auto_list") or []
        if login and login not in names:
            names.append(login)
            B.set_setting(uid, "auto_list", names)
        await show(m, auto_view(), edit=False)
    elif kind == "chan":
        url = t if t.startswith("http") else f"https://www.youtube.com/{t if t.startswith('@') else '@' + t}"
        B.set_setting(uid, "yt_channel", url)
        CHAN_CACHE.update(t=0.0, text="")
        await m.answer("Канал сохранён, считаю статистику…")
        await show(m, await asyncio.to_thread(stats_view_sync), edit=False)
    elif kind == "mark":
        key, val = B.split_mark("" if t in ("-", "нет") else t)   # «kino @канал» — знак кино, не ник для игр
        if key == "mark" and (who := B.streamer_of(val, uid)):
            AWAIT[uid] = "mark"
            return await m.answer(f"⚠️ «{html.escape(val)}» — это стример {html.escape(who)}. Его ник бот ставит сам, "
                                  "только на его стримы. Пришли свой ник или канал (или «нет»).")
        B.set_setting(uid, key, val)
        await show(m, set_view(uid), edit=False)


@router.callback_query(F.data.startswith("ui:"))
async def on_ui(c: CallbackQuery, bot: Bot):
    parts = c.data.split(":")
    act, uid = parts[1], c.from_user.id
    AWAIT.pop(uid, None)
    if act == "det":
        await c.answer()
        return await B.send_details(bot, c.message.chat.id, parts[2])
    if act == "ig":   # один клип — в Instagram, прямо сейчас
        new, why = await asyncio.to_thread(send_to_ig, parts[2])
        if why:
            return await c.answer(why, show_alert=True)
        unbreak("ig", B.yt_chan(new))   # нажал сам — пробуем, даже если площадка стоит после сбоя
        await B.YTQ.put((new, c.message.chat.id))
        await c.answer("Выкладываю в Instagram. Результат будет в сообщении дня.")
        try:
            await c.message.edit_reply_markup(reply_markup=kb(*[r for row in c.message.reply_markup.inline_keyboard
                                                                if (r := [b for b in row if b.callback_data != c.data])]))
        except Exception as e:
            log.info("кнопка Instagram: %s", e)
        return
    if act == "plat_on":
        unbreak(parts[2], parts[3] if len(parts) > 3 else "")
        await c.answer(f"{PLAT_NAMES.get(parts[2], parts[2])}: попробую в ближайшую минуту волны" if parts[2] == "yt"
                       else f"{PLAT_NAMES.get(parts[2], parts[2])} снова включён")
        if any(b.callback_data == "ui:repost" for row in c.message.reply_markup.inline_keyboard for b in row):
            return await show(c, pub_view())   # нажали на экране «Публикация», а не под сообщением о сбое
        return await c.message.edit_reply_markup(reply_markup=None)
    if act == "home":
        await show(c, home_view())
    elif act == "more":
        await show(c, more_view())
    elif act == "store":
        await show(c, store_view())
    elif act == "src_del":
        ok = srccache.remove(parts[2])
        await c.answer("Удалил" if ok else "Сейчас режется — удалить нельзя", show_alert=not ok)
        await show(c, store_view())
        return
    elif act == "src_more":
        x = next((i for i in srccache.listing() if i["key"] == parts[2]), None)
        if not x or not x["origin"]:
            return await c.answer("Видео уже удалено", show_alert=True)
        o = x["origin"]
        meta = {"src_url": o.get("url"), "src_tg": o.get("tg"), "src_name": o.get("name", ""), "title": x["title"]}
        await B.queue_recut(c.bot, c.message.chat.id, uid, meta, {}, "новые моменты")
        await c.answer("В очереди")
        return
    elif act == "accounts":
        await show(c, accounts_view())
    elif act == "set_kino":
        await show(c, set_view(uid, kino=True))
    elif act == "money":
        await show(c, money_view(uid))
    elif act == "camps":
        await show(c, (B.CAMPS_HELP, InlineKeyboardMarkup(
            inline_keyboard=B.camps_kb(uid).inline_keyboard + [[back("money")]])))
    elif act == "earn":
        await c.answer()
        asyncio.create_task(B._earnings(c.message.chat.id, uid, bot))
        return
    elif act == "campfix":
        await c.answer()
        await B.campfix_open(c.message, uid)
        return
    elif act == "limits":
        await show(c, ("📺 <b>Лимит загрузок YouTube</b>\n" + ytupload.limits_text(), kb([back("queue")])))
    elif act in ("help_pub", "help_set"):
        await show(c, (PUB_HELP if act == "help_pub" else SET_HELP, kb([back("pub" if act == "help_pub" else "set")])))
    elif act == "selftest":
        await c.answer("Запускаю самопроверку")
        asyncio.create_task(B.run_selftest(bot, c.message.chat.id, uid))
        return
    elif act == "livetest":
        await c.answer()
        await B.livetest_start(c.message, uid, bot)
        return
    elif act == "update":
        await c.answer()
        await B.do_update(c.message)
        return
    elif act == "stop":
        await c.answer()
        await B.cancel(c.message, uid)
        return
    elif act == "auto":
        await show(c, auto_view())
    elif act == "vod":
        await show(c, vod_view())
    elif act == "vod_toggle":
        on = B.get_global().get("vod_auto") != "on"
        B.set_setting(uid, "vod_auto", "on" if on else "off")
        B.set_setting(uid, "vod_chat", c.message.chat.id)
        await show(c, vod_view())
    elif act == "vod_go":
        run = B.NIGHT["run"]
        if run and run.is_alive():
            return await c.answer("Разбор уже идёт — дождись или /night stop", show_alert=True)
        logins = B.vod_logins() if parts[2] == "*" else [":".join(parts[2:])]
        if not await B.start_night(c.bot, c.message.chat.id, uid, logins, B.cfg.NIGHT_CLIPS):
            return await c.answer("Разбор уже идёт — дождись или /night stop", show_alert=True)
        return await c.answer("Запускаю")
    elif act == "auto_toggle":
        on = B.get_global().get("auto_on") != "on"
        B.set_setting(uid, "auto_on", "on" if on else "off")
        B.set_setting(uid, "auto_chat", c.message.chat.id)
        if on and B.get_global()["yt_mode"] != "button":
            B.set_setting(uid, "yt_mode", "button")   # автопилот = каждый клип сначала тебе на проверку
        if not on and AUTO["key"] in B.LIVE:
            B.stop_live(AUTO["key"])
            AUTO["key"] = None
        await c.answer("Автопилот включён — проверю эфиры в ближайшие 3 минуты" if on else "Автопилот выключен")
        await show(c, auto_view())
        return
    elif act == "auto_add":
        AWAIT[uid] = "auto_add"
        await c.message.answer("Пришли ник стримера на Twitch или ссылку twitch.tv/…")
    elif act == "auto_del":
        names = [n for n in (B.get_global().get("auto_list") or []) if n != parts[2]]
        B.set_setting(uid, "auto_list", names)
        await show(c, auto_view())
    elif act == "queue":
        await show(c, queue_view())
    elif act == "card":
        await cards.on_card(c, bot, parts)
        return
    elif act in ("sent_ok", "sent_no"):   # владелец посмотрел на канале, вышел ли клип
        cid = parts[2]
        mf = B.OUTBOX / f"{cid}.json"
        meta = store.read_json(mf, {}) or {}
        if not meta.get("yt_sent"):
            return await c.answer("Уже решено", show_alert=True)
        if act == "sent_ok":
            vid = meta["yt_sent"].get("vid", "")
            url = f"https://youtube.com/shorts/{vid}" if vid else ""
            B.note_published(meta.get("key", ""), url)
            _log_pub("yt", meta.get("title", ""), {"ok": True, "url": url}, meta.get("pattern", ""),
                     meta.get("camp", ""), meta.get("uid") or 0, B.meta_chan(meta))   # по журналу считается заработок
            if (old := (meta.get("replace") or {}).get("vid")):
                await c.message.answer("ℹ️ Это была перерезка. Старый ролик удали вручную: "
                                       f"https://youtube.com/shorts/{old}")
            if left := social_left(meta, B.meta_chan(meta)):   # в соцсеть ему ещё надо
                meta.pop("yt_sent")
                meta.update(only=left, done=(meta.get("done") or []) + ["yt"], approved=True)
                mf.write_text(json.dumps(meta, ensure_ascii=False))
                await pub_enqueue(bot, cid, c.message.chat.id, silent=True)
            else:
                _drop_queued({cid})
            await c.answer("Понял, клип вышел")
        else:
            meta.pop("yt_sent")
            mf.write_text(json.dumps(meta, ensure_ascii=False))
            await pub_enqueue(bot, cid, c.message.chat.id, silent=True)
            await c.answer(NO_GAME_IG if nowhere(meta) else "Поставил в очередь на выкладку")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    elif act in ("q_pub", "q_ask"):
        todo = [cid for cid, _, state in ready_clips() if state == ("wait" if act == "q_pub" else "ask")
                and cid not in cards.HOLD and not nowhere(_meta(cid))]   # HOLD — только что решён в приложении
        for cid in todo:
            await pub_enqueue(bot, cid, c.message.chat.id, silent=True)
        await c.answer(f"Отправил в публикацию: {len(todo)}" + (" — выйдут по расписанию, см. ниже"
                                                                if sched_mode() == "waves" else ""))
        await show(c, queue_view())
        return
    elif act == "shadow":
        await c.answer("Проверяю")
        asyncio.create_task(B.shadow_check(c.message.chat.id, uid, bot, parts[2]))
        return
    elif act == "apilogin":   # вход в YouTube API: на ПК откроется браузер, там выбрать нужный канал
        ch = parts[2]
        await c.answer("Открываю вход на ПК")
        note = await c.message.answer(f"🔌 На ПК открылось окно Google. Войди и выбери канал "
                                      f"«{ytupload.CHANNELS[ch]['name']}», потом нажми «Разрешить». Жду до 10 минут.")
        try:
            name = await asyncio.to_thread(ytapi.login, ch, ytupload.CHANNELS[ch]["id"])
            await note.edit_text(f"✅ YouTube API подключён: «{html.escape(name)}». Теги, обложки и удаление "
                                 "теперь идут через API, браузер — запасной вариант.")
        except Exception as e:
            await note.edit_text(f"❌ Вход в API не вышел: {html.escape(str(e)[:200])}")
        return
    elif act == "audit":
        if len(parts) < 3:
            return await show(c, ("🔎 <b>Проверка канала</b>\n\nБот откроет ролики игрового канала, проверит теги "
                                  "стримера в названии и описании и прочитает надпись на видео (ник стримера или твой "
                                  "канал). Каждый ролик — запрос к ИИ, около 20 с.",
                                  kb([Btn(text="Последние 30", callback_data="ui:audit:30"),
                                      Btn(text="Все", callback_data="ui:audit:all")], [back("money")])))
        await c.answer("Запускаю проверку")
        asyncio.create_task(B.channel_audit(c.message.chat.id, uid, bot, None if parts[2] == "all" else int(parts[2])))
        return
    elif act == "legacy":   # пачка старых клипов, не прошедших проверку: перерезать или удалить
        d = store.read_json(LEGACY, {}) or {}
        metas = {x: store.read_json(B.OUTBOX / f"{x}.json", {}) or {} for x in d.get("cids", [])
                 if (B.OUTBOX / f"{x}.mp4").exists()}
        metas = {x: m for x, m in metas.items() if not nowhere(m)}
        if not metas:
            await c.answer("Таких клипов уже нет", show_alert=True)
            return await c.message.edit_reply_markup(reply_markup=None)
        await c.answer()
        if len(parts) > 3:   # «…» из сообщения после перерезки — только те, что перерезать нельзя
            metas = {k: v for k, v in metas.items() if k in (d.get("bad") or [])}
        if parts[2] == "del":
            _legacy_drop(list(metas))
            store.write_json(LEGACY, {"cids": [x for x in d.get("cids", []) if x not in metas]})
            return await c.message.edit_text(f"🗑 Удалил старых клипов: {len(metas)}.")
        if parts[2] == "ok":   # проверка ошиблась — выкладываем как есть, по обычной очереди
            for x, m in metas.items():
                m["qa_ok"], m["approved"] = True, True
                store.write_json(B.OUTBOX / f"{x}.json", m)
                await pub_enqueue(bot, x, c.message.chat.id, silent=True)
            store.write_json(LEGACY, {"cids": [x for x in d.get("cids", []) if x not in metas]})
            return await c.message.edit_text(f"📤 Вернул в очередь как есть: {len(metas)}.")
        groups, bad = legacy_groups(metas)
        done = 0
        for (src, content), g in groups.items():
            try:
                await B.queue_recut(bot, c.message.chat.id, g["meta"].get("uid") or uid, g["meta"],
                                    {"content": content, "content_lock": 1, "ranges": g["ranges"],
                                     "clips": len(g["ranges"]), "pick": "best"},
                                    f"как игру (стримера определю сам), кусков: {len(g['ranges'])}")
            except Exception as e:
                log.warning("legacy recut: %s", e)
                bad += g["cids"]
                continue
            # старые файлы не стираем, пока новые не нарезаны: только убираем ключ (иначе новый клип того же
            # куска сочтётся повтором) — их уберёт обычная чистка «исходящих»
            for x in g["cids"]:
                m = metas[x]
                m.pop("key", None)
                m["recut"] = True
                store.write_json(B.OUTBOX / f"{x}.json", m)
            done += len(g["cids"])
        store.write_json(LEGACY, {"cids": bad, "bad": bad} if bad else {})
        return await c.message.edit_text(
            f"🔁 Перерезаю старых клипов: {done} (исходников: {len(groups)}). Новые встанут в очередь сами."
            + (f"\n⚠️ {len(bad)} перерезать нельзя (фильмы из нескольких кусков или нет ссылки) — выложи как "
               "есть или удали." if bad else ""),
            reply_markup=kb([Btn(text="📤 Выложить как есть", callback_data="ui:legacy:ok:bad"),
                             Btn(text="🗑 Удалить", callback_data="ui:legacy:del:bad")]) if bad else None)
    elif act == "qa_ok":   # владелец посмотрел и решил: выложить, хоть проверка и нашла замечания
        cid = parts[2]
        mf = B.OUTBOX / f"{cid}.json"
        meta = store.read_json(mf, {}) or {}
        if not meta:
            return await c.answer("Клип уже удалён", show_alert=True)
        if nowhere(meta):
            return await c.answer(NO_GAME_IG, show_alert=True)
        if B.recutting(meta, cid):
            return await c.answer("Клип перерезается: новый придёт на место этого", show_alert=True)
        allow(cid)
        await pub_enqueue(bot, cid, c.message.chat.id, silent=True)
        await c.answer("Поставил в очередь на выкладку")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    elif act == "q_next":   # выпустить следующий ролик канала вне волны
        ch = parts[2]
        q = _q()
        mine = chan_queue(ch, q)
        if not mine:
            return await c.answer("Очередь канала пуста")
        cid, chat = mine[0]
        _q_save([x for x in q if x[0] != cid])   # вне волны: расписание волн не трогаем
        FORCED.add(cid)
        await B.YTQ.put((cid, chat))
        await c.answer("Выкладываю следующий")
        await show(c, queue_view())
        return
    elif act == "q_keep":   # чистка завала — только после подтверждения
        keep = _gint("q_keep", 30)
        q = _q()
        extra = sum(max(0, len(chan_queue(ch, q)) - keep) for ch in B.CHAN_ICON)
        await c.answer()
        return await show(c, (f"🧹 В каждом канале останутся {keep} клипов: сначала кампании, потом самые свежие. "
                              f"Удалю {extra}. Это необратимо.", kb(
                                  [Btn(text=f"✅ Удалить {extra}", callback_data="ui:q_keep_ok"),
                                   Btn(text="Отмена", callback_data="ui:queue")])))
    elif act == "q_keep_ok":
        n = keep_fresh(_gint("q_keep", 30))
        await c.answer(f"Удалено: {n}", show_alert=True)
        await show(c, queue_view())
        return
    elif act == "q_pause":
        on = B.get_global().get(f"pause_{parts[2]}") != "on"
        B.set_setting(uid, f"pause_{parts[2]}", "on" if on else "off")
        await c.answer("Канал на паузе — ролики копятся в очереди" if on else "Выкладка продолжается")
        await show(c, queue_view())
        return
    elif act == "noop":
        return await c.answer()
    elif act == "q_unpub":   # клипы остаются в «исходящих» (7 дней) — их можно выложить позже кнопкой
        ids = {cid for cid, _ in _q()} | {x[0] for x in _retry_load()}
        while not B.YTQ.empty():
            cid, _ = B.YTQ.get_nowait()
            B.YTQ.task_done()
            ids.add(cid)
        _q_save([])
        store.write_json(RETRYQ, [])
        for cid in ids:   # снять «одобрен», чтобы после перезапуска не доопубликовалось само
            mf = B.OUTBOX / f"{cid}.json"
            try:
                meta = json.loads(mf.read_text())
                meta.pop("approved", None)
                mf.write_text(json.dumps(meta, ensure_ascii=False))
            except Exception:
                pass
        await c.answer(f"Отменил публикацию: {len(ids)}. Клипы лежат в «ждут публикации».", show_alert=True)
        await show(c, queue_view())
        return
    elif act == "q_clear":
        n = 0
        while not B.queue.empty():
            j = B.queue.get_nowait()
            B.queue.task_done()
            n += 1
            if j.get("status_id"):
                B.DROPPED.append((j["chat_id"], j["status_id"]))
            if j.get("live_key"):
                shutil.rmtree(j.get("workdir", ""), ignore_errors=True)
        B.jobs_sync()
        await c.answer(f"Убрал из очереди: {n}. Текущее видео дорежется.")
        await show(c, queue_view())
        return
    elif act == "cut":
        await show(c, cut_view(uid))
    elif act == "digest":
        await show(c, digest_view())
    elif act == "pub":
        await show(c, pub_view())
    elif act == "plat":
        if not allowed(parts[2], "game"):   # кнопка из старого сообщения
            await c.answer(NO_GAME_IG, show_alert=True)
            return await show(c, pub_view())
        plats = [p for p in B.get_global().get("platforms") or ["yt"] if allowed(p, "game")]
        plats.remove(parts[2]) if parts[2] in plats else plats.append(parts[2])
        B.set_setting(uid, "platforms", [p for p in PLAT_NAMES if p in plats] or ["yt"])
        await show(c, pub_view())
    elif act == "platk":
        plats = list(B.get_global().get("platforms_kino") or ["yt"])
        plats.remove(parts[2]) if parts[2] in plats else plats.append(parts[2])
        B.set_setting(uid, "platforms_kino", [p for p in PLAT_NAMES if p in plats] or ["yt"])
        await show(c, pub_view())
    elif act == "repost":
        await show(c, repost_view())
    elif act == "repost_go" and not allowed(parts[3], parts[2]):   # кнопка из старого сообщения
        await c.answer(NO_GAME_IG, show_alert=True)
        return await show(c, repost_view())
    elif act == "repost_go":
        n = await repost_old(bot, c.message.chat.id, parts[2], parts[3])
        await c.answer(f"В очередь публикации: {n}" if n else "Нечего выкладывать", show_alert=not n)
        await show(c, pub_view())
        return
    elif act == "track":   # владелец решил, что трек ни при чём
        outro.set_rights(parts[2], "clean", "вернул владелец")
        await c.answer("Вернул. Трек снова может звучать 30 дней")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    elif act == "pace":   # ответ на итог недели киноканала
        if parts[2] not in map(str, KINO_DAYS):
            return await c.answer()
        B.set_setting(uid, "kino_day", parts[2])
        await c.answer(f"Кино на YouTube: {parts[2]} в день")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    elif act == "g":
        B.set_setting(uid, parts[2], parts[3])
        await show(c, accounts_view() if parts[2] == "yt_vis" else pub_view())
    elif act == "login":
        await c.answer()
        chan = parts[3] if len(parts) > 3 else "game"
        name = social.SITES[parts[2]]["name"] + (" (кино-аккаунт)" if chan == "kino" else " (игровой аккаунт)")
        await c.message.answer(f"🔑 На ПК открывается окно {name}. Войди в аккаунт — жду до 15 минут.")
        ok, info = await asyncio.to_thread(social.login_window, parts[2], 900, chan)
        await c.message.answer(f"✅ {name}: вход выполнен" if ok else f"❌ {name}: {html.escape(info)}")
        return
    elif act == "logins":
        await c.answer("Проверяю…")
        out = []
        try:
            out += await B.yt_status_lines()
            for ch, lab in (("game", "🎮"), ("kino", "🎥")):
                for k in ("tt", "ig"):
                    out.append(f"{'✅' if await asyncio.to_thread(social.status, k, ch) else '❌'} "
                               f"{lab} {social.SITES[k]['name']}")
        except Exception as e:
            out.append(f"Ошибка проверки: {html.escape(str(e)[:150])}")
        await c.message.answer("\n".join(out))
        return
    elif act in ("stats", "stats_r"):
        if act == "stats_r":
            CHAN_CACHE.update(t=0.0, text="")
        await c.answer("Считаю…")
        await show(c, await asyncio.to_thread(stats_view_sync))
        return
    elif act == "cr":
        await c.answer("Проверяю Studio, это около минуты…")
        await copyright_watch(bot, c.message.chat.id)
        return
    elif act == "unpause":
        ytupload.set_pause(parts[2], "")
        await c.answer("Пауза снята")
        await show(c, await asyncio.to_thread(stats_view_sync))
        return
    elif act == "chan":
        AWAIT[uid] = "chan"
        await c.message.answer("Пришли ссылку на свой YouTube-канал или @ник канала.")
    elif act == "set":
        await show(c, set_view(uid))
    elif act == "preset":
        key = parts[2]
        B.apply_preset(uid, key)
        B.set_setting(uid, "_preset_ui", key)
        await show(c, set_view(uid))
    elif act == "s":
        key, val = parts[2], parts[3]
        B.set_setting(uid, key, int(val) if key in ("clips", "kino_cap") else val)
        kino_keys = {"kino_cap", "kino_review", "kino_outro", "edit_style", "kino_frame", "cover", "asr", "movie_music"}
        await show(c, cut_view(uid) if key == "confirm" else set_view(uid, kino=key in kino_keys))
    elif act == "mark":
        AWAIT[uid] = "mark"
        await c.message.answer("Пришли ник для игр и стримов (например <code>@fragment_clips</code>) или "
                               "знак для фильмов с приставкой kino: <code>kino @chronogatetv</code>. "
                               "«нет» — убрать ник для игр.")
    elif act == "help":
        await show(c, (HELP, kb([back()])))
    await c.answer()


from . import cards, verdict  # noqa: E402  (в конце: cards использует функции этого файла)
