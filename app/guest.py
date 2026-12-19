"""Гости: люди, которым можно только нарезать свои видео (CUT_ONLY_USERS в .env).

Гость присылает файл или ссылку и получает клипы обратно в Telegram. У него свои настройки нарезки
(хранятся отдельно и на владельца не влияют). Выкладка на каналы владельца, кампании, ключ ИИ,
/update, эфиры, очередь и клипы владельца ему закрыты.
Здесь — только правила, без Telegram: их легко проверить отдельно (python -m app.guest)."""
import re


def parse_people(raw: str) -> tuple[set[int], set[str]]:
    """«123, @nick, nick2» → ({123}, {"nick", "nick2"}). Ники — без @ и в нижнем регистре."""
    ids, names = set(), set()
    for x in re.split(r"[,;\s]+", raw or ""):
        x = x.strip()
        if not x:
            continue
        if re.fullmatch(r"-?\d+", x):
            ids.add(int(x))
        elif re.fullmatch(r"@?[A-Za-z0-9_]{3,32}", x):
            names.add(x.lstrip("@").lower())
    return ids, names


# команды, которые гостю отвечают (остальные — «недоступно»)
HELP_CMDS = {"start", "help", "menu"}
PASS_CMDS = {"id", "cancel", "watermark", "test"}
SETTINGS_CMDS = {"settings"}
SECTIONS = ("cut", "look", "fx")   # разделы настроек гостя: нарезка, оформление, эффекты (без «Сервера»)
# кнопки под его же видео: выбор моментов, «монтировать», «ещё 3», «топ-5», «закончить», «качать мыльное»
CALLBACKS = ("sel:", "go:", "more:", "top:", "end:", "lowq:", "menu:", "set:", "preset:", "noop", "test:")
SESSION_CALLBACKS = ("sel:", "go:", "more:", "top:", "end:")
MAX_JOBS = 3   # сколько его видео может ждать в очереди одновременно

# сайты, ссылки на которые гостю можно присылать (и их поддомены: m.youtube.com, vt.tiktok.com…).
# Другие адреса — в том числе адреса домашней сети (192.168.…, router.local) — бот гостю не открывает.
GUEST_SITES = ("youtube.com", "youtu.be", "tiktok.com", "instagram.com", "vk.com", "vk.ru", "vkvideo.ru",
               "rutube.ru", "twitch.tv", "ok.ru", "dailymotion.com", "vimeo.com", "x.com", "twitter.com",
               "facebook.com", "fb.watch", "kick.com")
SITES_TEXT = ("🔒 Гостю можно присылать ссылки только с видеосайтов: YouTube, TikTok, Instagram, VK, Rutube, "
              "Twitch, OK, Dailymotion, Vimeo, X, Facebook, Kick. Или пришли видео файлом.")


