"""💵 Заработок по кампаниям стримеров: сколько принёс каждый ролик и всего.

Для каждого опубликованного ролика кампании (журнал публикаций) бот берёт с YouTube просмотры,
длину, название и описание и проверяет условия заказчика:
  • теги кампании в названии и в описании («под видео»), ник в названии и строка в описании, если их требуют;
  • нет тегов других стримеров; длина в рамках условий; YouTube в списке площадок; не повтор;
  • ник стримера на видео (ставит сам бот при монтаже; у роликов, исправленных через /campfix, — «проверь сам»);
  • окно учёта: просмотры засчитываются N дней с выпуска — после окна берём последний замер в окне.
Выплата — по ставкам кампании (наибольший порог, не выше набранных просмотров).
Замеры просмотров копятся раз в день (snapshot) — так считается окно в 14 дней.
"""
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone

from . import config as cfg

log = logging.getLogger(__name__)
SNAP = cfg.DATA_DIR / "camp_views.json"   # {video_id: [[ts, views], ...]}
HIST = cfg.DATA_DIR / "earn_hist.json"    # {id стримера: [[ts, засчитанная сумма], ...]} — для скорости и прогноза
HIST_KEEP = 30 * 86400


def hist_add(hist: dict, cid: str, ts: float, good: int) -> dict:
    """Запись засчитанной суммы: записи за последний час схлопываются в одну, старше 30 дней удаляются."""
    pts = [p for p in hist.get(cid, []) if ts - p[0] <= HIST_KEEP]
    if pts and ts - pts[-1][0] < 3600:   # тот же час: обновляем значение, время записи не сдвигаем —
        pts[-1] = [pts[-1][0], int(good)]   # иначе при частых открытиях история не копится
    else:
        pts.append([ts, int(good)])
    hist[cid] = pts
    return hist


def speed(points: list, now: float) -> float | None:
    """Просмотров в сутки: по самой старой записи давностью от 1 до 3 суток. None — такой записи нет."""
    cand = [p for p in points if 86400 <= now - p[0] <= 3 * 86400]
    if not cand or not points:
        return None
    t0, v0 = min(cand)
    t1, v1 = max(points)
    return (v1 - v0) / ((t1 - t0) / 86400) if t1 > t0 else None


def forecast(good: int, nxt: int, spd: float | None, now: float) -> str:
    """Строка скорости и прогноза для блока стримера ('' — все ставки набраны)."""
    if not nxt:
        return ""
    if spd is None:
        return "📈 скорость роста будет видна, если открыть отчёт снова не раньше чем через сутки"
    if spd < 1:   # меньше просмотра в сутки — по сути стоит
        return "📉 сумма не растёт — нужны новые ролики про этого стримера"
    days = max(1, math.ceil((nxt - good) / spd))
    if days > 365:
        return f"📈 растёт ≈ {_n(round(spd))} просм./сутки → до {_n(nxt)} больше года при такой скорости"
    when = datetime.fromtimestamp(now + days * 86400, timezone(timedelta(hours=cfg.TZ_OFFSET))).strftime("%d.%m")
    return f"📈 растёт ≈ {_n(round(spd))} просм./сутки → до {_n(nxt)} ≈ через {days} дн. ({when})"


def parse_rates(text: str) -> list[tuple[int, int]]:
    """«50 000 — 1 000 ₽», «50.000 просмотров - 1.000 ₽», «500 000+ просмотров → 30 000 ₽» → [(50000, 1000), …]"""
    out = []
    for ln in (text or "").splitlines():
        nums = [int(re.sub(r"\D", "", n)) for n in re.findall(r"\d[\d .,]*\d|\d", ln)]
        nums = [n for n in nums if n]
        if len(nums) >= 2 and re.search(r"₽|руб|\$|сум", ln) and nums[0] > nums[1]:
            out.append((nums[0], nums[1]))
    return sorted(set(out))


def _n(x: int) -> str:
    return f"{x:,}".replace(",", " ")


def payout(views: int, rates: list[tuple[int, int]]) -> int:
    best = 0
    for need, pay in rates:
        if views >= need:
            best = max(best, pay)
    return best


def is_summed(c: dict) -> bool:
    """Складывать ли просмотры всех роликов стримера. По умолчанию нет: ставку должен набрать каждый ролик сам.
    Складываем, только если в карточке кампании прямо стоит sum_views: true."""
    return c.get("sum_views") is True


def window_days(c: dict) -> int:
    m = re.search(r"(\d+)\s*(дн|day)", (c.get("window") or "") + " " + (c.get("raw") or ""), re.I)
    if m:
        return int(m.group(1))
    if re.search(r"2\s*недел", (c.get("window") or "") + (c.get("raw") or ""), re.I):
        return 14
    return 14


