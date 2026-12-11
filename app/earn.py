"""💵 Заработок по кампаниям стримеров: сколько принёс каждый ролик и всего.

Для каждого опубликованного ролика кампании (журнал публикаций) бот берёт с YouTube просмотры,
длину, название и описание и проверяет условия заказчика:
  • теги кампании в названии и в описании («под видео»);
  • длина не меньше минимальной;
  • ник стримера на видео (ставит сам бот при монтаже; у роликов, исправленных через /campfix, — «проверь сам»);
  • окно учёта: просмотры засчитываются N дней с выпуска — после окна берём последний замер в окне.
Выплата — по ставкам кампании (наибольший порог, не выше набранных просмотров).
Замеры просмотров копятся раз в день (snapshot) — так считается окно в 14 дней.
"""
import json
import logging
import re
import time

from . import config as cfg

log = logging.getLogger(__name__)
SNAP = cfg.DATA_DIR / "camp_views.json"   # {video_id: [[ts, views], ...]}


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


def _info(vid: str) -> dict:
    from yt_dlp import YoutubeDL
    with YoutubeDL({"quiet": True, "skip_download": True, "noplaylist": True}) as y:
        i = y.extract_info(f"https://www.youtube.com/shorts/{vid}", download=False)
    return {"views": int(i.get("view_count") or 0), "dur": float(i.get("duration") or 0),
            "title": i.get("title") or "", "desc": i.get("description") or "",
            "ts": float(i.get("timestamp") or 0)}


def owners() -> dict:
    """id видео → кампания по ПОСЛЕДНЕЙ записи журнала (ролик принадлежит одному стримеру)."""
    own = {}
    try:
        lines = (cfg.DATA_DIR / "publog.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return own
    for ln in lines:
        try:
            x = json.loads(ln)
        except ValueError:
            continue
        m = re.search(r"/shorts/([\w-]{6,})", x.get("url", ""))
        if m and "camp" in x and x.get("ok"):
            own[m.group(1)] = {"camp": x["camp"], "ts": own.get(m.group(1), {}).get("ts", x["ts"]),
                               "fixed": bool(x.get("fixed")), "title": x.get("title", "")}
    return own


def campaign_videos(cid: str) -> list[dict]:
    """Ролики кампании (YouTube): только те, чья последняя привязка — к этой кампании."""
    return [{"id": v, **o} for v, o in owners().items() if o["camp"] == cid]


def snapshot(camps: dict, progress=None) -> int:
    """Записать сегодняшние просмотры роликов, чьё окно ещё не закрылось. Возвращает число замеров."""
    snap, n = _load_snap(), 0
    for cid, c in camps.items():
        win = window_days(c) * 86400
        for v in campaign_videos(cid):
            if time.time() - v["ts"] > win + 86400:
                continue
            try:
                i = _info(v["id"])
                snap.setdefault(v["id"], []).append([time.time(), i["views"]])
                n += 1
                progress and progress(f"📈 Просмотры: {n}…")
            except Exception as e:
                log.warning("views %s: %s", v["id"], e)
    SNAP.write_text(json.dumps(snap), encoding="utf-8")
    return n


def report(camps: dict, progress=None) -> tuple[str, int]:
    """Отчёт: (текст HTML, итого ₽)."""
    import html
    snap = _load_snap()
    total, blocks = 0, []
    for cid, c in camps.items():
        vids = campaign_videos(cid)
        if not vids:
            continue
        rates = parse_rates(c.get("rates") or c.get("raw") or "")
        tags = (c.get("tags") or "").split()
        need_len = int(c.get("min_len") or (c.get("req") or {}).get("min_len") or 0)
        win = window_days(c)
        lines, sub = [], 0
        for k, v in enumerate(vids, 1):
            progress and progress(f"💵 {c['name']}: ролик {k}/{len(vids)}…")
            try:
                i = _info(v["id"])
            except Exception as e:
                lines.append(f"❔ {html.escape(v['title'][:45])} — не открылся ({html.escape(str(e)[:60])})")
                continue
            pub = i["ts"] or v["ts"]
            age = (time.time() - pub) / 86400
            views = i["views"]
            if age > win:   # окно закрыто — берём последний замер внутри окна
                inside = [vv for t, vv in snap.get(v["id"], []) if t <= pub + win * 86400]
                views = max(inside) if inside else None
            snap.setdefault(v["id"], []).append([time.time(), i["views"]])
            low_t, low_d = i["title"].lower(), i["desc"].lower()
            fails = []
            miss_t = [t for t in tags if t.lower() not in low_t]
            miss_d = [t for t in tags if t.lower() not in low_d]
            if miss_t:
                fails.append("нет тегов в названии: " + " ".join(miss_t))
            if miss_d:
                fails.append("нет тегов в описании: " + " ".join(miss_d))
            if need_len and i["dur"] and i["dur"] < need_len:
                fails.append(f"короче {need_len} с ({i['dur']:.0f} с)")
            mark = "✋ ник на видео проверь сам" if v["fixed"] else ""
            if views is None:
                money, vtxt = 0, f"окно {win} дн закрыто, замеров в нём нет"
            else:
                money = 0 if fails else payout(views, rates)
                vtxt = f"{_n(views)} просм." + (f" (на {win}-й день)" if age > win else
                                                 f", ещё {max(0, win - age):.0f} дн учёта")
            sub += money
            head = "✅" if not fails else "❌"
            line = f"{head} <a href='https://youtube.com/shorts/{v['id']}'>{html.escape(i['title'][:45])}</a>\n" \
                   f"    {vtxt} → <b>{_n(money)} ₽</b>"
            if fails:
                line += "\n    ⚠️ " + html.escape("; ".join(fails))
            if mark:
                line += f"\n    {mark}"
            lines.append(line)
        total += sub
        nxt = next((need for need, _ in rates if need > 0), 0)
        blocks.append(f"💰 <b>{html.escape(c['name'])}</b> — {_n(sub)} ₽" +
                      (f" (выплата от {_n(nxt)} просм.)" if nxt else "") +
                      "\n" + "\n".join(lines))
    try:
        SNAP.write_text(json.dumps(snap), encoding="utf-8")
    except OSError:
        pass
    if not blocks:
        return "💵 Роликов по кампаниям в журнале пока нет.", 0
    head = f"💵 <b>Заработок по кампаниям: {_n(total)} ₽</b>\n"
    tail = ("\n\n❌ — условие заказчика не выполнено, за такой ролик не заплатят (исправь: /campfix).\n"
            "Учитываю только YouTube; TikTok/Instagram — смотри в приложении.")
    return head + "\n\n".join(blocks) + tail, total
