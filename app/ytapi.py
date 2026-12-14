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
_SVC: dict = {}


def _token(chan: str) -> Path:
    return cfg.DATA_DIR / f"yt_token_{chan}.json"


def available(chan: str) -> bool:
    """Можно ли работать через API с этим каналом (есть ключ приложения и вход)."""
    try:
        import googleapiclient  # noqa: F401
    except ImportError:
        return False
    return CLIENT.exists() and _token(chan).exists()


def _service(chan: str):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    with _LOCK:
        svc = _SVC.get(chan)
        if svc is not None:
            return svc
        creds = Credentials.from_authorized_user_file(str(_token(chan)), SCOPES)
        if not creds.valid and creds.refresh_token:
            creds.refresh(Request())
            _token(chan).write_text(creds.to_json(), encoding="utf-8")
        svc = build("youtube", "v3", credentials=creds, cache_discovery=False)
        _SVC[chan] = svc
        return svc


def login(chan: str, expect_id: str = "") -> str:
    """Вход на ПК: откроется браузер, выбрать канал. Проверяем, что вошли именно в этот канал. → название."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    if not CLIENT.exists():
        raise RuntimeError("нет data/yt_client.json — ключа приложения Google")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=600,
                                  authorization_prompt_message="", success_message=
                                  "Готово: можно закрыть вкладку и вернуться в Telegram.")
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    items = yt.channels().list(part="snippet", mine=True).execute().get("items") or []
    if not items:
        raise RuntimeError("у этого аккаунта нет канала — при входе выбери нужный канал, а не личный профиль")
    ch = items[0]
    if expect_id and ch["id"] != expect_id:
        raise RuntimeError(f"вошёл в канал «{ch['snippet']['title']}», а нужен другой — войди ещё раз и выбери нужный")
    _token(chan).write_text(creds.to_json(), encoding="utf-8")
    _SVC.pop(chan, None)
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
                             "views": int(it.get("statistics", {}).get("viewCount", 0)), "dur": float(dur),
                             "ts": ts, "privacy": it.get("status", {}).get("privacyStatus", "")}
    return out


def update_text(chan: str, vid: str, title: str | None = None, desc: str | None = None):
    """Поменять название и/или описание ролика (остальное — как было)."""
    yt = _service(chan)
    items = yt.videos().list(part="snippet", id=vid).execute().get("items") or []
    if not items:
        raise RuntimeError("видео не найдено")
    sn = items[0]["snippet"]
    body = {"id": vid, "snippet": {"title": (title if title is not None else sn["title"])[:100],
                                   "description": (desc if desc is not None else sn.get("description", ""))[:5000],
                                   "categoryId": sn.get("categoryId", "20"),
                                   **({"tags": sn["tags"]} if sn.get("tags") else {}),
                                   **({"defaultLanguage": sn["defaultLanguage"]} if sn.get("defaultLanguage") else {})}}
    yt.videos().update(part="snippet", body=body).execute()


def set_thumbnail(chan: str, vid: str, path: Path):
    from googleapiclient.http import MediaFileUpload
    _service(chan).thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(path), mimetype="image/jpeg")).execute()


def delete(chan: str, vid: str):
    _service(chan).videos().delete(id=vid).execute()
