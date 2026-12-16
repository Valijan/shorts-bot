"""Признаки теневого бана канала. YouTube сам об этом не сообщает — смотрим косвенное:
просмотры новых роликов против прошлых, находятся ли ролики в поиске, видны ли без входа,
отметки в Studio. Итог — подсказка, не приговор."""
from __future__ import annotations

import html
import logging
import re
import statistics
import time

from . import earn, ytupload

log = logging.getLogger("shadow")


def _public(vid: str) -> dict:
    """Ролик глазами зрителя без аккаунта (без cookies): открылся ли, есть ли 18+."""
    from yt_dlp import YoutubeDL
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "ignore_no_formats_error": True,
            "socket_timeout": 30}
    try:
        with YoutubeDL(opts) as y:
            i = y.extract_info(f"https://www.youtube.com/shorts/{vid}", download=False)
        return {"ok": True, "age": int(i.get("age_limit") or 0)}
    except Exception as e:
        return {"ok": False, "err": str(e)[:80]}


def _in_search(query: str, vid: str, n: int = 30) -> bool:
    from yt_dlp import YoutubeDL
    with YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}) as y:
        r = y.extract_info(f"ytsearch{n}:{query}", download=False)
    return any(e.get("id") == vid for e in r.get("entries") or [])


def _clean_title(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"#\S+", "", t)).strip()


def check(chan: str = "game", tags: str = "", progress=None) -> str:
    name = ytupload.CHANNELS[chan]["name"]
    out = [f"🕵️ <b>Теневой бан — {html.escape(name)}</b>"]
    signs = 0
    ids = earn.channel_shorts(60, chan)
    vids = []
    for k, v in enumerate(ids[:40], 1):
        progress and progress(f"🕵️ {name}: ролик {k}/{min(40, len(ids))}…")
        try:
            vids.append({"id": v, **earn._info(v)})
        except Exception:
            pass
    now = time.time()
    aged = [v for v in vids if v["ts"] and now - v["ts"] > 48 * 3600]   # моложе 2 суток — рано судить
    # 1. просмотры: последние 10 «созревших» против 10 до них
    if len(aged) >= 12:
        new, old = aged[:10], aged[10:20]
        mn, mo = statistics.median(v["views"] for v in new), statistics.median(v["views"] for v in old)
        zero = sum(1 for v in new if v["views"] < 10)
        drop = mo and mn < mo * 0.3
        out.append(f"{'⚠️' if drop or zero >= 5 else '✅'} Просмотры: медиана новых {int(mn)} против {int(mo)} "
                   f"раньше; почти без просмотров (меньше 10): {zero} из 10")
        signs += bool(drop) + (zero >= 5)
    else:
        out.append("❔ Просмотры: мало роликов старше 2 суток — сравнивать не с чем")
    # 2. поиск: находятся ли свежие ролики по точному названию и по тегу стримера
    fresh = [v for v in vids if v["ts"] and now - v["ts"] > 6 * 3600][:5]
    found = 0
    for k, v in enumerate(fresh, 1):
        progress and progress(f"🕵️ {name}: ищу в поиске {k}/{len(fresh)}…")
        try:
            found += _in_search(_clean_title(v["title"]), v["id"])
        except Exception as e:
            log.warning("search: %s", e)
    if fresh:
        bad = found <= len(fresh) // 3
        out.append(f"{'⚠️' if bad else '✅'} Поиск по названию: нашлись {found} из {len(fresh)} свежих роликов")
        signs += bad
    for t in tags.split()[:2]:
        mine = [v for v in vids if earn._has(t, v["title"])][:10]
        if not mine:
            continue
        try:
            from yt_dlp import YoutubeDL
            with YoutubeDL({"quiet": True, "extract_flat": True, "skip_download": True}) as y:
                r = y.extract_info(f"ytsearch50:{t}", download=False)
            got = {e.get("id") for e in r.get("entries") or []}
            n = sum(1 for v in mine if v["id"] in got)
            out.append(f"{'⚠️' if not n else '✅'} Поиск по тегу {html.escape(t)}: в первых 50 — {n} наших из {len(mine)}")
            signs += not n
        except Exception as e:
            log.warning("tag search: %s", e)
    # 3. без входа: открываются ли ролики у зрителя без аккаунта и нет ли 18+
    pub = [_public(v["id"]) for v in vids[:5]]
    closed = sum(1 for p in pub if not p["ok"])
    adult = sum(1 for p in pub if p.get("age"))
    if pub:
        out.append(f"{'⚠️' if closed else '✅'} Без входа открываются {len(pub) - closed} из {len(pub)}"
                   + (f"; с 18+: {adult}" if adult else ""))
        signs += bool(closed)
    # 4. отметки в Studio
    try:
        progress and progress(f"🕵️ {name}: смотрю Studio…")
        cr = ytupload.copyright_check(chan)
        if cr.get("ok"):
            marks = {"Content ID": cr.get("claims", 0), "18+": cr.get("age", 0), "нарушение правил": cr.get("rules", 0),
                     "для детей": cr.get("kids", 0), "не для рекламы": cr.get("brand", 0)}
            hit = {k: v for k, v in marks.items() if v}
            out.append(("⚠️ В Studio отметки: " + ", ".join(f"{k} — {v}" for k, v in hit.items())) if hit
                       else "✅ В Studio отметок на видео нет")
            if cr.get("strike"):
                out.append("🛑 В Studio похоже на страйк: «" + html.escape(cr.get("strike_text", "")[:120])
                           + "». Проверь сам: Studio → Главная → «Авторские права»")
            signs += bool(hit) + 2 * bool(cr.get("strike"))
        else:
            out.append(f"❔ Studio не открылась: {html.escape(cr.get('error', ''))}")
    except Exception as e:
        out.append(f"❔ Studio не открылась: {html.escape(str(e)[:100])}")
    verdict = ("🟢 Признаков теневого бана не видно." if signs == 0 else
               "🟡 Есть отдельные признаки — посмотри ещё раз через пару дней." if signs <= 2 else
               "🔴 Много признаков — похоже на ограничение показов. Сделай паузу 2–3 дня, без повторов и чужих "
               "заявок, проверь страйки и отметки в Studio.")
    return "\n".join(out + ["", verdict, "<i>YouTube не сообщает о теневом бане — это оценка по косвенным признакам.</i>"])
