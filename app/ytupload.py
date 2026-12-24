"""Публикация на YouTube через браузер (YouTube Studio), как будто загружает сам владелец.

Отдельный профиль Chrome в DATA_DIR/yt-profile: один раз входим в Google руками (login_window),
дальше бот загружает сам и без окон. Если в Studio не нашлась настройка 18+ для взрослого клипа —
загружаем приватно, чтобы ничего не нарушить. При любой ошибке сохраняем скриншот для владельца.
"""
import logging
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

from . import config as cfg
from . import pieces, store

log = logging.getLogger(__name__)

PROFILE = cfg.DATA_DIR / "yt-profile"
STUDIO = "https://studio.youtube.com"
UPLOAD = "https://www.youtube.com/upload"

# Два канала одного Google-аккаунта: у каждого свой профиль браузера (в нём выбран свой канал).
# Перед загрузкой сверяем ID канала в Studio — фильм никогда не уйдёт на игровой канал и наоборот.
CHANNELS = {
    "game": {"id": "UCYVOjmL8AUSexAePgxlyDng", "name": "FRAGMENT Clips", "profile": "yt-profile"},
    "kino": {"id": "UCNJFDMa1rQmgpycq_NCeB0A", "name": "Хроногейт Кино", "profile": "yt-profile-kino"},
}
CHAN_RE = re.compile(r"/channel/(UC[\w-]{22})")


def _chan(chan: str) -> dict:
    return CHANNELS.get(chan) or CHANNELS["game"]


def _profiles(chan: str) -> tuple[Path, Path]:
    """(профиль для Chrome/Edge, профиль для своего Chromium) этого канала."""
    base = cfg.DATA_DIR / _chan(chan)["profile"]
    return base, base.parent / (base.name + "-chromium")


def _seed_profile(chan: str):
    """Новый канал: копируем вход из игрового профиля, чтобы не вводить пароль заново —
    останется только выбрать нужный канал в окне. Не вышло — просто войдёшь в окне сам."""
    if chan == "game":
        return
    junk = shutil.ignore_patterns("Singleton*", "lockfile", "*.lock", "LOCK", "Cache", "Code Cache",
                                  "GPUCache", "GrShaderCache", "ShaderCache", "DawnCache", "Crashpad")
    for src, dst in zip(_profiles("game"), _profiles(chan)):
        if src.exists() and not dst.exists():
            try:
                shutil.copytree(src, dst, ignore=junk)
            except Exception as e:   # часть файлов могла быть занята — копия всё равно годится
                log.warning("копия профиля %s → %s: %s", src.name, dst.name, str(e)[:300])


def _page_channel(page) -> str:
    m = CHAN_RE.search(page.url or "")
    return m.group(1) if m else ""


def _ensure_chromium():
    """Свой Chromium для Playwright (≈150 МБ). Ставим один раз, если его нет."""
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       capture_output=True, text=True, timeout=900)
    log.info("playwright install chromium: %s %s", r.returncode, (r.stdout + r.stderr)[-300:])


_CTX_BROWSER: dict[int, str] = {}   # id(контекста) → каким браузером он запущен


