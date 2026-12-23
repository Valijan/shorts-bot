"""Проверка ролика по требованиям: перед выкладкой (готовый файл) и по уже выложенным на канале.
Техника — без ИИ (длина, звук, чёрный экран), надписи на видео — ИИ читает три кадра."""
from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

from . import ai, earn, media

log = logging.getLogger("qa")
GAME_MIN = 15.0


def _norm(x: str) -> str:
    x = (x or "").lower().replace("twitch", "").replace("youtube", "")
    return re.sub(r"[\W_]+", "", x)


def has_label(expect: str, labels: list[str]) -> bool:
    """Ожидаемая надпись есть среди прочитанных: «TWITCH: Oneshotmlbb» ↔ «▶ ONESHOTMLBB», «@FragmentClips»."""
    e = _norm(expect)
    if not e:
        return True
    return any(e in _norm(l) or (len(_norm(l)) >= 5 and _norm(l) in e) for l in labels)


def frames(path: Path, dur: float) -> list[bytes]:
    out = []
    for f in (0.3, 0.6, 0.9):   # после крючка в начале: надпись стримера/канала уже на экране
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, dur * f):.2f}", "-i", str(path),
                            "-frames:v", "1", "-vf", "scale=540:-2", "-f", "image2", "-c:v", "mjpeg", "-q:v", "4", "-"],
                           capture_output=True, timeout=60)
        if r.stdout:
            out.append(r.stdout)
    return out


def _dark(imgs: list[bytes]) -> bool:
    import cv2
    import numpy as np
    vals = []
    for b in imgs:
        im = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_GRAYSCALE)
        if im is not None:
            vals.append(float(im.mean()))
    return bool(vals) and max(vals) < 14