def _load_snap() -> dict:
    try:
        return json.loads(SNAP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _info(vid: str, client: str = "") -> dict:
    """Название, описание, длина, просмотры ролика. Нужны только данные, не видео: если YouTube не отдаёт
    форматы (бывает без входа), yt-dlp раньше падал на «Requested format is not available» и ролик
    считался «не открылся», хотя данные были."""
    from . import ytapi
    if ytapi.available("game"):   # официальный API: точнее и не ломается от смены сайта
        try:
            got = ytapi.info("game", [vid]).get(vid)
            if got is None:
                raise RuntimeError("Video unavailable (removed)")
            return got
        except RuntimeError:
            raise
        except Exception as e:
            log.warning("ytapi info %s: %s — через yt-dlp", vid, e)
    from yt_dlp import YoutubeDL
    from pathlib import Path
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "ignore_no_formats_error": True, "socket_timeout": 30, "extractor_retries": 3}
    if cfg.YTDLP_COOKIES and Path(cfg.YTDLP_COOKIES).exists():
        opts["cookiefile"] = cfg.YTDLP_COOKIES
    if client:
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
    with YoutubeDL(opts) as y:
        i = y.extract_info(f"https://www.youtube.com/shorts/{vid}", download=False)
    return {"views": int(i.get("view_count") or 0), "views_raw": i.get("view_count"),
            "dur": float(i.get("duration") or 0),
            "title": i.get("title") or "", "desc": i.get("description") or "",
            "ts": float(i.get("timestamp") or 0), "privacy": i.get("availability") or ""}


