"""Временный https-адрес для мини-приложения: быстрый туннель Cloudflare к серверу на 127.0.0.1.
Адрес новый при каждом запуске. Программа скачивается один раз и запускается, только если её контрольная
сумма совпала с закреплённой здесь."""
import asyncio
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request

import aiohttp

from . import config as cfg

log = logging.getLogger(__name__)

VER = "2026.12.2"
SRC = f"https://github.com/cloudflare/cloudflared/releases/download/{VER}/cloudflared-windows-amd64.exe"
SHA = "6957105acaf646bd45a85f651057bde93738a7124dc41d6324f8abfe530a7264"
EXE = cfg.DATA_DIR / "bin" / "cloudflared.exe"
PID = cfg.DATA_DIR / "bin" / "cloudflared.pid"
URL_RE = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com")
STATE = {"url": "", "why": ""}   # url — адрес, который уже открывается; why — почему приложения сейчас нет
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _sha(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def ensure() -> None:
    """Программа на месте и настоящая. Чужой или битый файл удаляем, не запуская."""
    if EXE.exists() and _sha(EXE) == SHA:
        return
    EXE.unlink(missing_ok=True)
    EXE.parent.mkdir(parents=True, exist_ok=True)
    tmp = EXE.with_suffix(".tmp")
    try:
        with urllib.request.urlopen(SRC, timeout=60) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        if _sha(tmp) != SHA:
            raise RuntimeError("контрольная сумма программы туннеля не совпала — не запускаю")
        os.replace(tmp, EXE)
    finally:
        tmp.unlink(missing_ok=True)


def kill_old():
    """Закрывает туннель перед выходом бота и оставшийся после аварии. Проверяем имя: чужую программу не трогаем."""
    try:
        pid = int(PID.read_text())
    except (OSError, ValueError):
        return
    PID.unlink(missing_ok=True)
    subprocess.run(["taskkill", "/F", "/FI", f"PID eq {pid}", "/FI", "IMAGENAME eq cloudflared.exe"],
                   capture_output=True, creationflags=NO_WINDOW)


class Tunnel:
    def __init__(self, port: int):
        self.found, self.ready = "", False
        self.p = subprocess.Popen([str(EXE), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        PID.write_text(str(self.p.pid))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for ln in self.p.stderr:   # читаем до конца, иначе программа встанет на полном буфере
            if not self.found and (m := URL_RE.search(ln)):
                self.found = m.group(0)
            if "Registered tunnel connection" in ln:
                self.ready = True

    def alive(self) -> bool:
        return self.p.poll() is None

    def stop(self):
        if self.alive():
            self.p.kill()
        PID.unlink(missing_ok=True)


async def _visible(s: aiohttp.ClientSession, host: str) -> bool:
    """Адрес уже есть в DNS. Спрашиваем напрямую: домашний роутер запомнил бы «не найден» на минуту."""
    async with s.get("https://1.1.1.1/dns-query", params={"name": host, "type": "A"},
                     headers={"accept": "application/dns-json"}) as r:
        return bool((await r.json(content_type=None)).get("Answer"))


async def _ping(s: aiohttp.ClientSession, url: str) -> bool:
    try:
        async with s.get(f"{url}/ping") as r:
            return r.status == 204
    except aiohttp.ClientConnectorDNSError:   # имя пропало у роутера или совсем? Спрашиваем напрямую
        try:
            return await _visible(s, url.split("//")[1])
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return True   # нет интернета на ПК — туннель сам восстановится
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


async def _session(port: int, on) -> None:
    """Один запуск туннеля: от старта до обрыва."""
    t, bad = Tunnel(port), 0
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            end = time.time() + 90
            while not (t.found and t.ready):
                if not t.alive() or time.time() > end:
                    raise RuntimeError("Cloudflare не дал адрес")
                await asyncio.sleep(1)
            while True:
                try:
                    if await _visible(s, t.found.split("//")[1]):
                        break
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    pass
                if not t.alive() or time.time() > end:
                    raise RuntimeError("адрес приложения не открылся")
                await asyncio.sleep(3)
            await asyncio.sleep(3)
            STATE.update(url=t.found, why="")
            log.info("мини-приложение: туннель открыт")   # сам адрес в журнал не пишем
            while on() and t.alive() and bad < 3:
                await asyncio.sleep(5 if bad else 30)
                bad = 0 if await _ping(s, t.found) else bad + 1
            if on():
                raise RuntimeError("туннель оборвался")
    finally:
        STATE["url"] = ""
        t.stop()


async def run(port: int, on) -> None:
    """Держит туннель, пока on() — да. Обрыв — новый запуск, с растущей паузой, если не получается."""
    wait = 30
    if os.name != "nt":
        STATE["why"] = "приложение работает только на домашнем ПК"
        return
    await asyncio.to_thread(kill_old)
    while True:
        if not on():
            STATE["why"] = ""
            await asyncio.sleep(5)
            continue
        t0 = time.time()
        try:
            await asyncio.to_thread(ensure)
            await _session(port, on)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            STATE["why"] = str(e)[:150]
            log.warning("мини-приложение: %s", e)
            wait = 30 if time.time() - t0 > 600 else min(wait * 2, 600)
            await asyncio.sleep(wait)