def check(path: Path, expect: dict) -> dict:
    """expect: content (mlbb/pubg/movie…), label (что должно быть написано), forbid (чего быть не должно),
    tags (теги стримера), title, desc. → {"ok", "problems": [...], "labels": [...], "shot": bytes|None}."""
    probs: list[str] = []
    codes: list[str] = []   # что за замечание — рядом с текстом, для оценки клипа

    def add(code: str, text: str):
        codes.append(code)
        probs.append(text)
    try:
        info = media.probe(path)
    except Exception as e:
        return {"ok": False, "problems": [f"файл не читается: {e}"], "labels": [], "shot": None, "codes": ["file"]}
    dur = float(info.get("duration") or 0)
    game = expect.get("content") in ("mlbb", "pubg")
    if game and dur < GAME_MIN - 0.3:
        add("short", f"короче 15 с ({dur:.0f} с) — стримеры такие не засчитывают")
    if not info.get("audio"):
        add("mute", "нет звука")
    elif (mute := media.silence(path)) > max(media.MUTE_MAX, dur * 0.15):
        add("mute", f"{mute:.0f} с из {dur:.0f} без звука")
    imgs = frames(path, dur)
    if imgs and _dark(imgs):
        add("dark", "чёрный экран")
    if expect.get("content") in ai.GAME_KINDS and expect.get("title") and ai.hollow_title(
            expect["title"], f"{expect.get('label') or ''} {expect.get('tags') or ''}"):
        add("title", "название ни о чём: не понять, что происходит в клипе")
    for t in (expect.get("tags") or "").split():
        if t and not earn._has(t, expect.get("title", "")):
            add("tag", f"нет тега {t} в названии")
    seen = ai.read_frames(imgs) if imgs else {}
    labels = seen.get("labels", [])
    if seen:
        if expect.get("label") and not has_label(expect["label"], labels):
            add("label", f"на видео не видно «{expect['label']}»"
                + (f" (написано: {', '.join(labels)[:80]})" if labels else " (надписей нет)"))
        for bad in expect.get("forbid") or []:
            if bad and has_label(bad, labels):
                add("forbid", f"на видео чужая надпись «{bad}»")
        kind = seen.get("kind")
        if game and kind == "film":
            add("kind", "похоже на фильм, а нарезано как игра")
        if expect.get("content") == "movie" and kind == "game":
            add("kind", "похоже на игру, а нарезано как фильм")
        # свободный текст ИИ («проблем нет», «лицо под субтитрами») не повод держать ролик — только
        # подсказка к уже найденным замечаниям
        note = (seen.get("notes") or "").strip()
        if probs and note and not re.fullmatch(r"(?i)[\s.\-—]*(нет|ok|ок|пусто|норм\w*|проблем нет|всё хорошо)?[\s.]*", note):
            add("note", "ИИ заметил: " + note)
    return {"ok": not probs, "problems": probs, "codes": codes, "labels": labels, "ai": bool(seen),
            "shot": imgs[len(imgs) // 2] if imgs else None}


def _download(vid: str, d: Path, cookies: Path | None = None) -> Path | None:
    """Ролик с канала в низком качестве — только чтобы прочитать надписи на кадрах."""
    from yt_dlp import YoutubeDL
    from . import config as cfg
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "outtmpl": str(d / f"{vid}.%(ext)s"),
            "format": "best[height<=720][ext=mp4]/best[height<=720]/best", "socket_timeout": 30}
    if cfg.YTDLP_COOKIES and Path(cfg.YTDLP_COOKIES).exists():
        opts["cookiefile"] = cfg.YTDLP_COOKIES
    elif cookies:   # вход из профиля браузера канала — иначе YouTube требует «подтвердить, что не бот»
        opts["cookiefile"] = str(cookies)
    with YoutubeDL(opts) as y:
        y.download([f"https://www.youtube.com/shorts/{vid}"])
    return next(iter(d.glob(f"{vid}.*")), None)


def audit_channel(camps: dict, limit: int | None = 30, progress=None, own: str = "") -> str:
    """Уже выложенные Shorts игрового канала: у каждого — теги стримера в названии и описании и надпись
    на видео (ник стримера или твой канал). Отчёт — HTML для Telegram."""
    import html
    import shutil
    import tempfile
    from . import pipeline
    ids = earn.channel_shorts()
    if limit:
        ids = ids[:limit]
    own_label = own or pipeline.own_label("game")
    own = earn.owners()
    tmp = Path(tempfile.mkdtemp(prefix="qa_"))
    good, bad, skipped, nodl = 0, [], 0, 0
    from . import ytupload
    try:
        cookies = ytupload.cookies_file("game")
    except Exception as e:
        log.warning("cookies: %s", e)
        cookies = None
    try:
        for k, vid in enumerate(ids, 1):
            progress and progress(f"🔎 Ролик {k}/{len(ids)}…")
            try:
                i = earn._info(vid)
            except Exception:
                skipped += 1
                continue
            cid = earn.detect_camp(i, camps, own.get(vid))
            c = camps.get(cid) or {}
            exp = {"content": "mlbb", "label": c.get("label") or own_label,
                   "forbid": [x.get("label") or "" for k2, x in camps.items() if k2 != cid] + [pipeline.own_label("kino")],
                   "tags": c.get("tags", ""), "title": i["title"], "desc": i["desc"]}
            probs = []
            for t in exp["tags"].split():
                if not earn._has(t, i["title"]):
                    probs.append(f"нет {t} в названии")
                if not earn._has(t, i["desc"]):
                    probs.append(f"нет {t} в описании")
            seen = False
            try:
                f = _download(vid, tmp, cookies)
                if f:
                    r = check(f, {**exp, "tags": "", "title": ""})   # теги уже проверили выше — и в описании тоже
                    probs += [p for p in r["problems"] if not p.startswith("нет тега")]
                    seen = True
                    f.unlink(missing_ok=True)
                else:
                    nodl += 1
            except Exception as e:
                log.warning("audit download %s: %s", vid, str(e)[:120])
                nodl += 1   # одной строкой в итоге, а не у каждого ролика
            link = f"<a href='https://youtube.com/shorts/{vid}'>{html.escape(i['title'][:45])}</a>"
            who = f" [{html.escape(c.get('name', ''))}]" if c else ""
            if probs:
                bad.append(f"⚠️ {link}{who}\n   " + "; ".join(html.escape(p) for p in probs))
            elif seen:   # в порядке — только если и надпись на видео проверена
                good += 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    head = f"🔎 <b>Проверка канала</b> — {len(ids)} последних Shorts\n✅ В порядке: {good}"
    if skipped:
        head += f"\n❔ Не открылись: {skipped}"
    if nodl:
        head += (f"\n⚠️ Надписи на видео не проверены у {nodl} (теги у них проверены): YouTube не дал скачать"
                 + (" (вход в профиле браузера канала не найден — нажми «🔑 YouTube: Игры» в 🔑 Аккаунтах)"
                    if not cookies else ""))
    if not bad:
        return head
    return (head + f"\n⚠️ С замечаниями: {len(bad)}\n\n" + "\n".join(bad)
            + "\n\n<i>Теги исправит «🏷 Проверить теги». Надпись на видео — только перезалить: пришли исходник "
              "и выбери стримера, старый ролик удали в Studio.</i>")
