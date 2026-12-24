"""Прошедшие эфиры YouTube: последняя запись канала, её чат (повтор чата) и докачка кусков.

Работает как ночной разбор Twitch: чат записи → всплески тем же детектором → докачиваем только моменты.
Источник — «yt:@ник» или «yt:UC…» (вкладка «Трансляции» канала).
"""
import json
import logging
import subprocess
import tempfile
import time
from pathlib import Path

from . import config as cfg
from .media import MUTE_MAX, silence_in

log = logging.getLogger(__name__)


_CK = {"v": "", "t": 0.0}


def _cookies() -> str:
    """Куки для yt-dlp (иначе YouTube просит «подтвердите, что вы не робот»): файл из настроек или
    выгрузка из профиля браузера игрового канала."""
    if cfg.YTDLP_COOKIES and Path(cfg.YTDLP_COOKIES).exists():
        return str(cfg.YTDLP_COOKIES)
    if time.time() - _CK["t"] < 1800:   # браузер профиля не дёргаем на каждый запрос (он может быть занят выкладкой)
        return _CK["v"]
    try:
        from . import ytupload
        v = str(ytupload.cookies_file("game") or "")
    except Exception:
        v = ""
    _CK.update(v=v, t=time.time())
    return v


def _opts(**kw) -> dict:
    o = {"quiet": True, "no_warnings": True, "skip_download": True}
    if c := _cookies():
        o["cookiefile"] = c
    return {**o, **kw}


def channel_url(key: str) -> str:
    ch = key.split(":", 1)[-1]
    path = ch if ch.startswith("@") or "/" in ch else (f"channel/{ch}" if ch.startswith("UC") else f"@{ch}")
    return f"https://www.youtube.com/{path}/streams"


def latest_vod(key: str) -> dict | None:
    """Последняя запись эфира канала: {id, dur, live, ago, title, yt}. live=True — эфир ещё идёт."""
    from yt_dlp import YoutubeDL
    with YoutubeDL(_opts(extract_flat=True, playlistend=5)) as y:
        lst = y.extract_info(channel_url(key), download=False) or {}
    for e in lst.get("entries") or []:
        st = e.get("live_status")
        if st in ("is_upcoming",):
            continue
        if st == "is_live":
            return {"id": e["id"], "dur": 0.0, "live": True, "ago": 0.0, "title": e.get("title") or "", "yt": True}
        with YoutubeDL(_opts()) as y:
            info = y.extract_info(f"https://www.youtube.com/watch?v={e['id']}", download=False) or {}
        if info.get("live_status") in ("is_live", "post_live", "is_upcoming"):
            # эфир идёт или запись ещё обрабатывается (длительность неполная) — разберём позже
            return {"id": e["id"], "dur": 0.0, "live": True, "ago": 0.0, "title": info.get("title") or "", "yt": True}
        dur = float(info.get("duration") or 0)
        end = float(info.get("release_timestamp") or info.get("timestamp") or 0) + dur
        return {"id": e["id"], "dur": dur, "live": False, "title": info.get("title") or "", "yt": True,
                "ago": max(0.0, time.time() - end) if end > dur else 0.0}
    return None


def parse_chat(lines) -> list[tuple]:
    """Строки live_chat.json от yt-dlp → [(секунда записи, автор, текст)]."""
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        rep = d.get("replayChatItemAction") or {}
        try:
            t = int(rep.get("videoOffsetTimeMsec")) / 1000
        except (TypeError, ValueError):
            continue
        for a in rep.get("actions") or []:
            r = ((a.get("addChatItemAction") or {}).get("item") or {})
            r = r.get("liveChatTextMessageRenderer") or r.get("liveChatPaidMessageRenderer")
            if not r:
                continue
            who = (r.get("authorName") or {}).get("simpleText") or r.get("authorExternalChannelId") or "?"
            text = "".join(x.get("text") or ((x.get("emoji") or {}).get("shortcuts") or [""])[0]
                           for x in (r.get("message") or {}).get("runs") or [])
            out.append((t, who, text))
    return sorted(out)


def vod_chat(vid: str) -> list[tuple]:
    """Весь повтор чата записи (yt-dlp скачивает его как «субтитры» live_chat)."""
    from yt_dlp import YoutubeDL
    with tempfile.TemporaryDirectory() as d:
        o = _opts(writesubtitles=True, subtitleslangs=["live_chat"], outtmpl=str(Path(d) / "c.%(ext)s"),
                  ignore_no_formats_error=True)
        with YoutubeDL(o) as y:
            y.download([f"https://www.youtube.com/watch?v={vid}"])
        f = next(Path(d).glob("*.live_chat.json"), None)
        if not f:
            return []
        with open(f, encoding="utf-8", errors="ignore") as fh:
            return parse_chat(fh)


def grab(vid: str, a: float, b: float, out: Path, span=None) -> bool:
    """Докачивает кусок [a, b] записи (до 1080p). span — где в нём сам момент (см. backfill.grab)."""
    cmd = ["yt-dlp", "-q", "--no-warnings", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
           "--download-sections", f"*{a:.2f}-{b:.2f}", "--merge-output-format", "mp4",
           "-o", str(out), f"https://www.youtube.com/watch?v={vid}"]
    if c := _cookies():
        cmd[1:1] = ["--cookies", c]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return False
    if r.returncode != 0:   # файл мог остаться недокачанным — не отдаём его
        log.warning("yt grab %s %.0f: %s", vid, a, (r.stderr or r.stdout)[-300:])
        out.unlink(missing_ok=True)
        return False
    if out.exists() and (quiet := silence_in(out, span)) > MUTE_MAX:
        log.warning("yt grab %s %.0f: %.0f с без звука — момент пропускаю", vid, a, quiet)
        out.unlink(missing_ok=True)
        return False
    return out.exists() and out.stat().st_size > 0