def url_allowed(url: str) -> bool:
    """Ссылка гостя ведёт на разрешённый видеосайт: http/https, без порта и логина в адресе."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit((url or "").strip())
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower().rstrip(".")
    if u.scheme not in ("http", "https") or port is not None or not host:
        return False
    if not re.fullmatch(r"[A-Za-z0-9.-]+", u.netloc):   # логин, «\\», %, пробелы, не-ASCII в адресе сайта
        return False
    return any(host == s or host.endswith("." + s) for s in GUEST_SITES)


def bad_urls(urls) -> list[str]:
    """Ссылки гостя, которые бот не откроет."""
    return [u for u in urls if not url_allowed(u)]


# гостю yt-dlp работает только экстракторами сайтов, без «общего» загрузчика: иначе переадресация
# с разрешённого сайта (vk.com/away.php?to=…) увела бы бота на любой адрес, в том числе домашней сети
YTDL_GUEST_OPTS = {"allowed_extractors": ["default", "-generic"]}


def take_for_guest(urls: list, busy: int) -> tuple[list, list]:
    """Пачка ссылок гостя: сколько поставить в очередь при уже занятых busy местах из MAX_JOBS."""
    room = max(0, MAX_JOBS - busy)
    return list(urls[:room]), list(urls[room:])

HELP = ("✂️ <b>Нарезка видео в Shorts</b>\n\n"
        "Пришли видеофайл или ссылку на видео (YouTube и др.) — я найду яркие моменты и пришлю готовые "
        "клипы сюда. Выкладывать никуда не буду.\n\n"
        "В подписи можно указать:\n"
        "• <code>mlbb 3</code>, <code>pubg</code>, <code>фильм 5</code> — тип видео и число клипов\n"
        "• <code>1:20-2:05</code> — вырезать именно этот кусок\n"
        "• <code>топ</code> — один ролик «Топ-5 моментов»\n"
        "• <code>тест</code> — 🧪 проба: один клип с замерами громкости и длины (или /test)\n\n"
        "/settings — твои настройки нарезки (только твои, у владельца свои)\n"
        "/watermark @ник — твой ник на клипах\n"
        "/cancel — отменить свои видео · /id — твой ID\n"
        "Если бот занят видео владельца, твоё подождёт в очереди.")
DENIED = "🔒 Тебе доступны нарезка своих видео и свои настройки (/settings). Пришли файл или ссылку. /help — подсказка."

COMMANDS = [("help", "✂️ Как нарезать видео"), ("settings", "⚙️ Мои настройки нарезки"),
            ("watermark", "🏷 Мой ник на клипах"), ("test", "🧪 Тест-нарезка"), ("cancel", "🛑 Отменить мои видео"), ("id", "🆔 Мой ID")]


def command_of(text: str) -> str:
    """«/cancel@bot arg» → «cancel»; не команда → «»."""
    t = (text or "").strip()
    if not t.startswith("/"):
        return ""
    return t.split()[0][1:].split("@")[0].lower()


def message_verdict(text: str, has_video: bool, has_url: bool, looks_like_key: bool) -> str:
    """Что делать с сообщением гостя: "pass" — пустить к обработчику, "help" — показать подсказку,
    "settings" — показать его настройки, "deny" — сказать, что недоступно,
    "video" — пустить как новое видео (проверив лимит очереди)."""
    cmd = command_of(text)
    if cmd:
        if cmd in HELP_CMDS:
            return "help"
        if cmd in SETTINGS_CMDS:
            return "settings"
        return "pass" if cmd in PASS_CMDS else "deny"
    if has_video:
        return "video"
    if has_url and not looks_like_key:
        return "video"
    return "help"


def callback_allowed(data: str, menus: dict | None = None, global_keys=(), presets: dict | None = None) -> bool:
    """Кнопка гостю разрешена? Настройки — только разделы SECTIONS и только личные (не общие) ключи."""
    d = data or ""
    if not any(d.startswith(p) for p in CALLBACKS):
        return False
    menus = menus or {}
    if d.startswith("menu:"):
        return d[5:] == "root" or d[5:] in SECTIONS
    if d.startswith("set:"):
        parts = d.split(":", 3)
        if len(parts) < 4:
            return False
        sec, key = parts[1], parts[2]
        return sec in SECTIONS and key in (menus.get(sec, ("", []))[1]) and key not in global_keys
    if d.startswith("preset:"):
        p = (presets or {}).get(d[7:])
        return bool(p) and not (set(p[1]) & set(global_keys))
    return True


def session_id(data: str) -> str:
    """sid из кнопки под видео («go:ab12cd34», «sel:ab12cd34:3»), иначе «»."""
    if any((data or "").startswith(p) for p in SESSION_CALLBACKS):
        parts = data.split(":")
        return parts[1] if len(parts) > 1 else ""
    return ""


def bind_name(bound: dict, name: str, uid: int) -> bool:
    """Ник из .env закрепляется за первым Telegram ID, который с ним пришёл. Если ник потом займёт
    кто-то другой, доступа он не получит. bound меняется на месте; True — этот uid тот самый."""
    if not name:
        return False
    cur = bound.get(name)
    if cur is None:
        bound[name] = uid
        return True
    return int(cur) == uid


def _selfcheck():
    assert parse_people("123, @UAE_Km ;qwerty_zxc  -100") == ({123, -100}, {"uae_km", "qwerty_zxc"})
    assert parse_people("") == (set(), set())
    assert parse_people("@a") == (set(), set())   # слишком короткий ник — не ник
    assert command_of("/Cancel@shorts_bot x") == "cancel"
    assert command_of("hi") == ""
    v = message_verdict
    assert v("/start", False, False, False) == "help"
    assert v("/menu", False, False, False) == "help"
    assert v("/id", False, False, False) == "pass"
    assert v("/settings", False, False, False) == "settings"
    assert v("/watermark @me", False, False, False) == "pass"
    assert v("/cancel", False, False, False) == "pass"
    for cmd in ("/update", "/aikey sk-1", "/campfix", "/youtube", "/queue", "/live x",
                "/stop", "/log", "/digest", "/night a", "/addcampaign", "/music", "/banfilm x"):
        assert v(cmd, False, False, False) == "deny", cmd
    assert v("", True, False, False) == "video"
    assert v("фильм 3 https://youtu.be/x", False, True, False) == "video"
    assert v("https://x.y sk-ant-api03-zzz", False, True, True) == "help"
    assert v("⚙️ Настройки", False, False, False) == "help"
    assert callback_allowed("go:ab12") and callback_allowed("lowq:go:k")
    menus = {"cut": ("", ["clips", "length"]), "look": ("", ["mode"]), "fx": ("", ["music"]),
             "srv": ("", ["autostop"])}
    gk = {"autostop", "yt_mode"}
    presets = {"mlbb": ("MLBB", {"clips": 3}), "bad": ("x", {"yt_mode": "auto"})}
    ok = lambda d: callback_allowed(d, menus, gk, presets)
    assert ok("set:cut:clips:5") and ok("menu:root") and ok("menu:look") and ok("preset:mlbb") and ok("noop")
    for d in ("set:srv:autostop:0", "menu:srv", "set:cut:yt_mode:auto", "set:cut:mode:x", "set:fx",
              "preset:bad", "preset:nope", "camp:on:x", "ytup:1", "ui:home", "campfix:x", "dash:x",
              "recut:x", "ytset:x", "dg:7", "livestop:x", "ui:preset:mlbb"):
        assert not ok(d), d
    assert session_id("sel:ab12cd34:3") == "ab12cd34" and session_id("lowq:go:k") == ""
    b = {}
    assert bind_name(b, "uae_km", 5) and bind_name(b, "uae_km", 5) and not bind_name(b, "uae_km", 6)
    print("guest: ok")


if __name__ == "__main__":
    _selfcheck()
