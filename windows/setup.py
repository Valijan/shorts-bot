"""Установка Shorts Bot на домашний ПК (Windows). Запускается из install.bat.

Что делает: скачивает бота, ставит библиотеки в отдельное окружение, ffmpeg и шрифты,
спрашивает токен бота, включает автозапуск вместе с Windows и сразу запускает бота.
Повторный запуск безопасен: обновит бота и ничего не сломает.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path


def _pick_dir() -> Path:
    """Всё про бота храним на диске D (D:\\Claude\\shorts-bot); диска D нет — в папке пользователя, как раньше.
    Свою папку можно задать переменной SHORTS_BOT_DIR."""
    if os.environ.get("SHORTS_BOT_DIR"):
        return Path(os.environ["SHORTS_BOT_DIR"])
    if Path("D:/").exists():
        return Path("D:/Claude/shorts-bot")
    return Path.home() / "shorts-bot"


DIR = _pick_dir()
OLD = Path.home() / "shorts-bot"   # где бот жил раньше (диск C)
REPO_ZIP = "https://codeload.github.com/Valijan/shorts-bot/zip/{sha}"
API = "https://api.github.com/repos/Valijan/shorts-bot"
FFMPEG_ZIPS = ["https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
               "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"]
FONT = "https://github.com/JulietaUla/Montserrat/raw/master/fonts/ttf/Montserrat-{}.ttf"
KEEP = {".env", "data", "venv", "ffmpeg", "fonts", "bot.log", ".git"}


def step(t):
    print(f"\n▶ {t}", flush=True)


def get(url, timeout=600):
    return urllib.request.urlopen(url, timeout=timeout).read()


def _api(url: str):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "shorts-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def is_green(runs: list) -> bool:
    """Как в app/selfupdate.py: все проверки завершены, ни одна не упала и хотя бы одна успешна."""
    return bool(runs) and all(r.get("status") == "completed" and r.get("conclusion") in ("success", "skipped", "neutral")
                              for r in runs) and any(r.get("conclusion") == "success" for r in runs)


def green_sha() -> str:
    """Свежий коммит main, у которого прошли проверки GitHub. Ставим только его, как и автообновление."""
    try:
        for c in _api(f"{API}/commits?sha=main&per_page=10"):
            if is_green(_api(f"{API}/commits/{c['sha']}/check-runs").get("check_runs", [])):
                return c["sha"]
    except Exception as e:
        raise RuntimeError(f"не удалось проверить версию бота на GitHub ({e}). Проверь интернет и запусти "
                           "установку ещё раз чуть позже") from None
    raise RuntimeError("у свежих версий бота проверки ещё идут или не прошли — непроверенный код не ставлю. "
                       "Запусти установку ещё раз минут через 10")


def _stop_old_bot(old: Path):
    """Перед переносом останавливаем бота, запущенного из старой папки (иначе файлы заняты)."""
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like '" + str(old) + "\\*' -or "
          "$_.CommandLine -like '*" + str(old) + "\\*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=60)
    except Exception as e:
        print("не удалось остановить старого бота:", e)
    time.sleep(3)


def _migrate():
    """Бот уже стоит на диске C — переносим всю папку (настройки, данные, вход в YouTube, git) на D."""
    if DIR == OLD or not OLD.exists() or DIR.exists() and any(DIR.iterdir()):
        return
    step(f"Переношу бота с {OLD} на {DIR} (может занять несколько минут)…")
    _stop_old_bot(OLD)
    DIR.parent.mkdir(parents=True, exist_ok=True)
    if DIR.exists():
        DIR.rmdir()
    try:   # сначала копия (окружение Python не копируем — оно привязано к старому пути, соберём заново)
        shutil.copytree(OLD, DIR, ignore=lambda d, names: ["venv"] if Path(d) == OLD else [])
    except Exception as e:
        shutil.rmtree(DIR, ignore_errors=True)
        raise RuntimeError(f"перенос на диск D не удался ({e}). Старая папка {OLD} не тронута — "
                           "закрой бота и запусти установку ещё раз") from None
    env = DIR / ".env"
    if env.exists():   # пути в настройках — на новое место
        t = env.read_text(encoding="utf-8")
        for a, b in ((OLD.as_posix(), DIR.as_posix()), (str(OLD), str(DIR))):
            t = t.replace(a, b)
        env.write_text(t, encoding="utf-8")
    shutil.rmtree(OLD, ignore_errors=True)   # копия на D готова — старую папку на C убираем
    if OLD.exists():
        print(f"Перенесено в {DIR}. Часть старой папки {OLD} занята другой программой — удали её вручную, "
              "когда закроешь эту программу (например, сессию Claude Code в этой папке).")
    else:
        print(f"Перенесено. Папки {OLD} больше нет — всё в {DIR}.")


def main():
    _migrate()
    DIR.mkdir(parents=True, exist_ok=True)
    step("Скачиваю бота с GitHub…")
    sha = green_sha()
    print("версия", sha[:7], "(проверки прошли)")
    with zipfile.ZipFile(io.BytesIO(get(REPO_ZIP.format(sha=sha)))) as z:
        top = z.namelist()[0].split("/")[0]
        for name in z.namelist():
            rel = name[len(top) + 1:]
            if not rel or rel.split("/")[0] in KEEP:
                continue
            dst = (DIR / rel).resolve()
            if not dst.is_relative_to(DIR.resolve()):   # «../» в архиве не должен писать за пределы папки бота
                continue
            if name.endswith("/"):
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(z.read(name))

    py = DIR / "venv" / "Scripts" / "python.exe"
    if not py.exists():
        step("Создаю окружение Python…")
        subprocess.run([sys.executable, "-m", "venv", str(DIR / "venv")], check=True)
    step("Ставлю библиотеки (5–10 минут, нужен интернет)…")
    subprocess.run([str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"])
    subprocess.run([str(py), "-m", "pip", "install", "-q", "-r", str(DIR / "requirements.txt")], check=True)

    # браузер для публикации на YouTube: берём установленный Chrome, а если его нет — свой Chromium
    subprocess.run([str(py), "-m", "playwright", "install", "chromium"], capture_output=True)

    ff = DIR / "ffmpeg" / "bin"
    if not (ff / "ffmpeg.exe").exists():
        step("Скачиваю ffmpeg (~100 МБ)…")
        ff.mkdir(parents=True, exist_ok=True)
        for url in FFMPEG_ZIPS:
            try:
                data = get(url, 900)
            except Exception as e:
                print("не скачалось, пробую другой источник:", e)
                continue
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for name in z.namelist():
                    if "/bin/" in name and name.endswith(".exe"):
                        (ff / Path(name).name).write_bytes(z.read(name))
            break
        if not (ff / "ffmpeg.exe").exists():
            raise RuntimeError("не удалось скачать ffmpeg")

    fonts = DIR / "fonts"
    fonts.mkdir(exist_ok=True)
    for w in ("Black", "ExtraBold"):
        f = fonts / f"Montserrat-{w}.ttf"
        if not f.exists():
            try:
                f.write_bytes(get(FONT.format(w), 60))
            except Exception as e:
                print("шрифт не скачался:", e)

    env = DIR / ".env"
    pre = Path.home() / ".config" / "shorts-bot.env"   # настройки, заранее положенные Claude
    if not env.exists() and pre.exists():
        env.write_bytes(pre.read_bytes())
        pre.unlink()
    quiet = env.exists()   # настройки уже лежат (их положил Claude) — ничего не спрашиваем
    if not env.exists():
        step("Настройка бота")
        token = ""
        while not re.fullmatch(r"\d{6,}:[\w-]{30,}", token):
            token = input("Вставь токен бота от @BotFather и нажми Enter: ").strip()
        users = ""   # ID или @ник, можно несколько через запятую (как ALLOWED_USERS в .env)
        while not re.fullmatch(r"\s*(?:-?\d{5,}|@?[A-Za-z0-9_]{3,32})(?:\s*[,;]\s*(?:-?\d{5,}|@?[A-Za-z0-9_]{3,32}))*\s*",
                               users):
            users = input("Твой Telegram ID или @ник (несколько — через запятую; ID покажет @userinfobot): ").strip()
        env.write_text("\n".join([
            f"BOT_TOKEN={token}", f"ALLOWED_USERS={users}", "ANTHROPIC_API_KEY=", "GEMINI_API_KEY=",
            "WHISPER_MODEL=small", "WHISPER_DEVICE=cpu", "WHISPER_COMPUTE=int8",
            f"DATA_DIR={(DIR / 'data').as_posix()}", f"FONTS_DIR={fonts.as_posix()}",
            "LIVE_QUALITY=720p60,720p,best", "SHOW_TITLE=1", "WATERMARK=", ""]), encoding="utf-8")

    start = DIR / "start_bot.bat"
    start.write_text("\r\n".join([
        "@echo off", "chcp 65001 >nul", 'cd /d "%~dp0"',
        'set "PATH=%~dp0ffmpeg\\bin;%~dp0venv\\Scripts;%PATH%"',
        "set SB_SUPERVISED=1", 'set "SB_LOG=%~dp0bot.log"', "set PYTHONIOENCODING=utf-8", "set PYTHONUTF8=1",
        ":loop",
        '"%~dp0venv\\Scripts\\python.exe" -m app.selfupdate >> "%~dp0bot.log" 2>&1',
        '"%~dp0venv\\Scripts\\python.exe" -m app.bot >> "%~dp0bot.log" 2>&1',
        "if %errorlevel%==5 goto :eof",
        "timeout /t 10 /nobreak >nul", "goto loop", ""]), encoding="utf-8")

    startup = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    vbs = startup / "ShortsBot.vbs"
    vbs.write_text(f'CreateObject("WScript.Shell").Run """{start}""", 0, False\r\n', encoding="utf-8")
    step("Автозапуск включён: бот будет стартовать вместе с Windows (без окон).")

    ans = "" if quiet else input("\nОтключить спящий режим, пока ПК от сети? Иначе бот уснёт вместе с ПК. [Д/н]: ").strip().lower()
    if ans in ("", "д", "да", "y", "yes"):
        for k in ("standby-timeout-ac", "hibernate-timeout-ac"):
            subprocess.run(["powercfg", "/change", k, "0"])
        print("Сон при питании от сети отключён.")

    subprocess.Popen(["wscript", str(vbs)])
    print("\n✅ Готово! Бот запущен. Через минуту он напишет тебе в Telegram «Бот запущен на ПК».")
    print("Управление — только из Telegram: /live, /stop, /update, /log. Это окно можно закрыть.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("\n❌ Ошибка установки:", e)
        print("Сфотографируй это окно и пришли в чат с Claude.")
