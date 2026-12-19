"""Официальный YouTube Data API — для всего, кроме самой загрузки видео: теги и описание на уже выложенных
роликах, обложка, удаление, данные роликов. Надёжнее браузера (не зависит от вида Studio). Загрузку пока
делает браузер: без проверки Google ролики, загруженные через API, остаются приватными.

Ключ приложения — data/yt_client.json (Google Cloud, проект Shortsbot). Вход — один раз на канал
(/ytapi или ⚙️ Ещё → 📤 Куда выкладывать → 🔑 Аккаунты): откроется браузер, выбрать нужный канал."""
from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

from . import config as cfg

log = logging.getLogger("ytapi")
CLIENT = cfg.DATA_DIR / "yt_client.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]   # читать, менять, удалять свои ролики
_LOCK = threading.Lock()
_TLS = threading.local()   # свой клиент на каждый поток: httplib2 внутри него не потокобезопасен


def _token(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt_token_{chan}.json"


def available(chan: str) -> bool:
    """Можно ли работать через API с этим каналом (есть ключ приложения и вход)."""
    import importlib.util
    if importlib.util.find_spec("googleapiclient") is None:   # библиотека ещё не доустановилась
        return False
    return CLIENT.exists() and _token(chan).exists()


def _dead(chan: str, why: str):
    """Вход в API больше не работает (отозван, истёк) — убираем токен: кнопка снова «🔌», работа идёт через браузер."""
    t = _token(chan)
    try:
        t.replace(t.with_suffix(".dead"))
    except OSError:
        pass
    getattr(_TLS, "svc", {}).pop(chan, None)
    raise RuntimeError(f"вход в YouTube API для «{chan}» больше не действует ({why}) — войди заново в 🔑 Аккаунтах")


def _service(chan: str):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    cache = getattr(_TLS, "svc", None)
    if cache is None:
        cache = _TLS.svc = {}
    svc = cache.get(chan)
    if svc is not None and svc._creds.valid:
        return svc
    with _LOCK:   # обновление токена и запись файла — по одному
        creds = Credentials.from_authorized_user_file(str(_token(chan)), SCOPES)
        if not creds.valid:
            if not creds.refresh_token:
                _dead(chan, "нет ключа обновления")
            try:
                creds.refresh(Request())
            except RefreshError as e:
                _dead(chan, str(e)[:80])
            _token(chan).write_text(creds.to_json(), encoding="utf-8")
    svc = build("youtube", "v3", credentials=creds, cache_discovery=False)
    svc._creds = creds
    cache[chan] = svc
    return svc


def login(chan: str, expect_id: str = "") -> str:
    """Вход на ПК: откроется браузер, выбрать канал. Проверяем, что вошли именно в этот канал. → название."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    if not CLIENT.exists():
        raise RuntimeError("нет data/yt_client.json — ключа приложения Google")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=600,
                                  access_type="offline", prompt="consent",   # нужен ключ обновления
                                  authorization_prompt_message="", success_message=
                                  "Готово: можно закрыть вкладку и вернуться в Telegram.")
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    items = yt.channels().list(part="snippet", mine=True).execute().get("items") or []
    if not items:
        raise RuntimeError("у этого аккаунта нет канала — при входе выбери нужный канал, а не личный профиль")
    ch = items[0]
    if expect_id and ch["id"] != expect_id:
        raise RuntimeError(f"вошёл в канал «{ch['snippet']['title']}», а нужен другой — войди ещё раз и выбери нужный")
    if not creds.refresh_token:
        raise RuntimeError("Google не выдал ключ обновления — войди ещё раз")
    _token(chan).write_text(creds.to_json(), encoding="utf-8")
    getattr(_TLS, "svc", {}).pop(chan, None)
    return ch["snippet"]["title"]


def info(chan: str, vids: list[str]) -> dict:
    """id → {title, desc, views, dur, ts, privacy}; видео, которого нет (удалено), в ответ не попадает."""
    from datetime import datetime
    out = {}
    yt = _service(chan)
    for i in range(0, len(vids), 50):
        r = yt.videos().list(part="snippet,statistics,contentDetails,status", id=",".join(vids[i:i + 50])).execute()
        for it in r.get("items", []):
            sn, d = it["snippet"], it["contentDetails"].get("duration", "")
            m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
            dur = sum(int(x or 0) * k for x, k in zip(m.groups(), (3600, 60, 1))) if m else 0
            ts = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00")).timestamp()
            out[it["id"]] = {"title": sn.get("title", ""), "desc": sn.get("description", ""),
                             "views": int(it.get("statistics", {}).get("viewCount", 0)),
                             "views_raw": (int(v) if (v := it.get("statistics", {}).get("viewCount")) is not None
                                           else None), "dur": float(dur),
                             "ts": ts, "privacy": it.get("status", {}).get("privacyStatus", ""),
                             # где видео нельзя смотреть (блокировка по заявке Content ID): {"blocked": […]} / {"allowed": […]}
                             "region": it["contentDetails"].get("regionRestriction") or {}}
    return out


def update_text(chan: str, vid: str, title: str | None = None, desc: str | None = None):
    """Поменять название и/или описание ролика (остальное — как было)."""
    yt = _service(chan)
    items = yt.videos().list(part="snippet", id=vid).execute().get("items") or []
    if not items:
        raise RuntimeError("видео не найдено")
    sn = items[0]["snippet"]
    d = desc if desc is not None else sn.get("description", "")
    d = d.replace("<", "‹").replace(">", "›")   # YouTube не принимает < > в описании
    while len(d.encode("utf-8")) > 5000:   # лимит — 5000 байт, кириллица по 2 байта
        d = d[:-50]
    keep = {k: sn[k] for k in ("tags", "defaultLanguage", "defaultAudioLanguage") if sn.get(k)}
    body = {"id": vid, "snippet": {"title": (title if title is not None else sn["title"])[:100], "description": d,
                                   "categoryId": sn.get("categoryId", "20"), **keep}}
    yt.videos().update(part="snippet", body=body).execute()


def set_thumbnail(chan: str, vid: str, path: Path):
    from googleapiclient.http import MediaFileUpload
    _service(chan).thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(path), mimetype="image/jpeg")).execute()


def delete(chan: str, vid: str):
    _service(chan).videos().delete(id=vid).execute()
