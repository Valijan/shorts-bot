"""Гости: люди, которым можно только нарезать свои видео (CUT_ONLY_USERS в .env).

Гость присылает файл или ссылку и получает клипы обратно в Telegram. Выкладка на каналы владельца,
кампании, настройки, ключ ИИ, /update, эфиры, очередь и клипы владельца ему закрыты.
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
PASS_CMDS = {"id", "cancel"}
# кнопки под его же видео: выбор моментов, «монтировать», «ещё 3», «топ-5», «закончить», «качать мыльное»
CALLBACKS = ("sel:", "go:", "more:", "top:", "end:", "lowq:")
SESSION_CALLBACKS = ("sel:", "go:", "more:", "top:", "end:")
MAX_JOBS = 3   # сколько его видео может ждать в очереди одновременно

HELP = ("✂️ <b>Нарезка видео в Shorts</b>\n\n"
        "Пришли видеофайл или ссылку на видео (YouTube и др.) — я найду яркие моменты и пришлю готовые "
        "клипы сюда. Выкладывать никуда не буду.\n\n"
        "В подписи можно указать:\n"
        "• <code>mlbb 3</code>, <code>pubg</code>, <code>фильм 5</code> — тип видео и число клипов\n"
        "• <code>1:20-2:05</code> — вырезать именно этот кусок\n"
        "• <code>топ</code> — один ролик «Топ-5 моментов»\n\n"
        "/cancel — отменить свои видео · /id — твой ID\n"
        "Если бот занят видео владельца, твоё подождёт в очереди.")
DENIED = "🔒 Тебе доступна только нарезка своих видео. Пришли файл или ссылку. /help — подсказка."

COMMANDS = [("help", "✂️ Как нарезать видео"), ("cancel", "🛑 Отменить мои видео"), ("id", "🆔 Мой ID")]


def command_of(text: str) -> str:
    """«/cancel@bot arg» → «cancel»; не команда → «»."""
    t = (text or "").strip()
    if not t.startswith("/"):
        return ""
    return t.split()[0][1:].split("@")[0].lower()


def message_verdict(text: str, has_video: bool, has_url: bool, looks_like_key: bool) -> str:
    """Что делать с сообщением гостя: "pass" — пустить к обработчику, "help" — показать подсказку,
    "deny" — сказать, что недоступно, "video" — пустить как новое видео (проверив лимит очереди)."""
    cmd = command_of(text)
    if cmd:
        if cmd in HELP_CMDS:
            return "help"
        return "pass" if cmd in PASS_CMDS else "deny"
    if has_video:
        return "video"
    if has_url and not looks_like_key:
        return "video"
    return "help"


def callback_allowed(data: str) -> bool:
    return any((data or "").startswith(p) for p in CALLBACKS)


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
    assert v("/cancel", False, False, False) == "pass"
    for cmd in ("/settings", "/update", "/aikey sk-1", "/campfix", "/youtube", "/queue", "/live x",
                "/stop", "/log", "/digest", "/night a", "/watermark @x", "/addcampaign", "/banfilm x"):
        assert v(cmd, False, False, False) == "deny", cmd
    assert v("", True, False, False) == "video"
    assert v("фильм 3 https://youtu.be/x", False, True, False) == "video"
    assert v("https://x.y sk-ant-api03-zzz", False, True, True) == "help"
    assert v("⚙️ Настройки", False, False, False) == "help"
    assert callback_allowed("go:ab12") and callback_allowed("lowq:go:k")
    for d in ("set:cut:clips:5", "camp:on:x", "ytup:1", "ui:home", "campfix:x", "dash:x", "preset:mlbb",
              "recut:x", "ytset:x", "dg:7", "livestop:x", "menu:root"):
        assert not callback_allowed(d), d
    assert session_id("sel:ab12cd34:3") == "ab12cd34" and session_id("lowq:go:k") == ""
    b = {}
    assert bind_name(b, "uae_km", 5) and bind_name(b, "uae_km", 5) and not bind_name(b, "uae_km", 6)
    print("guest: ok")


if __name__ == "__main__":
    _selfcheck()
