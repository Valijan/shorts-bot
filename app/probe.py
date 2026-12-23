"""Проба прав: до нарезки спрашиваем YouTube о 2–3 кусках фильма, а о музыке эдита — отдельным роликом без фильма.
Ничего не публикуем: загрузка останавливается на шаге «Проверка», черновик сразу удаляется (ytupload.probe)."""
import asyncio
import hashlib
import html
import logging
import time
from pathlib import Path

from . import config as cfg
from . import enc, media, outro, pipeline, pubsched, store, ui, ytupload

log = logging.getLogger(__name__)
FILE = cfg.DATA_DIR / "film-probe.json"      # {отпечаток видео: {"spans": [[а, б]…], "got": {"0": ответ}, "t": время}}
DRAFTS = cfg.DATA_DIR / "probe-drafts.json"  # {ссылка на черновик: канал} — пока не удалён и владелец не знает
BUSY: set = set()   # черновики, с которыми работаем прямо сейчас
DAYS = 30
PIECES, PIECE_MIN, PIECE_MAX = 3, 30.0, 59.0
CHAN = "kino"


# ---------- фильм ----------

def key_of(src: Path) -> str:
    """Отпечаток исходника: размер и три куска по мегабайту. Название у одного файла бывает разным."""
    size = src.stat().st_size
    h = hashlib.sha1(str(size).encode())
    with open(src, "rb") as f:
        for at in (0, size // 2, max(0, size - (1 << 20))):
            f.seek(at)
            h.update(f.read(1 << 20))
    return h.hexdigest()[:16]


def verdict(got: dict, n: int) -> str:
    """Итог по ответам: блокировка важнее всего, потом претензия; чисто — минимум два чистых куска."""
    a = list(got.values())
    if "block" in a:
        return "block"
    if "claim" in a:
        return "claim"
    return "clean" if n and a.count("clean") >= min(2, n) else ""


def _load() -> dict:
    d = store.read_json(FILE, {}) or {}
    return {k: v for k, v in d.items() if time.time() - float(v.get("t") or 0) < DAYS * 86400}


def saved(src: Path) -> str:
    """Итог прошлой пробы этого видео: block / claim / clean, пусто — пробы не было или она не закончена."""
    try:
        rec = _load().get(key_of(src))
    except OSError:
        return ""
    return verdict(rec["got"], len(rec["spans"])) if rec and rec.get("end") else ""


def pieces(clips: list[dict], dur: float) -> list[tuple[float, float]]:
    """Что проверять: начало, середина и конец фильма — из тех сцен, что пойдут в ролики. Сцен мало — добираем местами
    фильма, где роликов нет."""
    if dur <= PIECE_MAX:
        return [(0.0, dur)]
    cs = sorted((c["start"], c["end"]) for c in clips)
    pick = cs if len(cs) <= PIECES else [cs[0], cs[len(cs) // 2], cs[-1]]
    out = []

    def add(a, b):
        b = min(b, a + PIECE_MAX)
        if b - a < PIECE_MIN:   # короткую сцену расширяем в обе стороны, не выходя за фильм
            a = min(max(0.0, (a + b - PIECE_MIN) / 2), dur - PIECE_MIN)
            b = a + PIECE_MIN
        if len(out) < PIECES and all(b <= x or a >= y for x, y in out):
            out.append((round(a, 2), round(b, 2)))
    for a, b in pick:
        add(a, b)
    for part in (0.25, 0.75, 0.5):
        add(dur * part, dur * part + PIECE_MAX)
    return sorted(out)


def _upload(path: Path) -> dict:
    """Одна проба. Черновик записан на диск раньше, чем его удалят: оборвётся всё — владелец о нём узнает (tell)."""
    links = []

    def on_draft(vid):
        links.append(f"https://youtube.com/shorts/{vid}")
        BUSY.add(links[-1])
        store.update_json(DRAFTS, lambda d: {**(d or {}), links[-1]: CHAN}, {})
    try:
        r = ytupload.probe(path, CHAN, on_draft=on_draft)
        left = r.get("draft")
        if links or left:
            store.update_json(DRAFTS, lambda d: {**{k: v for k, v in (d or {}).items() if k not in links},
                                                 **({left: CHAN} if left else {})}, {})
        return r
    finally:
        BUSY.difference_update(links)


def leftovers() -> list[str]:
    """Черновики проб, которые бот не смог или не успел удалить, — ссылки."""
    return [v for v in store.read_json(DRAFTS, {}) or {} if v not in BUSY]


async def tell(bot, chat: int):
    """Сообщить владельцу о неудалённых черновиках. Не дошло — скажем в следующий раз."""
    if not chat or not (links := leftovers()):
        return
    try:
        await bot.send_message(chat, draft_text(links), disable_web_page_preview=True)
        store.update_json(DRAFTS, lambda d: {k: v for k, v in (d or {}).items() if k not in links}, {})
    except Exception as e:
        log.warning("черновики проб: %s", e)


def _cut(src: Path, a: float, b: float, dst: Path):
    """Кусок для проверки: 720p хватает, чтобы узнать фильм, а в полном качестве минута весит больше 100 МБ."""
    media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-i", str(src), "-t", f"{b - a:.2f}",
               "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:'min(720,ih)',fps=30", "-c:v", "libx264",
               "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", *enc.MID_A, str(dst)])


def film(src: Path, clips: list[dict], dur: float, work: Path, progress=lambda s: None, cancelled=lambda: False) -> dict:
    """{'state': block/claim/clean/"", 'why'}. Ответы пишем сразу: после перезапуска —
    только оставшиеся куски."""
    key = key_of(src)
    rec = _load().get(key) or {"spans": pieces(clips, dur), "got": {}}
    n, why = len(rec["spans"]), ""

    def keep():
        rec.setdefault("t", time.time())   # срок — от первого ответа: повтор не продлевает старые
        store.update_json(FILE, lambda _: {**_load(), key: rec}, {})
    keep()
    for i, (a, b) in enumerate(rec["spans"]):
        if str(i) in rec["got"]:
            continue
        if verdict(rec["got"], n) == "block":   # одной блокировки хватает: лишних черновиков не создаём
            break
        if cancelled():
            raise pipeline.Cancelled()
        progress(f"🧪 Спрашиваю YouTube о правах: кусок {i + 1} из {n}…")
        f = work / f"probe_{i}.mp4"
        try:
            _cut(src, a, b, f)
            r = _upload(f)
        except Exception as e:   # браузер занят или не открылся, кусок не вырезался
            log.warning("проба фильма: %s", e)
            r = {"answer": "", "error": str(e)[:200], "file_sent": False}
        finally:
            f.unlink(missing_ok=True)
        if r["answer"]:
            rec["got"][str(i)] = r["answer"]
            keep()
            continue
        why = r.get("error") or "YouTube не ответил вовремя"
        if not r.get("file_sent") or r.get("limit") or r.get("verify"):   # остальные куски ждёт то же самое
            break
    rec["end"] = True   # дошли до конца сами, а не оборвались: этому итогу можно верить и завтра
    keep()
    return {"state": verdict(rec["got"], n), "why": why}


def text(r: dict) -> str:
    """Что сказать владельцу об итоге пробы."""
    s = {"clean": "🧪 Проба прав: YouTube ничего не нашёл. Это не гарантия: претензия может прийти позже.",
         "claim": "🧪 Проба прав: на фильм есть претензия. Режу ролики до 59 секунд — длиннее YouTube может закрыть.",
         "block": "🧪 Проба прав: YouTube заблокировал кусок этого фильма.",
         }.get(r["state"], "🧪 Права не проверены" + (f": {html.escape(r['why'].strip().splitlines()[0][:150])}" if (r.get("why") or "").strip() else "")
               + ". Режу ролики до 59 секунд.")
    return s


def draft_text(links: list[str]) -> str:
    return "Не смог удалить черновик пробы. Удали его в Studio сам, публиковать не нужно:\n" + "\n".join(links)


# ---------- музыка эдита ----------

QUIET = 3600   # до ближайшей волны должно оставаться больше


def _quiet() -> bool:
    """Тихое время: ничего не режется и не публикуется, до волны далеко, загрузок в запасе хватает."""
    if ui.B.STATE.get("job") or ui.PUBLISHING["cid"] or ui.B.YTQ._queue or ytupload._refused(CHAN):
        return False
    left = ytupload.limit_status(CHAN)["left"]
    if left is not None and left < 3:
        return False
    now = ui.now_local()
    times, n, gap = ui.wave_cfg()
    return pubsched.current_wave(now, times, n, gap) is None and \
        all((s - now).total_seconds() > QUIET for s in pubsched._starts(now, times) if s >= now)


def check_track(work: Path) -> tuple[Path, str] | None:
    """Проверить один известный трек. Не больше одной попытки в день, даже если ответа не было."""
    day = time.strftime("%Y-%m-%d")
    if outro.last_try_day() == day or not (track := outro.next_to_check()):
        return None
    outro.note_try(track, day)
    f = work / "track-probe.mp4"
    try:
        outro.track_video(track, f)
        r = _upload(f)
    finally:
        f.unlink(missing_ok=True)
    if r["answer"]:
        outro.set_rights(track, r["answer"], "проверка на YouTube")
    log.info("музыка: %s — %s", track.name, r["answer"] or r.get("error") or "ответа нет")
    return track, r["answer"]


async def loop(bot):
    """Раз в полчаса: сообщить о забытых черновиках и в тихое время проверить один трек."""
    while True:
        chat = ui.B.get_global().get("auto_chat") or next(iter(cfg.ALLOWED_USERS), 0)
        await tell(bot, chat)
        await asyncio.sleep(1800)
        try:
            if ui.B.get_global().get("yt_mode", "off") != "off" and ytupload.available() and _quiet():
                await asyncio.to_thread(check_track, cfg.DATA_DIR)
        except Exception:
            log.exception("проверка музыки")
