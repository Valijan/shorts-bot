"""Самообновление бота с GitHub (для домашнего ПК под Windows, где нет git).

Запускается из start_bot.bat перед каждым стартом бота: скачивает свежий архив репозитория
и раскладывает файлы поверх, не трогая настройки (.env), данные, venv, ffmpeg и шрифты.
Если поменялся requirements.txt — доустанавливает библиотеки.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPO_ZIP = "https://codeload.github.com/Valijan/shorts-bot/zip/{sha}"
API = "https://api.github.com/repos/Valijan/shorts-bot"
ROOT = Path(__file__).resolve().parent.parent
KEEP = {".env", "data", "venv", "ffmpeg", "fonts", "bot.log", ".git"}


def _rotate_log():
    log = ROOT / "bot.log"
    if log.exists() and log.stat().st_size > 5_000_000:
        old = ROOT / "bot.old.log"
        try:
            old.unlink(missing_ok=True)
            log.rename(old)
        except OSError:
            # на Windows bot.log держит открытым start_bot.bat (вывод «>>» в него) — ни переименовать,
            # ни открыть на запись нельзя. Копируем и обрезаем через свой же вывод: это и есть bot.log
            try:
                shutil.copyfile(log, old)
                fd = sys.stdout.fileno()
                if not os.path.samestat(os.fstat(fd), log.stat()):
                    raise OSError("вывод идёт не в bot.log")
                sys.stdout.flush()
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)   # иначе следующая строка легла бы на старое место, после нулей
            except OSError as e:
                print("лог не обрезан (занят):", e)


HOLD = ROOT / "data" / "hold_update"   # есть файл — не обновляемся (локальные правки ещё не на GitHub)


def _get(url: str):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "shorts-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def is_green(runs: list) -> bool:
    """Проверки коммита прошли: все завершены, ни одна не упала и хотя бы одна успешна
    (коммит, где все проверки «пропущены», проверенным не считается)."""
    return bool(runs) and all(r.get("status") == "completed" and r.get("conclusion") in ("success", "skipped", "neutral")
                              for r in runs) and any(r.get("conclusion") == "success" for r in runs)


def green_sha() -> str:
    """Свежий коммит main, у которого проверки GitHub (тесты) прошли. Ставим только его:
    сломанный или непроверенный код до домашнего ПК не доезжает."""
    for c in _get(f"{API}/commits?sha=main&per_page=10"):
        if is_green(_get(f"{API}/commits/{c['sha']}/check-runs").get("check_runs", [])):
            return c["sha"]
    return ""


PRUNE_DIRS = ("app",)   # код бота: модуль, которого больше нет в репозитории, не должен остаться и загружаться


def prune_stale(root: Path, names: set) -> list:
    """Удаляет .py в папках кода, которых нет в новом архиве (обновление архивом раньше только добавляло файлы)."""
    gone = []
    if "app/bot.py" not in names:   # архив неполный или чужой — ничего не трогаем
        return gone
    for d in PRUNE_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for f in base.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            if rel not in names:
                f.unlink(missing_ok=True)
                gone.append(rel)
    if gone:
        print("убрал файлы, которых больше нет в репозитории:", ", ".join(gone))
    return gone


PIP_RETRY = ROOT / "data" / "pip_retry"   # есть файл — библиотеки не доустановились, пробуем при каждом запуске


def install_libs() -> bool:
    PIP_RETRY.parent.mkdir(parents=True, exist_ok=True)
    PIP_RETRY.touch()
    try:
        code = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")],
                              timeout=1800).returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        code = e
    if code != 0:
        print("⚠️ pip не доустановил библиотеки (", code, ") — повторю при следующем запуске, см. лог выше")
        return False
    PIP_RETRY.unlink(missing_ok=True)
    return True


def update() -> bool:
    if HOLD.exists():
        print("обновление с GitHub на паузе (data/hold_update) — работаю на локальном коде")
        return False
    try:
        sha = green_sha()
    except Exception as e:
        print("обновление пропущено (нет связи с GitHub):", e)
        return False
    if not sha:
        print("обновление пропущено: у последних коммитов проверки не прошли или ещё идут")
        return False
    if (ROOT / ".git").exists() and shutil.which("git"):
        git = ["git", "-C", str(ROOT)]
        r = subprocess.run(git + ["fetch", "-q", "origin", "main"], capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            r = subprocess.run(git + ["merge", "-q", "--ff-only", sha], capture_output=True, text=True, timeout=300)
        print("git обновление до", sha[:7], ":", r.returncode, r.stderr.strip()[:200])
        return r.returncode == 0
    try:
        data = urllib.request.urlopen(REPO_ZIP.format(sha=sha), timeout=60).read()
    except Exception as e:
        print("обновление пропущено (нет связи с GitHub):", e)
        return False
    old_req = (ROOT / "requirements.txt").read_bytes() if (ROOT / "requirements.txt").exists() else b""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        top = z.namelist()[0].split("/")[0]
        for name in z.namelist():
            rel = name[len(top) + 1:]
            if not rel or rel.split("/")[0] in KEEP:
                continue
            dst = (ROOT / rel).resolve()
            if not dst.is_relative_to(ROOT):   # «../» в архиве не должен писать за пределы папки бота
                continue
            if name.endswith("/"):
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(z.read(name))
        # новые файлы уже на месте — теперь убираем модули, которых в этой версии нет
        prune_stale(ROOT, {n[len(top) + 1:] for n in z.namelist()})
    if (ROOT / "requirements.txt").read_bytes() != old_req:
        print("requirements.txt изменился — доустанавливаю библиотеки")
        install_libs()
    print("обновлено с GitHub до", sha[:7])
    return True


def repair_cv2():
    """opencv-python и opencv-python-headless пишут в одну папку cv2; если версии разные
    (5.x от scenedetect), cv2 оказывается сломан — поиск лица и раскладка стрима не работают."""
    ok = subprocess.run([sys.executable, "-c", "import cv2; cv2.CascadeClassifier; cv2.FaceDetectorYN"],
                        capture_output=True, timeout=120).returncode == 0
    if ok:
        return
    print("cv2 сломан — переустанавливаю OpenCV 4.x")
    pip = [sys.executable, "-m", "pip"]
    subprocess.run(pip + ["uninstall", "-y", "-q", "opencv-python", "opencv-python-headless"], timeout=600)
    subprocess.run(pip + ["install", "-q", "--no-cache-dir", "opencv-python-headless>=4.9,<5", "opencv-python>=4.9,<5"],
                   timeout=1800)


if __name__ == "__main__":
    _rotate_log()
    before = PIP_RETRY.stat().st_mtime_ns if PIP_RETRY.exists() else 0
    update()
    if before and PIP_RETRY.exists() and PIP_RETRY.stat().st_mtime_ns == before:   # update() сам не пробовал
        print("библиотеки в прошлый раз не доустановились — пробую снова")
        install_libs()
    try:
        repair_cv2()
    except Exception as e:
        print("проверка cv2 не удалась:", e)
