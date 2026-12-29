"""Запуск AnyDesk и Claude на домашнем ПК командой /anydesk: после перезагрузки Windows бот поднимается сам,
а они нет — и к ПК не подключиться. Запускаются только программы из списка APPS, ничего из сообщения не берётся."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

APPS = ("AnyDesk", "Claude")   # имя в меню «Пуск»; процесс называется так же + .exe
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def parse_start_apps(raw: str) -> dict[str, str]:
    """Ответ Get-StartApps → {имя: AppID}. Один ярлык PowerShell отдаёт объектом, а не списком."""
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        return {}
    rows = [rows] if isinstance(rows, dict) else rows
    return {r["Name"].strip().lower(): r["AppID"] for r in rows or []
            if isinstance(r, dict) and r.get("Name") and r.get("AppID")}


def _start_apps() -> dict[str, str]:
    cmd = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | Select-Object Name,AppID | ConvertTo-Json"
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, timeout=40,
                           creationflags=NO_WINDOW)
        return parse_start_apps(r.stdout.decode("utf-8", "replace").lstrip("\ufeff"))
    except (OSError, subprocess.TimeoutExpired):
        return {}


def _known_exe(name: str) -> Path | None:
    """Обычные места установки — если в меню «Пуск» программы нет."""
    for var, rel in (("ProgramFiles(x86)", "{0}/{0}.exe"), ("ProgramFiles", "{0}/{0}.exe"),
                     ("LOCALAPPDATA", "Anthropic{0}/{0}.exe")):
        base = os.getenv(var)
        if base and (p := Path(base) / rel.format(name)).exists():
            return p
    return None


def running(name: str) -> bool:
    try:
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}.exe", "/NH"], capture_output=True, timeout=20,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return f"{name}.exe".lower().encode() in r.stdout.lower()


def launch(wait: float = 8) -> dict[str, str]:
    """Запускает программы из APPS. {имя: "started" | "already" | "missing" | "failed"}"""
    if sys.platform != "win32":
        return {}
    menu, out = _start_apps(), {}
    for name in APPS:
        was = running(name)
        app_id, exe = menu.get(name.lower()), _known_exe(name)
        if not app_id and not exe:
            out[name] = "already" if was else "missing"
            continue
        cmd = ["explorer.exe", f"shell:AppsFolder\\{app_id}"] if app_id else [str(exe)]
        try:
            subprocess.Popen(cmd)   # уже запущенной программе это просто откроет окно
            out[name] = "already" if was else "started"
        except OSError:
            out[name] = "failed"
    if "started" in out.values():
        time.sleep(wait)
        for name, st in out.items():
            if st == "started" and not running(name):
                out[name] = "failed"
    return out


TEXT = {"started": "✅ {0} запущен", "already": "✅ {0} уже был запущен, открыл его окно",
        "missing": "❌ {0} не нашёл на этом ПК", "failed": "❌ {0} не запустился"}


def report(res: dict[str, str]) -> str:
    if not res:
        return "Команда работает только на домашнем ПК с Windows."
    text = "\n".join(TEXT[st].format(name) for name, st in res.items())
    if res.get("AnyDesk") in ("started", "already"):
        text += "\n\nПодожди минуту и подключайся с телефона."
    return text