def owners() -> dict:
    """id видео → кампания по ПОСЛЕДНЕЙ записи журнала (ролик принадлежит одному стримеру)."""
    own = {}
    try:
        lines = (cfg.DATA_DIR / "publog.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return own
    first: dict[str, float] = {}   # когда ролик вышел: самая ранняя запись о нём (а не время правки /campfix)
    for ln in lines:
        try:
            x = json.loads(ln)
        except ValueError:
            continue
        m = re.search(r"/shorts/([\w-]{6,})", x.get("url", ""))
        if not (m and x.get("ok")):
            continue
        vid, ts = m.group(1), x.get("pub") or x.get("ts") or time.time()
        first[vid] = min(first.get(vid, ts), ts)
        if "camp" in x:
            own[vid] = {"camp": x["camp"], "ts": first[vid],
                        "fixed": bool(x.get("fixed")), "title": x.get("title", "")}
    return own


def campaign_videos(cid: str) -> list[dict]:
    """Ролики кампании (YouTube): только те, чья последняя привязка — к этой кампании."""
    return [{"id": v, **o} for v, o in owners().items() if o["camp"] == cid]


def views_at(points: list, t_end: float, now_views: int | None = None) -> tuple[int | None, str]:
    """Просмотры на конец окна учёта по замерам [[время, просмотры], …].
    → (просмотры, точность): exact — замер в пределах суток от конца окна или между двумя замерами;
    low — последний замер раньше (на конец окна было не меньше); high — замеров в окне нет, есть только
    поздние (на конец окна было не больше); None — данных нет."""
    pts = sorted((t, v) for t, v in points if v is not None)
    before = [p for p in pts if p[0] <= t_end]
    after = [p for p in pts if p[0] > t_end]
    if before and after:
        (t0, v0), (t1, v1) = before[-1], after[0]
        if t_end - t0 <= 6 * 3600:
            return v0, "exact"
        return int(v0 + (v1 - v0) * (t_end - t0) / max(1.0, t1 - t0)), "exact"
    if before:
        return before[-1][1], ("exact" if t_end - before[-1][0] <= 86400 else "low")
    if after:
        return after[0][1], "high"
    return now_views, "high" if now_views is not None else ""


def snapshot(camps: dict, progress=None) -> int:
    """Раз в сутки записать просмотры всех Shorts кампаний, чьё окно ещё не закрылось (и сутки после —
    чтобы был замер ровно на конец окна). Ролики берём и из журнала, и с канала по тегам."""
    snap, n, own = _load_snap(), 0, owners()
    ids = {v: o.get("camp", "") for v, o in own.items()}
    try:
        for vid in channel_shorts(limit=200):
            ids.setdefault(vid, "")
    except Exception as e:
        log.warning("snapshot: список канала: %s", e)
    for vid in ids:
        try:
            i = _info(vid)
        except Exception as e:
            log.warning("views %s: %s", vid, e)
            continue
        cid = detect_camp(i, camps, own.get(vid))
        if not cid:
            continue
        pub = i.get("ts") or own.get(vid, {}).get("ts") or time.time()
        if time.time() - pub > (window_days(camps[cid]) + 2) * 86400:
            continue
        snap.setdefault(vid, []).append([time.time(), i["views"]])
        n += 1
        progress and progress(f"📈 Просмотры: {n}…")
    SNAP.write_text(json.dumps(snap), encoding="utf-8")
    return n


def channel_shorts(limit: int = 1000, chan: str = "game") -> list[str]:
    """Все Shorts канала (id), новые первыми — не только то, что выложил бот."""
    return [vid for vid, _ in channel_titles(limit, chan)]


def channel_titles(limit: int = 1000, chan: str = "game") -> list[tuple[str, str]]:
    """Все Shorts канала одним запросом: (id, название), новые первыми."""
    from yt_dlp import YoutubeDL
    from . import ytupload
    url = f"https://www.youtube.com/channel/{ytupload.CHANNELS[chan]['id']}/shorts"
    with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": limit, "skip_download": True}) as y:
        return [(e["id"], e.get("title") or "")
                for e in (y.extract_info(url, download=False).get("entries") or []) if e.get("id")]


def _has(tag: str, text: str) -> bool:
    return bool(re.search(r"(?i)" + re.escape(tag) + r"(?![\w])", text or ""))


def detect_camp(i: dict, camps: dict, own: dict | None) -> str:
    """Чей ролик: по тегам стримера в названии/описании; нет тегов — по привязке в журнале бота."""
    best, score = "", 0
    for cid, c in camps.items():
        tags = (c.get("tags") or "").split()
        sc = sum(_has(t, i["title"]) + _has(t, i["desc"]) for t in tags)
        if sc > score:
            best, score = cid, sc
    o = (own or {}).get("camp", "")
    return best or (o if o in camps else "")   # кампанию могли удалить — её роликов в отчёте нет


def camp_req(c: dict) -> dict:
    """Требования кампании к ролику: разобранные из объявления (req) + теги и длина из карточки."""
    req = dict(c.get("req") or {})
    req["min_len"] = int(c.get("min_len") or req.get("min_len") or 0)
    req["tags"] = (c.get("tags") or "").split()
    return req


def check(i: dict, cid: str, camps: dict, own: dict | None = None, dup: bool = False) -> dict:
    """Все условия заказчика для одного ролика (i — данные с YouTube: title, desc, dur, ts).
    fix — исправит правка названия/описания в Studio (/campfix), manual — правкой текста не исправить,
    hand — проверить глазами (бот этого не видит), closed — окно учёта уже закрыто."""
    c = camps[cid]
    req = camp_req(c)
    fix, manual, hand = [], [], []
    tags = req["tags"]
    miss_t = [t for t in tags if not _has(t, i["title"])]
    miss_d = [t for t in tags if not _has(t, i["desc"])]
    if miss_t:
        fix.append("нет в названии: " + " ".join(miss_t))
    if miss_d:
        fix.append("нет в описании: " + " ".join(miss_d))
    nick = (req.get("nick") or (c.get("label") or "").split(":")[-1]).strip()
    if req.get("nick_in_title") and nick and nick.lower() not in i["title"].lower():
        fix.append(f"нет ника {nick} в названии")
    line = (req.get("desc_line") or "").strip()
    if line and line.lower() not in i["desc"].lower():
        fix.append("нет обязательной строки в описании")
    mine = {x.lower() for x in tags} | {"#shorts"}
    foreign = [c2["name"] for cid2, c2 in camps.items() if cid2 != cid and
               any(_has(t, i["title"] + " " + i["desc"]) for t in (c2.get("tags") or "").split()
                   if t.lower() not in mine)]
    if foreign:
        fix.append("чужие теги: " + ", ".join(foreign))
    dur = i.get("dur") or 0
    if req["min_len"] and dur and dur < req["min_len"]:
        manual.append(f"короче {req['min_len']} с ({dur:.0f} с)")
    if req.get("max_len") and dur and dur > req["max_len"]:
        manual.append(f"длиннее {req['max_len']} с ({dur:.0f} с)")
    plats = req.get("platforms") or []
    if plats and "youtube" not in plats:
        manual.append("за YouTube не платит (только " + ", ".join(plats) + ")")
    if dup:
        manual.append("повтор: такой же клип уже есть на канале")
    if req.get("watermark", True) and ((own or {}).get("fixed") or not own):
        hand.append("ник на видео")
    if req.get("no_swear"):
        hand.append("без мата")
    pub = i.get("ts") or (own or {}).get("ts") or time.time()
    return {"fix": fix, "manual": manual, "hand": hand,
            "closed": (time.time() - pub) / 86400 > window_days(c), "age": (time.time() - pub) / 86400}


def _other_platforms(camps: dict, progress=None) -> dict:
    """Клипы кампаний в TikTok/Instagram из журнала публикаций: просмотры через yt-dlp по ссылке.
    → {camp: (окно закрыто — сегодняшние просмотры, без замера на конец окна; идёт учёт; строки)}. Без ссылки (бот не смог её узнать) — пропускаем."""
    import html
    out = {}
    try:
        rows = [json.loads(ln) for ln in (cfg.DATA_DIR / "publog.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()]
    except (OSError, ValueError):
        return out
    rows = [r for r in rows if r.get("plat") in ("tt", "ig") and r.get("ok") and r.get("url") and r.get("camp") in camps]
    for r in rows:
        progress and progress("💵 TikTok/Instagram…")
        try:
            from yt_dlp import YoutubeDL
            with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
                views = int(y.extract_info(r["url"], download=False).get("view_count") or 0)
        except Exception as e:
            log.warning("views %s: %s", r["url"], e)
            continue
        win = window_days(camps[r["camp"]])
        age = (time.time() - r["ts"]) / 86400
        closed, opened, lines = out.setdefault(r["camp"], (0, 0, []))
        name = "TikTok" if r["plat"] == "tt" else "Instagram"
        lines.append(f"📱 <a href='{html.escape(r['url'])}'>{name}: {html.escape(r['title'][:35])}</a> — {_n(views)} просм."
                     + ("" if age > win else ", идёт учёт"))
        out[r["camp"]] = (closed + views, opened, lines) if age > win else (closed, opened + views, lines)
    return out


def report(camps: dict, progress=None) -> tuple[str, int]:
    """Все Shorts игрового канала: просмотры каждого, чей ролик, выполнены ли условия, сколько он принёс.
    Возвращает (текст HTML, итого ₽)."""
    import html
    snap, own = _load_snap(), owners()
    try:
        ids = channel_shorts()[::-1]   # старые первыми: «дублем» помечается повтор, а не оригинал
    except Exception as e:
        return f"💵 Не открылся список Shorts канала: {html.escape(str(e)[:150])}", 0
    for v in own:   # ролики из журнала, которых нет в списке (скрыты/удалены) — тоже покажем
        if v not in ids:
            ids.append(v)
    groups: dict[str, list] = {cid: [] for cid in camps}
    groups[""] = []
    sums = {cid: 0 for cid in groups}      # окно закрыто — засчитано
    pending = {cid: 0 for cid in groups}   # окно идёт — по сегодняшним просмотрам, может вырасти
    unsure = {cid: 0 for cid in groups}    # срок кончился без замера: столько могли набрать, но это не точно
    fixable = 0   # сколько вернёт исправление текста через /campfix
    best = {cid: (0, "") for cid in groups}   # ближе всех к первой ставке из тех, у кого учёт идёт
    # при sum_views просмотры складываются: все ролики стримера (и его клипы в TikTok/Instagram) → ставка по сумме
    vsum = {cid: {"closed": 0, "open": 0, "maybe": 0, "bad": 0, "n": 0} for cid in groups}
    summed = {cid: is_summed(c) for cid, c in camps.items()}
    views_all, gone, seen_t, dups = 0, [], {}, {}
    for k, vid in enumerate(ids, 1):
        progress and progress(f"💵 Ролик {k}/{len(ids)}…")
        try:
            i = _info(vid)
        except Exception as e:
            gone.append(vid) if re.search(r"unavailable|removed|private|недоступ", str(e), re.I) else \
                groups[""].append(f"❔ {vid} — не открылся ({html.escape(str(e)[:60])})")
            continue
        key = re.sub(r"\W+", "", re.sub(r"#\S+", "", i["title"]).lower())
        seen_t[key] = seen_t.get(key, 0) + 1
        views_all += i["views"]
        snap.setdefault(vid, []).append([time.time(), i["views"]])
        cid = detect_camp(i, camps, own.get(vid))
        link = f"<a href='https://youtube.com/shorts/{vid}'>{html.escape(i['title'][:45])}</a>"
        if seen_t[key] > 1 and not is_generic(key):   # тот же клип второй раз
            link += " ⚠️ дубль"
            dups[key] = seen_t[key]
        if not cid:
            groups[""].append(f"▫️ {link} — {_n(i['views'])} просм.")
            continue
        c = camps[cid]
        rates = parse_rates(c.get("rates") or c.get("raw") or "")
        win = window_days(c)
        pub = i["ts"] or own.get(vid, {}).get("ts", time.time())
        age = (time.time() - pub) / 86400
        chk = check(i, cid, camps, own.get(vid), dup=seen_t[key] > 1 and "дубль" in link)
        fails = chk["fix"] + chk["manual"]
        low_tier = min((need for need, _ in rates), default=0)
        if age <= win:   # окно учёта идёт: сколько уже набрано и сколько дней осталось
            views = i["views"]
            money = 0 if fails else payout(views, rates)
            pending[cid] += money
            vsum[cid]["bad" if fails else "open"] += views
            vsum[cid]["n"] += 1
            if chk["fix"] and not chk["manual"] and not summed[cid]:
                fixable += payout(views, rates)
            if not fails and views < low_tier:
                best[cid] = max(best[cid], (views, link))
            left = max(0.0, win - age)
            vtxt = (f"{_n(views)} просм., идёт учёт — ещё {left:.0f} дн"
                    + (f", до выплаты не хватает {_n(low_tier - views)}" if low_tier and views < low_tier else ""))
        else:   # окно закрыто: платят по просмотрам на конец {win}-го дня
            views, how = views_at(snap.get(vid, []), pub + win * 86400, i["views"])
            if how == "high" and low_tier and views is not None and views < low_tier:
                how = "exact"   # и сейчас меньше порога — значит и на {win}-й день было меньше: точно 0
            money = 0 if fails or views is None else payout(views, rates)
            if views:
                vsum[cid]["bad" if fails else ("maybe" if how == "high" else "closed")] += views
            vsum[cid]["n"] += 1
            if how == "high" and money:   # замера на конец окна нет — знаем только «не больше»
                unsure[cid] += money
                vtxt = f"≤ {_n(views)} просм. на {win}-й день (замера в окне нет — сумма не точная)"
                money = 0
            else:
                vtxt = f"{_n(views or 0)} просм. на {win}-й день" + (" (не меньше)" if how == "low" else "")
            sums[cid] += money
        if summed[cid]:   # при суммировании — коротко: ролик и его просмотры
            line = f"{'✅' if not fails else '❌'} {link} — {_n(views or 0)}" + ("" if age > win else " ⏳")
        elif not money and low_tier and (views or 0) < low_tier:   # до ставки не дошёл — одной строкой
            line = f"{'▫️' if not fails else '❌'} {link} — {_n(views or 0)}" + ("" if age > win else " ⏳")
        else:
            line = f"{'✅' if not fails else '❌'} {link}\n    {vtxt} → <b>{_n(money)} ₽</b>"
        if fails:
            line += "\n    ⚠️ " + html.escape("; ".join(fails))
        if chk["hand"] and not summed[cid]:
            line += "\n    ✋ проверь сам: " + ", ".join(chk["hand"])
        groups[cid].append(line)
    try:
        SNAP.write_text(json.dumps(snap), encoding="utf-8")
    except OSError:
        pass
    other = _other_platforms(camps, progress)   # клипы стримеров в TikTok/Instagram — их просмотры тоже в сумму
    for cid, (closed, opened, lines) in other.items():
        vsum[cid]["maybe"] += closed   # замеров на 14-й день у TikTok/Instagram нет — сумма не точная
        vsum[cid]["open"] += opened
        groups[cid] += lines
    for cid, c in camps.items():   # СУММА просмотров всех роликов стримера → одна ставка
        if not summed[cid]:
            continue
        rs = parse_rates(c.get("rates") or c.get("raw") or "")
        v = vsum[cid]
        good = v["closed"] + v["maybe"] + v["open"]   # всё, что засчитывается (без нарушений)
        sums[cid] = payout(good, rs)
        pending[cid] = 0
        fixable += max(0, payout(good + v["bad"], rs) - sums[cid])
    now = time.time()
    try:
        hist = json.loads(HIST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hist = {}
    for cid in camps:
        if summed[cid] and groups[cid]:
            v = vsum[cid]
            hist_add(hist, cid, now, v["closed"] + v["maybe"] + v["open"])
    try:
        HIST.write_text(json.dumps(hist), encoding="utf-8")
    except OSError:
        pass
    total = sum(sums.values()) + sum(pending.values())   # ставка уже набрана — ролик её не потеряет
    sum_views = sum(v["closed"] + v["maybe"] + v["open"] for v in vsum.values())
    out = [f"💵 <b>Заработок: {_n(total)} ₽</b> — всего просмотров у роликов стримеров: {_n(sum_views)}"
           + (f"\n➕ Если исправить нарушения (/campfix): ещё {_n(fixable)} ₽" if fixable else "")
           + f"\nShorts на канале: {len(ids)}, просмотров всего {_n(views_all)}"]
    for cid, c in camps.items():
        if not groups[cid]:
            continue
        rs = parse_rates(c.get("rates") or c.get("raw") or "")
        tiers = ", ".join(f"{_n(need)}→{_n(pay)} ₽" for need, pay in sorted(rs))
        if summed[cid]:
            v = vsum[cid]
            good = v["closed"] + v["maybe"] + v["open"]
            nxt = min((need for need, _ in rs if need > good), default=0)
            head = (f"💰 <b>{html.escape(c['name'])}: {_n(good)} просм. → {_n(sums[cid])} ₽</b>"
                    + (f"\nдо следующей ставки ({_n(nxt)}) не хватает {_n(nxt - good)}" if nxt else "")
                    + (f"\n{fc}" if (fc := forecast(good, nxt, speed(hist.get(cid, []), now), now)) else "")
                    + f"\n<i>роликов {v['n']}; засчитано: окно закрыто {_n(v['closed'] + v['maybe'])}"
                    + (f", идёт учёт ⏳ {_n(v['open'])}" if v["open"] else "")
                    + (f"; с нарушениями (не считаются) {_n(v['bad'])}" if v["bad"] else "")
                    + (f"\nбез замера на {window_days(c)}-й день — по сегодняшним просмотрам: {_n(v['maybe'])}"
                       if v["maybe"] else "")
                    + f"\nставки за {window_days(c)} дн: {tiers}</i>")
        else:
            first, (top, link) = min((need for need, _ in rs), default=0), best[cid]
            head = (f"💰 <b>{html.escape(c['name'])}: {_n(sums[cid] + pending[cid])} ₽</b> · роликов {len(groups[cid])}"
                    + (f"\nиз них {_n(pending[cid])} ₽ — срок учёта идёт, может вырасти" if pending[cid] else "")
                    + (f"\n❔ возможно, ещё до {_n(unsure[cid])} ₽: нет замера на конец срока" if unsure[cid] else "")
                    + (f"\nближе всех к ставке: {link} — {_n(top)}, не хватает {_n(first - top)}" if link else "")
                    + f"\n<i>платят за каждый ролик отдельно, за {window_days(c)} дн: {tiers}</i>")
        out.append(head + "\n" + "\n".join(groups[cid]))
    if groups[""]:
        out.append(f"▫️ <b>Без кампании</b> ({len(groups[''])}) — нет тегов ни одного стримера, денег не приносят:\n"
                   + "\n".join(groups[""]))
    if dups:
        out.append(f"⚠️ <b>Дубли</b>: {sum(dups.values())} роликов с одинаковым названием — стримеры не платят "
                   "за повторы. Оставь копию с бо́льшими просмотрами, лишние удали в Studio.")
    if gone:
        out.append(f"🗑 Удалены или недоступны: {len(gone)}")
    out.append("❌ — условие заказчика не выполнено, ролик в сумму не идёт (исправь: /campfix).\n"
               "⏳ — срок учёта идёт. Клипы TikTok/Instagram проверь на ставку сам.")
    return "\n\n".join(out), total


# ---------- 📄 список роликов стримера на проверку и выплату ----------
REVIEW_MIN = 50   # меньше просмотров — в список не берём: на сумму не влияет, а менеджеру лишняя ссылка


def _infos(ids: list[str], progress=None) -> dict:
    """Данные роликов разом: YouTube API пачками, без него — yt-dlp в 3 потока. Не открылся — нет в ответе."""
    from concurrent.futures import ThreadPoolExecutor
    from . import ytapi
    if ytapi.available("game"):
        try:
            return ytapi.info("game", ids)
        except Exception as e:
            log.warning("review: ytapi: %s — по одному", e)

    def one(vid):
        try:
            i = _info(vid)
        except Exception as e:
            log.warning("review %s: %s", vid, e)
            return vid, None
        if i["views"] and not i["dur"]:   # при частых запросах YouTube не отдаёт длину и дату — спросить иначе
            try:
                more = _info(vid, "mweb")   # первый ответ не теряем: берём только то, чего в нём не было
                i = {**i, **{k: more[k] for k in ("dur", "ts", "privacy") if not i.get(k) and more.get(k)}}
            except Exception as e:
                log.warning("review %s (повтор): %s", vid, e)
        return vid, i
    out = {}
    with ThreadPoolExecutor(3) as ex:
        for k, (vid, i) in enumerate(ex.map(one, ids), 1):
            if progress and k % 10 == 0 and k < len(ids):   # чаще Telegram не даёт править сообщение
                progress(f"📄 Ролик {k}/{len(ids)}…")
            if i:
                out[vid] = i
    return out


def review_list(camps: dict, cid: str, progress=None) -> dict:
    """Ролики стримера, которые можно отдать менеджеру на выплату, по тем же правилам, что и report().
    → {"items": [{id, title, views, pub, hand, sure, closed}], "skip": [(название, просмотры, причина)],
       "below": [(просмотры, название, срок кончился)] — платят за каждый ролик, а этот первую ставку ещё не набрал,
       "low": сколько роликов меньше REVIEW_MIN, "lost": сколько не открылось, "journal_only": bool,
       "other": сколько клипов стримера в TikTok/Instagram}"""
    snap, own, c = _load_snap(), owners(), camps[cid]
    journal_only = False
    try:
        titles = dict(channel_titles()[::-1])   # старые первыми: повтором считается более поздний
    except Exception as e:
        log.warning("review: список канала: %s", e)
        titles, journal_only = {}, True
    for v, o in own.items():
        titles.setdefault(v, o.get("title", ""))
    tags = (c.get("tags") or "").split()   # открываем только ролики этого стримера: на весь канал YouTube
    mine = [v for v, t in titles.items()   # отвечает «слишком много запросов»
            if own.get(v, {}).get("camp") == cid or (not t and v not in own) or any(_has(x, t) for x in tags)]
    infos = _infos(mine, progress)
    rates, win = parse_rates(c.get("rates") or c.get("raw") or ""), window_days(c)
    first = min((need for need, _ in rates), default=0)
    items, skip, below, seen, low, lost = [], [], [], {}, 0, 0
    for vid, title in titles.items():
        i, o = infos.get(vid), own.get(vid)
        if vid in infos and not (i["dur"] or i["views"]):   # удалён: yt-dlp иногда отдаёт пустышку вместо ошибки
            i = None
        if not i and vid in mine:
            lost += 1
            continue
        key = title_key(i["title"] if i else title)
        seen[key] = seen.get(key, 0) + 1
        if not i or detect_camp(i, camps, o) != cid:
            continue
        chk = check(i, cid, camps, o, dup=seen[key] > 1 and not is_generic(key))
        pub = i.get("ts") or (o or {}).get("ts") or time.time()
        views, how = i["views"], "exact"
        if chk["closed"]:
            views, how = views_at([*snap.get(vid, []), [time.time(), i["views"]]], pub + win * 86400, i["views"])
        views = views or 0
        why = chk["fix"] + chk["manual"]
        req = camp_req(c)   # без длины check() условие по длине пропускает — это надо сказать владельцу
        hand = chk["hand"] + (["длина, YouTube её не отдал"] if not i["dur"] and (req["min_len"] or req.get("max_len"))
                              else []) + ([] if i.get("ts") or (o or {}).get("ts") else ["дата выхода"])
        if i.get("privacy") not in (None, "", "public"):
            why.append("открыт не для всех")
        if why:
            skip.append((i["title"], views, "; ".join(why)))
        elif not is_summed(c) and views < first:
            below.append((views, i["title"], chk["closed"]))
        elif views < REVIEW_MIN:
            low += 1
        else:
            items.append({"id": vid, "title": i["title"], "views": views, "pub": pub, "hand": hand,
                          "sure": how != "high", "closed": chk["closed"]})
    items.sort(key=lambda x: -x["views"])
    skip.sort(key=lambda x: -x[1])
    below.sort(key=lambda x: -x[0])
    return {"items": items, "skip": skip, "below": below, "low": low, "lost": lost, "journal_only": journal_only,
            "other": _count_other(cid)}


def _count_other(cid: str) -> int:
    n = 0
    try:
        lines = (cfg.DATA_DIR / "publog.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    for ln in lines:
        try:
            x = json.loads(ln)
        except ValueError:
            continue
        n += bool(x.get("plat") in ("tt", "ig") and x.get("ok") and x.get("camp") == cid)
    return n


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=cfg.TZ_OFFSET))).strftime("%d.%m")


def review_text(c: dict, items: list[dict], now: float) -> str:
    """Сообщение менеджеру (обычный текст, без разметки)."""
    from . import ytupload
    out = [f"Привет! Нарезки {c['name']}, YouTube Shorts, канал {ytupload.CHANNELS['game']['name']}.",
           f"Роликов: {len(items)}, просмотров вместе: {_n(sum(x['views'] for x in items))} (на {_day(now)}).",
           "Проверьте, пожалуйста, на выплату.", ""]
    out += [f"{k}. https://youtube.com/shorts/{x['id']} — {_n(x['views'])}{'' if x['sure'] else ' сейчас'}, "
            f"вышел {_day(x['pub'])}" for k, x in enumerate(items, 1)]
    return "\n".join(out)


def review_note(c: dict, r: dict, now: float) -> str:
    """Сводка владельцу (HTML): ставка, что проверить самому, что не вошло и почему."""
    import html
    items, rates, win = r["items"], parse_rates(c.get("rates") or c.get("raw") or ""), window_days(c)
    first, out = min((need for need, _ in rates), default=0), []
    if items:
        total = sum(x["views"] for x in items)
        if is_summed(c):
            pay = payout(total, rates)
            out.append(f"💰 {_n(total)} просм. → <b>{_n(pay)} ₽</b>" if pay else
                       f"💰 {_n(total)} просм." + (f" — до первой ставки не хватает <b>{_n(first - total)}</b>"
                                                  if first else ""))
            out.append("❗ Это сумма всех роликов. Если ещё не договорился, спроси менеджера, считает ли он по сумме.")
        elif rates:
            upto = "" if all(x["sure"] for x in items) else "до "
            out.append("💰 За каждый ролик отдельно: "
                       f"<b>{upto}{_n(sum(payout(x['views'], rates) for x in items))} ₽</b>")
        else:
            out.append("💰 Ставки стримера бот не знает — в карточке кампании их нет.")
        ends = sorted(e for x in items if not x["closed"] and (e := x["pub"] + win * 86400) - now <= 3 * 86400)
        if ends:
            out.append(f"⏳ Отправь скорее: у {len(ends)} рол. срок учёта закончится за 3 дня, первый — {_day(ends[0])}.")
        done = sum(x["closed"] for x in items)
        if done:
            out.append(f"📅 У {done} рол. срок учёта уже закончился. Если их уже оплачивали, убери из списка.")
        if not all(x["sure"] for x in items):
            out.append("❔ Где стоит «сейчас», просмотров на конец срока бот не знает — могло быть меньше.")
        hand: dict[str, list] = {}
        for k, x in enumerate(items, 1):
            for h in x["hand"]:
                hand.setdefault(h, []).append(k)
        for h, nums in hand.items():
            out.append(f"✋ Проверь сам: {html.escape(h)} — "
                       + ("все ролики" if len(nums) == len(items) else "№ " + ", ".join(map(str, nums))))
    if r["below"]:
        out.append(f"▫️ Ещё не набрали {_n(first)} просмотров: {len(r['below'])}. Платят за каждый ролик отдельно.")
        going = [f"• {html.escape(t[:40])} — {_n(v)}, не хватает {_n(first - v)}" for v, t, closed in r["below"]
                 if not closed][:3]
        if going:
            out += ["Ближе всех:", *going]
    if r["skip"]:
        out.append(f"\n❌ <b>Не вошли: {len(r['skip'])}</b>")
        out += [f"• {html.escape(t[:40])} ({_n(v)}) — {html.escape(why)}" for t, v, why in r["skip"][:15]]
        if len(r["skip"]) > 15:
            out.append(f"…и ещё {len(r['skip']) - 15}")
        out.append("Теги и описание исправит /campfix.")
    if r["low"]:
        out.append(f"▫️ Меньше {REVIEW_MIN} просмотров: {r['low']} — не включил.")
    if r["lost"]:
        out.append(f"🗑 Не открылись на YouTube: {r['lost']}.")
    if r["other"]:
        out.append(f"📱 В TikTok/Instagram ещё клипов: {r['other']} — в списке их нет, ссылки добавь сам.")
    if r["journal_only"]:
        out.append("⚠️ Список канала не открылся: здесь только ролики из журнала бота.")
    return "\n".join(out)


# ---------- 🧹 дубли на канале ----------
# названия, которые бот сам ставит разным клипам (запасные из ai.py), — не повтор
GENERIC_T = {"моментсострима", "моментизфильма", "топ5моментов", "моментизкаткивmlbb",
             "моментизкаткивpubgmobile", "лучшиймоментфильма"}


def title_key(t: str) -> str:
    """Название без хэштегов, регистра и знаков — так сравниваем копии одного клипа."""
    return re.sub(r"\W+", "", re.sub(r"#\S+", "", t or "").lower())


def is_generic(key: str) -> bool:
    return len(key) < 8 or key in GENERIC_T or bool(re.fullmatch(r"(часть|part)\d+", key))


def plan_dupes(videos: list[dict], camp_tags: list[str]) -> list[dict]:
    """videos: [{id, title, views}]. Группы с одинаковым названием (кроме общих): оставляем копию с тегами
    кампании в названии, при равенстве — с бо́льшими просмотрами; остальные — на удаление.
    [{'title', 'keep': v, 'drop': [v, ...]}]"""
    groups: dict[str, list[dict]] = {}
    for v in videos:
        k = title_key(v.get("title", ""))
        if not is_generic(k):
            groups.setdefault(k, []).append(v)
    out = []
    for vs in groups.values():
        if len(vs) < 2:
            continue
        tagged = lambda v: any(_has(t, v.get("title", "")) for t in camp_tags)
        vs = sorted(vs, key=lambda v: (tagged(v), v.get("views") or 0), reverse=True)
        unsure = vs[0].get("views") is None   # про оставляемую копию ничего не знаем — удаление только отдельно
        out.append({"title": vs[0].get("title", ""), "keep": {**vs[0], "tagged": tagged(vs[0])},
                    "drop": [{**v, "tagged": tagged(v), "extra": unsure or v.get("views") != 0} for v in vs[1:]]})
    return out


def channel_videos(chan: str, limit: int = 300) -> list[dict]:
    """Shorts канала: id, название, просмотры (одним списком, без открытия каждого ролика)."""
    from yt_dlp import YoutubeDL
    from . import ytupload
    url = f"https://www.youtube.com/channel/{ytupload.CHANNELS[chan]['id']}/shorts"
    with YoutubeDL({"quiet": True, "extract_flat": True, "playlistend": limit, "skip_download": True}) as y:
        ents = y.extract_info(url, download=False).get("entries") or []
    # просмотров в этом списке YouTube обычно не отдаёт — None = «не знаю», не 0
    return [{"id": e["id"], "title": e.get("title") or "",
             "views": int(e["view_count"]) if e.get("view_count") is not None else None}
            for e in ents if e.get("id")]


def find_dupes(chan: str, camp_tags: list[str], progress=None) -> list[dict]:
    """Дубли канала с настоящими просмотрами: у кандидатов открываем каждый ролик. Не открылся —
    просмотры None («не знаю»): такой ролик удаляется только отдельной кнопкой, как ролик с просмотрами."""
    vids = channel_videos(chan)
    cand = {x["id"] for g in plan_dupes(vids, camp_tags) for x in [g["keep"], *g["drop"]]}
    for k, v in enumerate(x for x in vids if x["id"] in cand):
        progress and progress(f"🧹 Проверяю просмотры: {k + 1}/{len(cand)}…")
        try:
            i = _info(v["id"])
            raw = i.get("views_raw")   # YouTube не отдал число — «не знаю», а не 0
            v["views"], v["title"] = (int(raw) if raw is not None else None), i["title"] or v["title"]
        except Exception as e:
            log.warning("дубли: %s не открылся: %s", v["id"], e)
            v["views"] = None
    return plan_dupes([v for v in vids if v["id"] in cand], camp_tags)