def _browser_file(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt-browser-{chan}.txt"


def _remember(ctx, chan: str):
    """Вход в канал через этот браузер работает — в следующий раз для канала берём его первым."""
    br = _CTX_BROWSER.get(id(ctx))
    if br:
        try:
            _browser_file(chan).write_text(br)
        except Exception:
            pass


_PROFILE_LOCKS: dict[str, threading.Lock] = {}


def _context(p, headless: bool, chan: str = "game"):
    """Браузер с профилем канала. Один профиль — одно окно: Chrome не открывает профиль, который
    уже занят (код 21), поэтому окно входа, проверка и загрузка одного канала ждут друг друга."""
    lock = _PROFILE_LOCKS.setdefault(_chan(chan)["profile"], threading.Lock())
    got = lock.acquire(timeout=900 if headless else 120)
    if not got:   # Chrome всё равно не откроет занятый профиль (код 21) — говорим понятно
        raise RuntimeError(f"браузер канала «{_chan(chan)['name']}» занят другой загрузкой или окном входа — "
                           "повторю позже")
    try:
        ctx = _open_context(p, headless, chan)
    except Exception:
        if got:
            lock.release()
        raise
    if got:
        done = threading.Event()

        def _free(*_):
            if not done.is_set():
                done.set()
                lock.release()
        ctx.on("close", _free)
    return ctx


def _open_context(p, headless: bool, chan: str = "game"):
    main_prof, chromium_prof = _profiles(chan)
    main_prof.mkdir(parents=True, exist_ok=True)
    opts = dict(headless=headless, viewport=None if not headless else {"width": 1400, "height": 900},
                locale="ru-RU", args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
                ignore_default_args=["--enable-automation"])
    if os.name == "nt":   # на Windows песочница Chrome работает: без неё — жёлтая плашка «--no-sandbox»
        opts["chromium_sandbox"] = True
    errors = []
    order = ["chrome", "msedge", "chromium", "chromium-install"]
    # каким браузером в прошлый раз ВОШЛИ в этот канал — его первым. Запоминаем только после
    # успешного входа/загрузки (_remember): если браузер просто не запустился (профиль занят
    # открытым окном), другой канал не должен переезжать в профиль без входа.
    for last in (_browser_file(chan), PROFILE.parent / "yt-browser.txt"):
        if last.exists() and last.read_text().strip() in order:
            order.insert(0, order.pop(order.index(last.read_text().strip())))
            break
    for channel in order:
        try:
            if channel == "chromium-install":   # своего Chromium нет — скачиваем и пробуем ещё раз
                _ensure_chromium()
                channel = "chromium"
            prof = main_prof if channel != "chromium" else chromium_prof
            prof.mkdir(parents=True, exist_ok=True)
            kw = dict(opts, channel=channel) if channel != "chromium" else opts
            if headless:   # без окна браузер называет себя HeadlessChrome — Studio такому не открывает канал
                ua = _real_ua(p, prof, kw, channel)
                if ua:
                    kw = dict(kw, user_agent=ua)
            try:
                ctx = p.chromium.launch_persistent_context(str(prof), **kw)
            except Exception:
                if not kw.get("chromium_sandbox"):
                    raise
                kw = {k: v for k, v in kw.items() if k != "chromium_sandbox"}   # песочница не завелась — как раньше
                ctx = p.chromium.launch_persistent_context(str(prof), **kw)
            log.info("youtube: браузер %s (%s)", channel, chan)
            _CTX_BROWSER[id(ctx)] = channel
            return ctx
        except Exception as e:
            errors.append(f"{channel}: {str(e)[:400]}")
            log.warning("browser %s: %s", channel, str(e)[:600])
    raise RuntimeError("не запустился браузер для YouTube: " + " | ".join(x[:150] for x in errors))


def _real_ua(p, prof, kw, channel) -> str:
    """User-Agent как у обычного Chrome той же версии (без слова Headless). Узнаём один раз и запоминаем."""
    f = PROFILE.parent / f"yt-ua-{channel}.txt"
    if f.exists() and f.read_text().strip():
        return f.read_text().strip()
    try:
        ctx = p.chromium.launch_persistent_context(str(prof), **kw)
        try:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            ua = pg.evaluate("navigator.userAgent")
        finally:
            ctx.close()
        ua = ua.replace("HeadlessChrome", "Chrome")
        f.write_text(ua)
        return ua
    except Exception as e:
        log.warning("не узнал user-agent: %s", e)
        return ""


LAST_URL = {"url": ""}   # где остановилась Studio при проверке — для подсказки


def _logged_in(page) -> bool:
    return "accounts.google.com" not in page.url and "ServiceLogin" not in page.url


def _has_cookies(ctx) -> bool:
    """Вход в Google+YouTube виден по кукам — даже если Studio открылась не на странице канала
    (несколько каналов, канал-бренд, окно выбора канала)."""
    names = {(c["name"], "youtube" in c["domain"]) for c in ctx.cookies() if c.get("value")}
    return ("LOGIN_INFO", True) in names and ("SID", True) in names


def no_channel(chan: str) -> str:
    return (f"вход есть, но в этом окне выбран не тот канал. Нажми «Войти: {_chan(chan)['name']}», "
            f"в окне на ПК нажми на аватар → «Сменить аккаунт» и выбери канал «{_chan(chan)['name']}», "
            "подожди, пока откроется его Studio")




VERIFY_RE = re.compile(r"Подтверждение личности|подтвердите личность|Verify it.s you|confirm it.s you", re.I)


def _verify_flag(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt-verify-{chan}.txt"


def needs_verify(chan: str = "game") -> bool:
    return _verify_flag(chan).exists()


def _verify_visible(page) -> bool:
    try:
        return bool(VERIFY_RE.search(page.locator("body").inner_text(timeout=3000)))
    except Exception:
        return False


LIMIT_RE = re.compile(r"Загрузка недоступна|через 24 час|daily upload limit|Upload limit", re.I)
LIMIT_HOURS = 24


def _limit_flag(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt-limit-{chan}.txt"


def limit_until(chan: str = "game") -> float:
    """До какого времени (unix) канал упёрся в суточный лимит загрузок; 0 — лимита нет."""
    try:
        t = float(_limit_flag(chan).read_text())
    except Exception:
        return 0.0
    if t <= time.time():
        _limit_flag(chan).unlink(missing_ok=True)
        return 0.0
    return t


# Сколько осталось загрузок, YouTube не сообщает ни в API, ни в Studio. Поэтому считаем сами:
# каждую успешную загрузку пишем в журнал, а когда канал упирается в лимит — запоминаем, сколько
# загрузок было за последние 24 ч. Это и есть «потолок» канала (он у каждого канала свой и может меняться).
UPLOG = cfg.DATA_DIR / "yt-uploads.json"     # {"game": [unix, ...], "kino": [...]} — успешные загрузки за 48 ч
CAPS = cfg.DATA_DIR / "yt-limit-caps.json"   # {"game": {"cap": 15, "ts": unix}} — сколько было, когда упёрлись
DAY = 24 * 3600


def _jload(f: Path) -> dict:
    return store.read_json(f, {}) or {}


def _uploads(chan: str) -> list[float]:
    return sorted(t for t in _jload(UPLOG).get(chan, []) if t > time.time() - DAY)


def _note_upload(chan: str):
    def add(d):   # игровой и кино-канал грузятся параллельно — пишем под общей блокировкой
        d = d or {}
        d[chan] = [t for t in d.get(chan, []) if t > time.time() - 2 * DAY] + [time.time()]
        return d
    store.update_json(UPLOG, add, {})


def _note_limit(chan: str):
    cap = len(_uploads(chan))
    store.update_json(CAPS, lambda d: {**(d or {}), chan: {"cap": cap, "ts": time.time()}}, {})


def limit_status(chan: str) -> dict:
    """Состояние лимита канала:
    blocked — до какого времени бот не грузит (YouTube пишет «через 24 часа»), 0 — можно грузить;
    used — загрузок через бота за последние 24 ч; cap — сколько было, когда канал последний раз упёрся
    (None — ещё не упирался); left — примерно сколько ещё можно сейчас; next_free — когда освободится
    следующая загрузка, если окно у YouTube «скользящее» (самая старая загрузка выпадет из суток)."""
    ups, info = _uploads(chan), _jload(CAPS).get(chan) or {}
    cap = info.get("cap") or None
    st = {"blocked": limit_until(chan), "used": len(ups), "cap": cap, "left": None, "next_free": 0.0}
    if cap:
        st["left"] = max(cap - len(ups), 0)
        if len(ups) >= cap:
            st["next_free"] = ups[len(ups) - cap] + DAY
    elif st["blocked"] and ups:
        st["next_free"] = ups[0] + DAY
    return st


def _when(t: float) -> str:
    left = int(max(t - time.time(), 0) / 60)
    return time.strftime("%d.%m %H:%M", time.localtime(t)) + f" (через {left // 60} ч {left % 60} мин)"


def limits_text() -> str:
    """Строки для Telegram: у какого канала когда снова можно выкладывать."""
    lines = []
    for chan, ch in CHANNELS.items():
        st = limit_status(chan)
        cap = f" из ~{st['cap']}" if st["cap"] else ""
        head = f"<b>{ch['name']}</b>: за 24 ч выложено {st['used']}{cap}"
        if paused(chan):
            lines.append(f"⏸ {head} — пауза ({paused(chan)[:60]})")
        elif needs_verify(chan):
            lines.append(f"🔑 {head} — YouTube ждёт подтверждения личности")
        elif st["blocked"]:
            soon = f"; может открыться раньше — {_when(st['next_free'])}" \
                if st["next_free"] and st["next_free"] < st["blocked"] - 1800 else ""
            lines.append(f"⛔ {head} — лимит. Бот повторит после {_when(st['blocked'])}{soon}")
        elif st["left"] == 0 and st["next_free"] > time.time():
            lines.append(f"⚠️ {head} — скорее всего, на пределе. Следующая загрузка освободится {_when(st['next_free'])}")
        elif st["left"] is not None:
            lines.append(f"✅ {head} — можно выкладывать, примерно ещё {st['left']}")
        else:
            lines.append(f"✅ {head} — можно выкладывать (потолок канала ещё не известен)")
    return "\n".join(lines)


def limit_msg(chan: str) -> str:
    t = time.strftime("%d.%m %H:%M", time.localtime(limit_until(chan) or time.time() + LIMIT_HOURS * 3600))
    return (f"Канал «{_chan(chan)['name']}» упёрся в суточный лимит загрузок YouTube (у неподтверждённых каналов "
            f"он маленький). Клип отложен — бот сам загрузит его после {t}. Чтобы лимит стал больше, подтверди "
            "канал по телефону: youtube.com/verify (войди в аккаунт этого канала).")


def _pause_flag(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt-pause-{chan}.txt"


def paused(chan: str = "game") -> str:
    """Причина паузы канала (страйк за авторские права) или пусто."""
    f = _pause_flag(chan)
    return f.read_text(encoding="utf-8") if f.exists() else ""


def set_pause(chan: str, reason: str = ""):
    if reason:
        _pause_flag(chan).write_text(reason, encoding="utf-8")
    else:
        _pause_flag(chan).unlink(missing_ok=True)


STRIKE_RE = re.compile(r"предупреждени\w* о нарушении авторских прав|copyright strike|удален\w* по жалобе|"
                       r"takedown", re.I)


STRIKE_HELP_RE = re.compile(r"как избежать|узна\w*|подробн\w*|что так\w*|советы|справк|правил\w* сообществ|"
                            r"learn|how to|what is|tips|help|\bнет\b|отсутству\w*|\bnone\b|\bno\b|:\s*0\b", re.I)


def strike_line(texts: list[str]) -> str:
    """Строка Studio о настоящем страйке или пусто. Справочные карточки на главной («Как избежать
    предупреждений о нарушении авторских прав…», «Подробнее») страйком не считаем — раньше из-за них
    проверка писала «страйк», хотя его не было."""
    for tx in texts:
        for line in tx.splitlines():
            line = line.strip()
            core = re.sub(r"(?i)\s*(подробнее|узнать (больше|подробнее)|learn more)\.?\s*$", "", line)
            if core and len(core) <= 160 and STRIKE_RE.search(core) and not STRIKE_HELP_RE.search(core):
                return core
    return ""


def copyright_check(chan: str = "game") -> dict:
    """Смотрит Studio канала: сколько роликов с отметкой «Авторские права» (заявки Content ID)
    и нет ли предупреждений (страйков). {'ok', 'claims', 'strike', 'error'}"""
    from playwright.sync_api import sync_playwright
    want = _chan(chan)
    res = {"ok": False, "claims": 0, "strike": False, "error": ""}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            texts = []
            for path in ("videos/short", "videos/upload", ""):   # Shorts, длинные видео, главная (там страйки)
                page.goto(f"{STUDIO}/channel/{want['id']}/{path}", wait_until="domcontentloaded", timeout=90000)
                page.wait_for_timeout(7000)
                if "accounts.google.com" in page.url:
                    raise RuntimeError("не выполнен вход")
                texts.append(page.locator("body").inner_text(timeout=10000))
            res["claims"] = sum(len(re.findall(r"^\s*(Авторские права|Copyright)\s*$", tx, re.M | re.I))
                                for tx in texts[:2])
            # другие отметки в колонке «Ограничения» списка видео (для проверки теневого бана)
            for name, rx in (("age", r"Возрастн\w* ограничени\w*|Age restriction"),
                             ("rules", r"Нарушени\w* правил|Community guidelines"),
                             ("kids", r"Для детей|Made for kids"),
                             ("brand", r"Неприемлем\w* для рекламодател\w*|Not advertiser.friendly")):
                res[name] = sum(len(re.findall(rf"^\s*({rx})\s*$", tx, re.M | re.I)) for tx in texts[:2])
            hit = strike_line(texts)
            res["strike"], res["strike_text"] = bool(hit), hit
            res["ok"] = True
        except Exception as e:
            res["error"] = str(e)[:200]
        finally:
            ctx.close()
    return res


def _strip_tags(text: str, tags: list[str]) -> str:
    for t in tags:
        text = re.sub(r"(?i)\s*" + re.escape(t) + r"(?![\w])", "", text)
    return text


def retag(title: str, desc: str, add: str, remove: list[str], nick: str = "", line: str = "") -> tuple[str, str]:
    """Название и описание с тегами одной кампании: свои — в конце (в названии перед #shorts),
    чужие — убраны. Не влезает в 100 символов — режем текст, а не теги.
    nick — ник стримера в название (если кампания требует), line — обязательная строка в начало описания."""
    words = add.split()
    core = re.sub(r"\s*#shorts\b", "", _strip_tags(title, remove + words), flags=re.I).strip()
    if nick and nick.lower() not in title.lower():
        words = [f"| {nick}"] + words
    tail = " ".join(words + ["#shorts"])
    room = 100 - len(tail) - 1
    if len(core) > room:
        core = core[:max(10, room - 1)].rstrip(" |,.") + "…"
    new_t = f"{core} {tail}".strip()[:100]
    body = re.sub(r"\n{3,}", "\n\n", _strip_tags(desc, remove + add.split())).strip()
    if line and line.lower() not in body.lower():
        body = f"{line}\n\n{body}".strip()
    return new_t, (body + "\n\n" + add).strip()[:4900]


def _delete_video(page, vid: str) -> bool:
    """Удалить видео навсегда через Studio (страница видео → ⋮ → «Удалить навсегда»). Проверяем, что исчезло."""
    try:
        _click_first(page, ["#close-button", "ytcp-button#close-button"], 2000)   # закрыть окно загрузки
    except Exception:
        pass
    page.goto(f"{STUDIO}/video/{vid}/edit", wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(4000)
    if not _click_first(page, ["ytcp-video-details-section #overflow-menu-button", "#overflow-menu-button",
                               "ytcp-icon-button[aria-label*='Ещё']", "ytcp-icon-button[aria-label*='More']"], 8000):
        return False
    page.wait_for_timeout(800)
    if not _click_first(page, ["text=/Удалить навсегда/i", "text=/Delete forever/i", "text=/^Удалить$/"], 6000):
        return False
    page.wait_for_timeout(1000)
    _click_first(page, ["ytcp-confirmation-dialog #checkbox", "#confirm-checkbox", "tp-yt-paper-checkbox"], 4000)
    page.wait_for_timeout(500)
    if not _click_first(page, ["ytcp-confirmation-dialog #confirm-button", "#confirm-button",
                               "button:has-text('Удалить навсегда')", "button:has-text('Delete forever')"], 6000):
        return False
    page.wait_for_timeout(5000)
    gone = video_gone(page, vid)
    if gone is None:   # Studio явно не сказала — спрашиваем YouTube снаружи
        gone = public_gone(vid)
    log.info("видео %s удалено: %s", vid, gone)
    return bool(gone)


def video_gone(page, vid: str, wait_s: int = 30):
    """Удалено ли видео по странице Studio: True — явный признак (Studio увела со страницы видео),
    False — поле названия на месте (видео живо), None — не понять (долгая загрузка, слетел вход, ошибка
    страницы). Текст страницы не читаем: слово «удалено» бывает и в описании живого ролика."""
    try:
        page.goto(f"{STUDIO}/video/{vid}/edit", wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        log.warning("проверка удаления %s: %s", vid, str(e)[:150])
        return None
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if "accounts.google.com" in page.url:
            return None
        try:
            if page.locator("#title-textarea #textbox").first.is_visible():
                return False
            if page.locator("ytcp-app").count() and f"/video/{vid}" not in page.url:
                return True   # Studio сама увела со страницы несуществующего видео
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return None


def public_gone(vid: str, tries: int = 4, pause: int = 10) -> bool:
    """Снаружи (yt-dlp): YouTube отвечает «видео недоступно/удалено». «Приватное», «войдите» и сетевые
    ошибки удалением не считаем."""
    from yt_dlp import YoutubeDL
    for k in range(tries):
        try:
            with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
                            "ignore_no_formats_error": True, "socket_timeout": 30}) as y:
                y.extract_info(f"https://www.youtube.com/shorts/{vid}", download=False)
        except Exception as e:
            msg = str(e)
            if re.search(r"private|sign in|войд|приват|timed out|connection|network", msg, re.I):
                pass
            elif re.search(r"video unavailable|has been removed|no longer available|does not exist|"
                           r"недоступно|удален", msg, re.I):
                return True
        if k < tries - 1:
            time.sleep(pause)
    return False


def cookies_file(chan: str = "game", max_age: int = 6 * 3600) -> Path | None:
    """Куки YouTube из профиля браузера канала (там уже выполнен вход) → cookies.txt для yt-dlp.
    Без них YouTube на скачивание отвечает «Sign in to confirm you're not a bot». Обновляем раз в 6 часов."""
    from playwright.sync_api import sync_playwright
    out = cfg.DATA_DIR / f"yt_cookies_{chan}.txt"
    if out.exists() and time.time() - out.stat().st_mtime < max_age:
        return out
    try:
        with sync_playwright() as p:
            ctx = _context(p, headless=True, chan=chan)
            try:
                cks = [c for c in ctx.cookies() if any(d in c.get("domain", "") for d in ("youtube.com", "google.com"))]
            finally:
                ctx.close()
    except Exception as e:
        log.warning("куки профиля не взялись: %s", e)
        return out if out.exists() else None
    if not any(c["name"] in ("SID", "__Secure-3PSID", "LOGIN_INFO") for c in cks):
        log.warning("в профиле канала %s нет входа в YouTube — куки не годятся", chan)
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for c in cks:
        dom = c["domain"]
        lines.append("\t".join([dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path", "/"),
                                "TRUE" if c.get("secure") else "FALSE", str(int(c.get("expires") or 0) if
                                (c.get("expires") or 0) > 0 else 0), c["name"], c["value"]]))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def set_campaign_tags(video_ids: list[str], add: str, remove: list[str], chan: str = "game",
                      progress=None, nick: str = "", line: str = "") -> dict:
    """Через YouTube API (если вход в API сделан), что не вышло — через Studio в браузере."""
    from . import ytapi
    if not ytapi.available(chan):
        return _set_campaign_tags_studio(video_ids, add, remove, chan, progress, nick, line)
    out = {"done": [], "skipped": [], "failed": {}}
    words, rest = add.split(), []
    try:
        cur = ytapi.info(chan, video_ids)
    except Exception as e:
        log.warning("ytapi info: %s — через Studio", e)
        return _set_campaign_tags_studio(video_ids, add, remove, chan, progress, nick, line)
    for n, vid in enumerate(video_ids, 1):
        progress and progress(f"🏷 YouTube API: {n}/{len(video_ids)}…")
        if vid not in cur:
            out["failed"][vid] = "видео не найдено на канале"
            continue
        try:
            t, d = cur[vid]["title"], cur[vid]["desc"]
            new_t, new_d = retag(t, d, add, remove, nick, line)
            if new_t == t and new_d == d:
                out["skipped"].append(vid)
                continue
            ytapi.update_text(chan, vid, new_t, new_d)
            got = ytapi.info(chan, [vid]).get(vid, {})   # проверка: правка правда сохранилась
            text = (got.get("title", "") + "\n" + got.get("desc", "")).lower()
            if not all(text.count(w.lower()) >= 2 for w in words) or \
                    any(re.search(r"(?i)" + re.escape(x) + r"(?![\w])", text) for x in remove):
                raise RuntimeError("после сохранения теги не те")
            out["done"].append(vid)
        except Exception as e:
            log.warning("ytapi retag %s: %s — попробую через Studio", vid, e)
            rest.append(vid)
    if rest:
        r = _set_campaign_tags_studio(rest, add, remove, chan, progress, nick, line)
        for k in ("done", "skipped"):
            out[k] += r[k]
        out["failed"].update(r["failed"])
        out["missing"] = r.get("missing", {})
        out["shot"] = r.get("shot")
    return out


TAG_TB = "#title-textarea #textbox, ytcp-video-title #textbox"
TAG_DB = "#description-textarea #textbox, #description-container #textbox, ytcp-video-description #textbox"
DEBUG_KEEP = 20   # сколько последних скринов/HTML сбоев Studio держать в data/debug


def _studio_debug(page, tag: str):
    """Скрин и HTML страницы при сбое — чтобы было видно, на чём остановилась Studio. Путь к скрину или None.
    Старые файлы того же вида чистим: держим последние DEBUG_KEEP."""
    d = cfg.DATA_DIR / "debug"
    shot = None
    try:
        d.mkdir(parents=True, exist_ok=True)
        base = f"{tag}_{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            page.screenshot(path=str(d / f"{base}.png"), full_page=False)
            shot = d / f"{base}.png"
        except Exception as e:
            log.warning("скрин Studio: %s", str(e)[:150])
        try:
            (d / f"{base}.html").write_text(page.content(), encoding="utf-8")
        except Exception as e:
            log.warning("HTML Studio: %s", str(e)[:150])
        prefix = tag.split("_")[0] + "_"
        old = sorted((f for f in d.iterdir() if f.name.startswith(prefix)), key=lambda f: f.stat().st_mtime)
        for f in old[:-DEBUG_KEEP]:
            f.unlink(missing_ok=True)
    except Exception as e:
        log.warning("отладка Studio: %s", str(e)[:150])
    return shot


def _short_err(e) -> str:
    """Причина для владельца: без простыни Playwright (Call log, локаторы)."""
    t = str(e).strip()
    if "Timeout" in t and "exceeded" in t:
        return "Studio не ответила вовремя"
    return t.splitlines()[0][:150] if t else type(e).__name__


def _studio_channel(page, chan: str) -> str:
    """Открыть Studio нужного канала, чтобы ссылки на ролики открывались в нём (у владельца несколько
    каналов, Studio помнит последний). '' — открылась, иначе понятная причина."""
    want = _chan(chan)
    page.goto(f"{STUDIO}/channel/{want['id']}" if want.get("id") else STUDIO,
              wait_until="domcontentloaded", timeout=90000)
    try:
        page.wait_for_url(CHAN_RE, timeout=40000)
    except Exception:
        pass
    if not _logged_in(page):
        return f"не выполнен вход в YouTube — нажми «Войти: {want['name']}» в меню публикации"
    got = _page_channel(page)
    if want.get("id") and got != want["id"]:
        return f"Studio открыла не тот канал ({got or 'никакой'}) — " + no_channel(chan)
    return ""


STUDIO_ERR_RE = re.compile(r"Произошла ошибка|Something went wrong|Oops", re.I)


class StudioMissing(RuntimeError):
    """Studio канала не открывает ролик: удалён или не на этом канале. Повторять бессмысленно."""


def _skip_file() -> Path:
    return cfg.DATA_DIR / "campfix-skip.json"


def campfix_skip_ids() -> set[str]:
    """Ролики, которые автоисправление больше не трогает: удалённые ботом (deleted.jsonl) и те, что
    Studio канала не открыла («Произошла ошибка» дважды)."""
    out = set()
    try:
        for ln in (cfg.DATA_DIR / "deleted.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                out.add(json.loads(ln)["id"])
            except (ValueError, KeyError, TypeError):
                pass
    except OSError:
        pass
    try:
        out |= set(json.loads(_skip_file().read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        pass
    return out


def _skip_add(vid: str, why: str):
    try:
        cur = json.loads(_skip_file().read_text(encoding="utf-8"))
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    cur[vid] = {"ts": time.time(), "why": why[:150]}
    _skip_file().write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")


def _studio_error(page) -> bool:
    """Studio показала свою страницу ошибки («Произошла ошибка») вместо редактора."""
    try:
        return bool(STUDIO_ERR_RE.search(page.locator("body").inner_text(timeout=3000)))
    except Exception:
        return False


def _wait_editor(page, vid: str, chan: str, wait_s: int = 60):
    """Дождаться полей названия и описания на странице ролика. Вместо слепого ожидания — смотрим, что
    случилось: слетел вход, просят подтвердить личность, Studio увела со страницы ролика (его нет на
    этом канале или он удалён), всплывашка закрыла страницу (жмём Esc). Вернуть (поле описания, поле
    названия) или RuntimeError с понятной причиной."""
    name = _chan(chan)["name"]
    t0, last_esc, n, reloaded = time.time(), time.time(), 0, False
    while time.time() - t0 < wait_s:
        if not _logged_in(page):
            raise RuntimeError(f"не выполнен вход в YouTube — нажми «Войти: {name}» в меню публикации")
        try:
            dbox, tbox = page.locator(TAG_DB).first, page.locator(TAG_TB).first
            if dbox.is_visible() and tbox.is_visible():
                return dbox, tbox
            if page.locator("ytcp-app").count() and f"/video/{vid}" not in (page.url or ""):
                raise RuntimeError(f"Studio не открыла ролик: его нет на канале «{name}» или он удалён")
        except RuntimeError:
            raise
        except Exception:
            pass
        n += 1
        if n % 5 == 0 and _verify_visible(page):
            raise RuntimeError(f"Google просит подтвердить личность для «{name}» — нажми «Войти: {name}»")
        if n % 5 == 0 and _studio_error(page):
            if reloaded:   # ошибка и после перезагрузки — Studio этого канала ролик не откроет
                raise StudioMissing(f"Studio канала «{name}» не открывает ролик («Произошла ошибка»): "
                                    "он удалён или выложен на другой канал")
            reloaded = True
            try:
                page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
        if time.time() - last_esc > 10:   # окно «Что нового»/подсказка поверх страницы
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            last_esc = time.time()
        page.wait_for_timeout(1000)
    where = re.sub(r"^https?://[^/]+", "", page.url or "")[:60] or "пусто"
    raise RuntimeError(f"за {wait_s} с в Studio не появилось поле описания (страница {where})")


def _set_campaign_tags_studio(video_ids: list[str], add: str, remove: list[str], chan: str = "game",
                              progress=None, nick: str = "", line: str = "") -> dict:
    """Привести уже выложенные видео к одной кампании: теги этого стримера — в название и описание,
    теги ДРУГИХ стримеров — убрать (чужие теги на видео = нарушение условий обоих).
    {'done': [...], 'skipped': [...] уже так, 'failed': {id: причина}, 'missing': {id: причина} — Studio
    канала их не открывает (удалены/чужие, больше не трогаем), 'shot': скрин первого сбоя или None}"""
    from playwright.sync_api import sync_playwright
    out = {"done": [], "skipped": [], "failed": {}, "missing": {}, "shot": None}
    words = add.split()
    TB, DB = TAG_TB, TAG_DB
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            try:
                why = _studio_channel(page, chan)
            except Exception as e:
                why = "Studio не открылась: " + _short_err(e)
            if why:
                out["shot"] = _studio_debug(page, "campfix_channel")
                log.warning("campfix: %s", why)
                out["failed"] = {vid: why[:150] for vid in video_ids}
                return out
            for n, vid in enumerate(video_ids, 1):
                progress and progress(f"🏷 Studio: {n}/{len(video_ids)}…")
                try:
                    page.goto(f"{STUDIO}/video/{vid}/edit", wait_until="domcontentloaded", timeout=90000)
                    dbox, tbox = _wait_editor(page, vid, chan)
                    page.wait_for_timeout(2000)
                    cur_d = (dbox.inner_text(timeout=5000) or "").strip()
                    cur_t = (tbox.inner_text(timeout=5000) or "").strip()
                    new_t, new_d = retag(cur_t, cur_d, add, remove, nick, line)
                    if new_t == cur_t and new_d == cur_d:
                        out["skipped"].append(vid)
                        continue
                    if new_t != cur_t:
                        _type_box(page, TB, new_t)
                    if new_d != cur_d:
                        _type_box(page, DB, new_d)
                    if not _click_first(page, ["ytcp-button#save", "#save", "button:has-text('Сохранить')",
                                               "button:has-text('Save')"], 10000):
                        raise RuntimeError("не нажимается «Сохранить»")
                    page.wait_for_timeout(4000)
                    page.reload(wait_until="domcontentloaded")   # проверка: правка правда сохранилась
                    dbox, tbox = _wait_editor(page, vid, chan)
                    page.wait_for_timeout(2000)
                    got = ((tbox.inner_text(timeout=5000) or "") + "\n" + (dbox.inner_text(timeout=5000) or "")).lower()
                    if not all(got.count(w.lower()) >= 2 for w in words):
                        raise RuntimeError("после сохранения тегов нет в названии или описании")
                    if any(re.search(r"(?i)" + re.escape(t) + r"(?![\w])", got) for t in remove):
                        raise RuntimeError("после сохранения остались чужие теги")
                    if (nick and nick.lower() not in got) or (line and line.lower() not in got):
                        raise RuntimeError("после сохранения нет ника или обязательной строки")
                    out["done"].append(vid)
                except StudioMissing as e:
                    why = str(e)
                    try:
                        if public_gone(vid, tries=1, pause=0):
                            why = "ролик удалён с YouTube"
                    except Exception:
                        pass
                    out["missing"][vid] = why[:150]
                    _skip_add(vid, why)
                    log.info("campfix %s: %s — больше не трогаю", vid, why)
                except Exception as e:
                    out["failed"][vid] = _short_err(e)
                    log.warning("campfix %s: %s", vid, str(e)[:300])
                    if out["shot"] is None:
                        out["shot"] = _studio_debug(page, f"campfix_{vid}")
        finally:
            ctx.close()
    return out


def delete_videos(video_ids: list[str], chan: str = "game", progress=None, why: str = "campfix: не по теме") -> dict:
    """Удалить ролики канала навсегда: через YouTube API, что не вышло — через Studio. {'done', 'failed'}.
    Вызывать только после явного подтверждения владельца: вернуть нельзя."""
    from . import ytapi
    out = {"done": [], "failed": {}}
    rest = list(video_ids)
    if ytapi.available(chan):
        rest = []
        for n, vid in enumerate(video_ids, 1):
            progress and progress(f"🗑 YouTube API: удаляю {n}/{len(video_ids)}…")
            try:
                ytapi.delete(chan, vid)
                out["done"].append(vid)
            except Exception as e:
                log.warning("ytapi delete %s: %s — через Studio", vid, e)
                rest.append(vid)
    if rest:
        r = _delete_videos_studio(rest, chan, progress)
        out["done"] += r["done"]
        out["failed"].update(r["failed"])
    with (cfg.DATA_DIR / "deleted.jsonl").open("a", encoding="utf-8") as f:
        for vid in out["done"]:
            f.write(json.dumps({"ts": time.time(), "id": vid, "chan": chan, "why": why}, ensure_ascii=False) + "\n")
    return out


def _delete_videos_studio(video_ids: list[str], chan: str = "game", progress=None) -> dict:
    from playwright.sync_api import sync_playwright
    out = {"done": [], "failed": {}}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            for n, vid in enumerate(video_ids, 1):
                progress and progress(f"🗑 Studio: удаляю {n}/{len(video_ids)}…")
                try:
                    page.goto(f"{STUDIO}/video/{vid}/edit", wait_until="domcontentloaded", timeout=90000)
                    if "accounts.google.com" in page.url:
                        raise RuntimeError("не выполнен вход")
                    if _delete_video(page, vid):
                        out["done"].append(vid)
                    else:
                        out["failed"][vid] = "Studio не дала удалить (кнопки не нашлись или ролик остался)"
                except Exception as e:
                    out["failed"][vid] = str(e)[:150]
        finally:
            ctx.close()
    return out


def verify_msg(chan: str) -> str:
    return (f"Google просит подтвердить личность для канала «{_chan(chan)['name']}». Загрузки на этот канал "
            "поставлены на паузу, чтобы не злить YouTube. Нажми «🔑 Войти» для этого канала: на ПК откроется окно "
            "загрузки, нажми там «Далее» и подтверди (пароль или телефон). После этого бот продолжит сам.")


def login_window(chan: str = "game", timeout: int = 900) -> tuple[bool, str]:
    """Открывает окно на ПК: владелец входит в Google и выбирает канал, бот ждёт до timeout секунд.
    Успех — только когда в Studio открыт именно нужный канал (по его ID)."""
    from playwright.sync_api import sync_playwright
    want = _chan(chan)
    _seed_profile(chan)
    with sync_playwright() as p:
        ctx = _context(p, headless=False, chan=chan)
        try:   # при любой ошибке (тайм-аут страницы) закрываем окно — иначе профиль заблокирован до перезапуска
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            # если аккаунт уже вошёл, Studio сама переключится на канал по ссылке (у владельца есть к нему доступ)
            page.goto(f"{STUDIO}/channel/{want['id']}", wait_until="domcontentloaded")
            if cfg.YT_EMAIL and not _logged_in(page):
                # почта уже подставлена — печатать почти ничего не нужно: «Далее» и подтверждение на телефоне
                from urllib.parse import quote
                page.goto("https://accounts.google.com/ServiceLogin?service=youtube&passive=true&hl=ru"
                          f"&Email={quote(cfg.YT_EMAIL)}&login_hint={quote(cfg.YT_EMAIL)}"
                          f"&continue={quote(STUDIO + '/channel/' + want['id'])}", wait_until="domcontentloaded")
            if needs_verify(chan):   # Google просил подтвердить личность — открываем загрузку, там всплывёт окно
                page.goto(UPLOAD, wait_until="domcontentloaded")
                t0, seen = time.time(), False
                while time.time() - t0 < timeout and ctx.pages:
                    vis = _verify_visible(page) or "accounts.google.com" in page.url
                    seen = seen or vis
                    # окно проверки было и пропало — пройдена; не появилось за 2 минуты, а страница загрузки
                    # открыта (вход есть, файл выбрать можно) — Google проверку больше не просит
                    if (seen and not vis and "upload" in page.url) or \
                            (not seen and time.time() - t0 > 120 and _logged_in(page)
                             and page.locator("input[type=file]").count() > 0):
                        _verify_flag(chan).unlink(missing_ok=True)
                        time.sleep(3)
                        ctx.close()
                        return True, f"{want['name']}: личность подтверждена, загрузки продолжатся"
                    time.sleep(2)
                try:
                    ctx.close()
                except Exception:
                    pass
                return False, "не дождался подтверждения личности (15 минут)"
            t0 = time.time()
            checked = 0.0
            while time.time() - t0 < timeout:
                try:
                    if not ctx.pages:   # окно закрыли руками
                        break
                    # раз в 20 с: вход есть → какой канал Studio открывает по умолчанию? Нужный — готово.
                    # Не тот — ждём дальше: владелец переключает канал через аватар.
                    if time.time() - checked > 20 and _has_cookies(ctx):
                        checked = time.time()
                        # Studio нужного канала уже открыта в окне — загрузка пойдёт по прямой ссылке на канал
                        if any(_page_channel(pg) == want["id"] for pg in ctx.pages) or _can_open(ctx, want["id"]):
                            _remember(ctx, chan)
                            ctx.close()
                            return True, want["name"]
                except Exception as e:
                    log.warning("login_window: %s", str(e)[:200])
                time.sleep(2)
            try:
                ctx.close()
            except Exception:
                pass
            return False, f"не дождался, пока откроется Studio канала «{want['name']}» (15 минут)"
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _channel_id(ctx) -> str:
    """ID канала, который Studio открывает в этом профиле по умолчанию; пусто — не открыла."""
    page = ctx.new_page()
    try:
        page.goto(STUDIO, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_url(CHAN_RE, timeout=40000)
        except Exception:
            LAST_URL["url"] = page.url
            return ""
        return _page_channel(page)
    except Exception:
        return ""
    finally:
        page.close()


def _can_open(ctx, cid: str) -> bool:
    """Открывается ли Studio канала по прямой ссылке (канал-бренд того же аккаунта)."""
    page = ctx.new_page()
    try:
        page.goto(f"{STUDIO}/channel/{cid}", wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_url(CHAN_RE, timeout=40000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        return _page_channel(page) == cid
    except Exception:
        return False
    finally:
        page.close()


def status(chan: str = "game") -> tuple[bool, str]:
    from playwright.sync_api import sync_playwright
    want = _chan(chan)
    if not any(pr.exists() for pr in _profiles(chan)):
        return False, "вход не выполнен"
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        try:
            if not _has_cookies(ctx):
                return False, "вход не выполнен"
            cid = _channel_id(ctx)
            if cid == want["id"] or _can_open(ctx, want["id"]):
                _remember(ctx, chan)
                return True, want["name"]
            if not cid:
                return False, f"{no_channel(chan)} (Studio остановилась на {LAST_URL['url'][:80]})"
            return False, f"выбран чужой канал {cid}. " + no_channel(chan)
        finally:
            ctx.close()


def _click_first(page, selectors, timeout=4000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            try:
                loc.click()
            except Exception:   # поверх окна бывает прозрачная подложка — тогда жмём мимо неё, но только живую кнопку
                if not loc.evaluate("el => !el.disabled && !el.hasAttribute('disabled') "
                                    "&& el.getAttribute('aria-disabled') !== 'true'"):
                    continue
                loc.evaluate("el => el.click()")
            return True
        except Exception:
            continue
    return False


# Обложки: у канала без права на них Studio отказывает каждый раз — после трёх отказов подряд сутки не пробуем
THUMB_FAILS, THUMB_REST = 3, 24 * 3600


def _thumb_file(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt-thumb-{chan}.json"


def thumb_resting(chan: str) -> bool:
    return float((store.read_json(_thumb_file(chan), {}) or {}).get("until") or 0) > time.time()


def note_thumb(chan: str, ok: bool) -> bool:
    """Итог обложки. True — попытки остановлены только что, об этом надо сказать владельцу (один раз)."""
    if ok:
        store.write_json(_thumb_file(chan), {})
        return False
    d = store.read_json(_thumb_file(chan), {}) or {}
    n = int(d.get("n") or 0) + 1
    tell = n >= THUMB_FAILS and not d.get("told")
    store.write_json(_thumb_file(chan), {"n": n, "until": time.time() + THUMB_REST if n >= THUMB_FAILS else 0,
                                         "told": bool(d.get("told") or tell)})
    return tell


def _thumb_hint(page) -> str:
    """Почему Studio не даёт свою обложку: у плитки загрузки вместо надписи «?», подсказка — при наведении
    (обычно «подтвердите канал по телефону»). Пусто, если подсказки нет."""
    try:
        icon = page.locator("ytcp-thumbnails-compact-editor-uploader [icon*='help'], "
                            "ytcp-thumbnails-compact-editor-uploader [aria-label*='Справк'], "
                            "ytcp-thumbnails-compact-editor-uploader [aria-label*='help' i]").first
        if not icon.count():
            return ""
        icon.hover(timeout=3000)
        page.wait_for_timeout(1200)
        tip = page.locator("tp-yt-paper-tooltip:visible, ytcp-paper-tooltip:visible, [role=tooltip]:visible").first
        return re.sub(r"\s+", " ", tip.inner_text(timeout=2000)).strip()[:200] if tip.count() else ""
    except Exception:
        return ""


def _type_box(page, sel: str, text: str):
    """Вписать текст в поле Studio. Мышью не кликаем: поверх окна загрузки бывает прозрачная
    подложка (подсказки, «Проверки»), она перехватывает клик — поэтому фокус через клавиатуру/JS
    и проверка, что текст правда встал."""
    box = page.locator(sel).first
    box.wait_for(state="visible", timeout=180000)
    for attempt in range(3):
        try:
            if attempt == 0:
                box.focus()
            else:
                box.evaluate("el => { el.scrollIntoView({block: 'center'}); el.focus(); }")
            page.keyboard.press("Control+A")
            page.keyboard.press("Delete")
            page.keyboard.insert_text(text)
            page.wait_for_timeout(400)
            got = (box.inner_text(timeout=3000) or "").strip()
            if got[:20] == text.strip()[:20]:
                return
        except Exception as e:
            log.warning("поле %s, попытка %d: %s", sel, attempt + 1, str(e)[:150])
    # последний шанс: пишем текст прямо в поле и сообщаем Studio об изменении
    box.evaluate("""(el, t) => { el.focus(); el.innerText = t;
        el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: t})); }""", text)
    page.wait_for_timeout(400)
    if (box.inner_text(timeout=3000) or "").strip()[:20] != text.strip()[:20]:
        raise RuntimeError(f"текст не вписался в {sel}")


CHECK_WAIT = 240   # столько секунд ждём ответа проверки YouTube после загрузки файла
_RIGHTS_HEAD = re.compile(r"^(авторские права|copyright)(\s|:|$)", re.I)
_ADS_HEAD = re.compile(r"^(пригодность|соответствие|реклам|монетизац|ad suitability|ads?\b|monetization)", re.I)
_MAYBE = re.compile(r"\b(если|ли|может|могут|чтобы|if|whether|may|can(?!['’]t)|will check)\b", re.I)
_BUSY = re.compile(r"\b(ид[её]т|выполняется|проверяем|осталось|checking|running|remaining|in progress)\b|\d\s?%", re.I)
_NO = re.compile(r"\b(не|нет|no|not|none)\b", re.I)
_BLOCK = re.compile(r"заблокирован|\bblocked\b", re.I)
_NO_BLOCK = re.compile(r"\b(не|not|won['’]t)\s+(\w+\s+){0,2}(заблокирован|blocked)", re.I)
_FOUND = re.compile(r"\b(обнаружен|найден|выявлен|содержит|есть|found|detected|contains)", re.I)
_WHAT = re.compile(r"контент|материал|нарушен|заявк|проблем|content|claim|issue|violation|copyright", re.I)
_ALL_CLEAN = re.compile(r"(проверка завершена|checks? completed?)\W+(нарушений|проблем|no issues)(\s+не)?\s+"
                        r"(\w+\s+)?(обнаружен|найден|выявлен|found)", re.I)


def rights_found(text: str, title: str = "") -> str:
    """Что написано на шаге «Проверка»: block — ролик закроют, claim — чужой контент, clean — чисто, "" — ещё неясно.
    Судим по разделу авторских прав: рядом стоит проверка для рекламы, её «проблем нет» о правах не говорит."""
    text = text or ""
    if title:   # название ролика стоит в том же окне: «ролик заблокирован» в нём — не ответ YouTube
        text = text.replace(title, " ")
    part, inside, seen = [], True, False
    for ln in (re.sub(r"\s+", " ", x).strip() for x in text.split("\n")):
        if _RIGHTS_HEAD.search(ln):
            if not seen:   # до раздела прав — общие слова окна
                part = []
            inside = seen = True
        elif _ADS_HEAD.search(ln):
            inside = False
        if inside and ln:
            part.append(ln)
    says = [x for x in re.split(r"[\n.!?…]+", "\n".join(part)) if x.strip() and not _MAYBE.search(x)]
    if any(_BLOCK.search(x) and not _NO_BLOCK.search(x) for x in says):
        return "block"
    if any(_FOUND.search(x) and _WHAT.search(x) and not _NO.search(x) for x in says):
        return "claim"
    if _ALL_CLEAN.search(re.sub(r"\s+", " ", text)):
        return "clean"
    if seen and not any(_BUSY.search(x) for x in part) and any(_NO.search(x) and _WHAT.search(x) for x in says):
        return "clean"
    return ""


def _wait_uploaded(page):
    """Ждём, пока файл догрузится (иначе при закрытии браузера загрузка оборвётся). Готово — когда строка хода
    загрузки есть и в ней больше нет процентов. Строки нет совсем минуту — Studio поменяла окно: не выдаём
    «выложено» вслепую, а останавливаемся с ошибкой."""
    t0, missing = time.time(), 0
    while True:
        txt = ""
        try:
            txt = page.locator("ytcp-video-upload-progress").first.inner_text(timeout=3000).strip()
        except Exception:
            pass
        if txt and not re.search(r"\d+\s?%", txt):
            return
        missing = 0 if txt else missing + 1
        if missing >= 15:
            raise RuntimeError("не видно, догрузилось ли видео (Studio не показывает ход загрузки)")
        if time.time() - t0 > 1800:
            raise RuntimeError("видео не догрузилось за 30 минут")
        page.wait_for_timeout(3000)


def _wait_checks(page, shot: Path, title: str = "") -> str:
    """Ответ YouTube на шаге «Проверка» до публикации: block / claim / clean / "" (не дождались)."""
    text = ""
    for _ in range(CHECK_WAIT // 5):
        try:
            text = page.locator("ytcp-uploads-dialog").first.inner_text(timeout=3000)
        except Exception:
            pass
        if got := rights_found(text, title):
            break
        page.wait_for_timeout(5000)
    else:
        got = ""
    log.info("youtube: проверка прав — %s", got or "ответа нет: " + re.sub(r"\s+", " ", text)[-400:])
    if got != "clean":
        try:
            page.screenshot(path=str(shot))
        except Exception:
            pass
    return got


def _refused(chan: str) -> dict:
    """Почему сейчас на канал не грузим, даже не открывая браузер; пусто — можно."""
    if needs_verify(chan):   # пока владелец не подтвердил личность
        return {"error": verify_msg(chan)}
    if paused(chan):         # страйк за авторские права — владелец разбирается, бот ничего не грузит
        return {"error": f"загрузки на «{_chan(chan)['name']}» на паузе: {paused(chan)}. Снять паузу — в 📊 Статистике."}
    if limit_until(chan):    # суточный лимит — ждём, не дёргаем YouTube
        return {"error": limit_msg(chan), "limit": limit_until(chan)}
    return {}


def _open_upload(ctx, page, chan: str):
    """Открыть окно загрузки именно нужного канала. Другой канал или нет входа — ошибка, ничего не грузим."""
    want = _chan(chan)
    # сначала прямо в Studio нужного канала (у владельца несколько каналов — Studio сама
    # переключается по ссылке); не вышло — через youtube.com/upload (канал по умолчанию)
    got = ""
    for url in (f"{STUDIO}/channel/{want['id']}/videos/upload?d=ud", UPLOAD):
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(3000)
        if not _logged_in(page) or not _has_cookies(ctx):
            raise RuntimeError(f"не выполнен вход в YouTube — нажми «Войти: {want['name']}» в меню публикации")
        try:
            page.wait_for_url(CHAN_RE, timeout=60000)
        except Exception:
            pass
        page.wait_for_timeout(2000)
        got = _page_channel(page)
        if got == want["id"]:
            return
    raise RuntimeError(f"в браузере выбран не тот канал ({got or 'не открылся'}), а нужен "
                       f"«{want['name']}» — ничего не загрузил. " + no_channel(chan))


def _send_file(page, path: Path, res: dict):
    """Отдать файл Studio. В res — file_sent и draft_id: id нового видео только из окна загрузки."""
    _rx = r"(?:shorts/|youtu\.be/|v=|/video/)([\w-]{11})"
    try:   # id, которые уже были на странице, — их удалять нельзя ни при каком сбое
        before = set(re.findall(_rx, page.content()))
    except Exception:
        before = None
    page.locator("input[type=file]").first.set_input_files(str(path))
    res["file_sent"] = True
    try:   # нужен, чтобы при сбое убрать черновик
        a = page.locator("ytcp-uploads-dialog span.video-url-fadeable a").first
        a.wait_for(timeout=30000)
        m = re.search(_rx, a.get_attribute("href") or "")
        if m and before is not None and m.group(1) not in before:
            res["draft_id"] = m.group(1)
    except Exception:
        pass


def _not_for_kids(page):
    if not _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
                               "[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']"]):
        log.warning("youtube: не отметилось «не для детей» — «Далее» может не нажаться")


def _next_step(page):
    if not _click_first(page, ["#next-button"], 15000):
        raise RuntimeError("не нажимается «Далее» в окне загрузки")
    page.wait_for_timeout(1500)


def _page_trouble(page, chan: str, res: dict):
    """После ошибки: суточный лимит или просьба подтвердить личность — запомнить и записать в res."""
    try:
        body = page.locator("body").inner_text(timeout=3000)
    except Exception:
        body = ""
    if LIMIT_RE.search(body):
        _limit_flag(chan).write_text(str(time.time() + LIMIT_HOURS * 3600 + 600))
        _note_limit(chan)
        res["error"], res["limit"] = limit_msg(chan), limit_until(chan)
        try:   # закрываем окно загрузки, чтобы в Studio не копились пустые черновики
            _click_first(page, ["#close-button", "ytcp-button#close-button"], 3000)
        except Exception:
            pass
    elif _verify_visible(page):
        _verify_flag(chan).write_text(time.strftime("%Y-%m-%d %H:%M"))
        res["verify"] = True
        res["error"] = verify_msg(chan)


def _drop_draft(page, res: dict) -> bool:
    try:
        res["draft_deleted"] = _delete_video(page, res["draft_id"])
    except Exception as e:
        log.warning("черновик %s не удалён: %s", res["draft_id"], e)
    return bool(res.get("draft_deleted"))


def probe(path: Path, chan: str = "kino", on_draft=None) -> dict:
    """Спросить YouTube о правах, ничего не публикуя: загрузка → шаг «Проверка» → удаление своего черновика.
    {'answer': block/claim/clean/"", 'error', 'draft': ссылка, если черновик остался, 'file_sent'}.
    on_draft(id) — черновик появился: оборвётся всё — о нём всё равно узнает владелец."""
    from playwright.sync_api import sync_playwright
    res = {"answer": "", "error": "", "draft": "", "file_sent": False}
    if no := _refused(chan):
        return {**res, **no}
    shot_dir = cfg.DATA_DIR / "yt-shots"
    shot_dir.mkdir(parents=True, exist_ok=True)
    title = "proba " + time.strftime("%d%m%H%M")
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            _open_upload(ctx, page, chan)
            _send_file(page, path, res)
            if on_draft and res.get("draft_id"):
                on_draft(res["draft_id"])
            _type_box(page, "#title-textarea #textbox", title)
            _not_for_kids(page)
            for _ in range(2):   # «Сведения» → «Дополнения» → «Проверка»; дальше и до «Опубликовать» не идём
                _next_step(page)
            _wait_uploaded(page)
            res["answer"] = _wait_checks(page, shot_dir / f"probe_{chan}.png", title)
        except Exception as e:
            res["error"] = str(e)[:300]
            log.warning("проба прав: %s", e)
            _page_trouble(page, chan, res)
        finally:
            try:
                if res.get("draft_id"):
                    if not _drop_draft(page, res):
                        res["draft"] = f"https://youtube.com/shorts/{res['draft_id']}"
                elif res["file_sent"] and not res.get("limit"):
                    res["draft"] = f"{STUDIO}/channel/{_chan(chan)['id']}/videos/upload"
            finally:
                ctx.close()
    if res["file_sent"] and not res.get("limit"):   # YouTube считает и такие загрузки
        try:
            _note_upload(chan)
        except Exception as e:
            log.warning("журнал загрузок: %s", e)
    return res


def upload(path: Path, title: str, desc: str, adult: bool, visibility: str = "PUBLIC",
           shot_dir: Path | None = None, chan: str = "game", thumb: Path | None = None, count: bool = True,
           on_publish=None, rights_ok: bool = False) -> dict:
    """{'ok', 'url', 'error', 'shot', 'private_fallback'}. count=False — не считать в суточный лимит (тест).
    on_publish(id видео или "") — зовём прямо перед «Опубликовать»: дальше клип мог выйти, что бы ни случилось."""
    from playwright.sync_api import sync_playwright
    shot_dir = shot_dir or (cfg.DATA_DIR / "yt-shots")
    shot_dir.mkdir(parents=True, exist_ok=True)
    res = {"ok": False, "url": "", "error": "", "shot": None, "private_fallback": False}
    if no := _refused(chan):
        return {**res, **no}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            _open_upload(ctx, page, chan)
            _send_file(page, path, res)
            _type_box(page, "#title-textarea #textbox", title[:100])
            try:
                try:
                    _type_box(page, "#description-textarea #textbox", desc[:4900])
                except Exception:   # второй заход: поле иногда не успевает появиться
                    page.wait_for_timeout(2000)
                    _type_box(page, "#description-textarea #textbox", desc[:4900])
            except Exception as e:
                log.warning("описание не заполнилось: %s", e)
                res["no_desc"] = True
                try:
                    page.screenshot(path=str(shot_dir / "desc_fail.png"))
                except Exception:
                    pass
                # без описания нет тегов кампании в нём — не публикуем; черновик удалится, клип повторится
                raise RuntimeError("описание не вставилось — без него не публикую, повтори кнопкой")
            if thumb and Path(thumb).exists() and thumb_resting(chan):
                log.info("обложка: %s сутки не пробуем — Studio отказала несколько раз подряд", chan)
            elif thumb and Path(thumb).exists():   # своя обложка (с ноября 2026 можно и для Shorts)
                for attempt in range(2):   # не приняла с первого раза — ещё одна попытка
                    try:
                        # блок «Значок»: плитки «Загрузить файл» / «Выбрать из видео»; после загрузки появляется
                        # плитка с картинкой. Считаем картинки в блоке до и после — не верим на слово.
                        area = page.locator("ytcp-uploads-dialog").first
                        prev = "img[src^='blob:'], img[src^='data:image']"   # превью своего файла, не кадры видео
                        imgs = lambda: (area if area.count() else page).locator(prev).count()
                        before = imgs()
                        up_tile = page.locator(":text-is('Загрузить файл'), :text-is('Upload file')")
                        tile_before = up_tile.count()   # плитку нашли до загрузки — только тогда её исчезновение = успех
                        upl = page.locator("ytcp-thumbnails-compact-editor-uploader, #select-button, "
                                           "button:has-text('Загрузить файл'), :text('Загрузить файл'), "
                                           ":text('Upload file')").first
                        try:   # нормальный путь — как человек: кнопка → окно выбора файла
                            with page.expect_file_chooser(timeout=10000) as fc:
                                upl.evaluate("el => el.click()")   # JS-клик: прозрачная подложка не мешает
                            fc.value.set_files(str(thumb))
                        except Exception:
                            page.locator("ytcp-thumbnails-compact-editor-uploader input[type=file], "
                                         "#file-loader, input[type=file][accept*='image']").first.set_input_files(
                                str(thumb), timeout=15000)
                        # после загрузки Studio заменяет плитки «Загрузить файл / Выбрать из видео» превью картинки
                        # (проверено вручную на канале) — успех: плитка «Загрузить файл» исчезла или появилось превью
                        ok = False
                        for _ in range(20):
                            page.wait_for_timeout(1000)
                            if imgs() > before or (tile_before and (up_tile.count() == 0 or not up_tile.first.is_visible())):
                                ok = True
                                break
                        if not ok:
                            raise RuntimeError("Studio не показала превью обложки (не приняла файл)")
                        res["thumb"] = True
                        note_thumb(chan, True)
                        break
                    except Exception as e:   # нет кнопки (аккаунт без доступа) — грузим без обложки
                        log.warning("обложка не поставилась (попытка %d): %s", attempt + 1, e)
                        if attempt == 0:
                            page.wait_for_timeout(2000)
                            continue
                        res["thumb_why"] = _thumb_hint(page)
                        try:   # плитки обложки обычно ниже края окна — на снимке их должно быть видно
                            page.locator("ytcp-thumbnails-compact-editor-uploader").first.scroll_into_view_if_needed(
                                timeout=3000)
                            page.screenshot(path=str(shot_dir / "thumb_fail.png"))
                        except Exception:
                            pass
                        log.warning("обложка (%s): подсказка Studio: %s", chan, res["thumb_why"] or "нет")
                        if note_thumb(chan, False):
                            res["thumb_off"] = str(shot_dir / "thumb_fail.png")
            else:
                log.info("обложки нет: %s", thumb)
            _not_for_kids(page)
            if adult:
                found = _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_AGE_RESTRICTION_SELF']",
                                            "[name='VIDEO_AGE_RESTRICTION_SELF']"], 2500)
                if not found:   # секция «Возрастные ограничения» свёрнута — разворачиваем
                    _click_first(page, ["text=/Возрастные ограничения/i", "text=/Age restriction/i",
                                        "#age-restriction-toggle", "ytcp-button#toggle-button"], 3000)
                    found = _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_AGE_RESTRICTION_SELF']",
                                                "[name='VIDEO_AGE_RESTRICTION_SELF']"], 4000)
                if not found:
                    visibility, res["private_fallback"] = "PRIVATE", True
            try:   # ссылка на само видео (youtube.com/shorts/… или youtu.be/…), а не на канал
                page.locator("span.video-url-fadeable a, a[href*='youtu.be/'], a[href*='/shorts/']").first.wait_for(
                    timeout=20000)
                for a in page.locator("span.video-url-fadeable a, a[href*='youtu.be/'], a[href*='/shorts/']").all():
                    h = a.get_attribute("href") or ""
                    if "youtu.be/" in h or "/shorts/" in h or "watch?v=" in h:
                        res["url"] = h
                        break
            except Exception:
                pass
            for step in range(3):
                if step == 2:   # шаг «Проверка»: YouTube ищет чужой контент ещё до публикации
                    _wait_uploaded(page)
                    found = _wait_checks(page, shot_dir / f"checks_{chan}.png", title)
                    res["rights_seen"] = found   # бот запомнит ответ для других клипов этого фильма
                    if found == "block" or found == "claim" and not rights_ok:
                        res["rights"] = found
                        raise RuntimeError("YouTube до публикации нашёл чужой контент")
                    res["rights_unknown"] = not found
                _next_step(page)
            if not _click_first(page, [f"tp-yt-paper-radio-button[name='{visibility}']", f"[name='{visibility}']"],
                                10000):
                raise RuntimeError("не нашёл выбор видимости")
            _wait_uploaded(page)
            done = page.locator("#done-button").first
            try:
                done.wait_for(state="visible", timeout=20000)
            except Exception:
                raise RuntimeError("не нашёл кнопку «Сохранить/Опубликовать»")
            if on_publish:
                on_publish(res.get("draft_id") or "")
            if not _click_first(page, ["#done-button"], 20000):
                try:   # кнопка на месте — значит, не нажалась; иначе (окно упало, закрылось) клип мог выйти
                    res["published"] = not done.is_visible()
                except Exception:
                    res["published"] = True
                raise RuntimeError("не нажимается «Сохранить/Опубликовать»")
            res["published"] = True   # дальше видео уже на канале: при любом сбое черновик НЕ удаляем
            # подтверждение от Studio: окно «Видео опубликовано/сохранено» или закрытое окно загрузки
            done_rx = re.compile(r"Видео опубликован|Видео сохранен|Video published|Video saved|"
                                 r"запланирован|scheduled|ещё обрабатывается|still processing|"
                                 # окно «Обработка видео: …оно будет опубликовано» (декабрь 2026)
                                 r"будет опубликован|will be published|will be made public", re.I)
            confirmed = False
            for _ in range(15):
                page.wait_for_timeout(2000)
                try:
                    if page.locator("ytcp-video-share-dialog, ytcp-uploads-still-processing-dialog").first.is_visible():
                        confirmed = True
                    elif done_rx.search(page.locator("body").inner_text(timeout=3000)):
                        confirmed = True
                    elif not page.locator("ytcp-uploads-dialog #done-button").first.is_visible():
                        confirmed = True   # окно загрузки закрылось само — Studio приняла
                except Exception:
                    pass
                if confirmed:
                    break
            if not confirmed:
                raise RuntimeError("Studio не подтвердила публикацию — проверь видео в Studio вручную")
            if not res["url"]:
                try:
                    h = page.locator("a[href*='youtu.be/'], a[href*='/shorts/']").first.get_attribute(
                        "href", timeout=10000) or ""
                    res["url"] = h if "/channel/" not in h else ""
                except Exception:
                    pass
            if not res["url"] and res.get("draft_id"):
                res["url"] = f"https://youtube.com/shorts/{res['draft_id']}"
            res["ok"] = True
        except Exception as e:
            res["error"] = str(e)[:300]
            _page_trouble(page, chan, res)
            if res.get("verify"):
                res["error"] += " Это видео осталось черновиком в Studio — его можно удалить или опубликовать вручную."
            shot = shot_dir / f"fail_{int(time.time())}.png"
            try:
                page.screenshot(path=str(shot), full_page=False)
                res["shot"] = shot
            except Exception:
                pass
            log.warning("youtube upload failed: %s", e)
            # загрузка оборвалась, а видео уже на канале (черновик) — удаляем, иначе повтор даст дубль.
            # Если «Опубликовать» уже нажат — это не черновик: ничего не удаляем, только сообщаем.
            if res.get("published") and res.get("draft_id"):
                res["error"] += (f" Видео могло выйти: https://youtube.com/shorts/{res['draft_id']} — "
                                 "проверь в Studio, прежде чем выкладывать снова.")
            elif res.get("draft_id") and not res.get("verify"):
                if not _drop_draft(page, res):
                    res["error"] += (f" Черновик остался в Studio (https://youtube.com/shorts/{res['draft_id']}) — "
                                     "удали его, чтобы не было дубля.")
            elif res.get("file_sent") and not res.get("published") and not res.get("limit"):
                res["error"] += " Черновик остался в Studio — удали его, если он там есть."
        finally:
            ctx.close()
    if res["ok"]:   # учёт — после загрузки и вне try: его сбой не должен превращать успех в «ошибку»
        try:
            _remember_browser = _CTX_BROWSER.pop(id(ctx), None)
            if _remember_browser:
                _browser_file(chan).write_text(_remember_browser)
            if count:
                _note_upload(chan)
        except Exception as e:
            log.warning("журнал загрузок: %s", e)
    return res


def available() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


def cleanup_old(outbox: Path, days: int = 7):
    shots = cfg.DATA_DIR / "yt-shots"   # снимки ошибок Studio/соцсетей — тоже не копим
    if shots.exists():
        for f in shots.glob("*.png"):
            try:
                if f.stat().st_mtime < time.time() - days * 86400:
                    f.unlink(missing_ok=True)
            except OSError:
                pass
    if not outbox.exists():
        return
    cutoff = time.time() - days * 86400
    keep = set()   # отложенные из-за лимита YouTube и стоящие в расписании клипы не удаляем
    for q in ("pubretry.json", "pubqueue.json"):
        try:
            keep |= {x[0] for x in json.loads((cfg.DATA_DIR / q).read_text())}
        except Exception:
            pass
    for f in outbox.iterdir():
        if f.stem in keep:
            continue
        if f.stat().st_mtime < cutoff:
            pieces.drop(f.stem)
            f.unlink(missing_ok=True) if f.is_file() else shutil.rmtree(f, ignore_errors=True)
