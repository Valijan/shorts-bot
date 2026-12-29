"""Подборки: из готовых шортсов за несколько дней собираем одно горизонтальное видео 16:9.

Каждый клип, который бот отправил в Telegram, копируется в архив (DATA_DIR/archive) вместе с названием,
игрой, оценкой и пометкой 18+. Команда /digest берёт ещё не использованные клипы за N дней:
лучший — первым (крючок), остальные по времени. Вертикальный клип ставим по центру кадра 1920×1080
на размытый фон из него же. Для YouTube готовим описание с таймкодами (главы).
Длинные видео набирают часы просмотра — это путь к монетизации без 20 млн просмотров Shorts.
"""
import json
import logging
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import enc
from . import config as cfg
from . import media

log = logging.getLogger(__name__)

ARCHIVE = cfg.DATA_DIR / "archive"
INDEX = ARCHIVE / "index.jsonl"
KEEP_DAYS = 14          # клипы старше удаляем, чтобы не забить диск
MAX_CLIPS = 40
TARGET_SEC = 15 * 60    # больше ~15 минут не собираем
GAME_NAMES = {"mlbb": "MLBB", "pubg": "PUBG Mobile", "movie": "кино"}
GAME_TAGS = {"mlbb": "#mlbb #mobilelegends #mobilelegendsbangbang", "pubg": "#pubgmobile #pubg",
             "movie": "#фильм #кино"}


def _load() -> list[dict]:
    if not INDEX.exists():
        return []
    out = []
    for line in INDEX.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def _save(items: list[dict]):
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items), encoding="utf-8")
    tmp.replace(INDEX)


def cleanup():
    cutoff = time.time() - KEEP_DAYS * 86400
    items, keep = _load(), []
    for i in items:
        if i["ts"] < cutoff or not (ARCHIVE / i["file"]).exists():
            (ARCHIVE / i["file"]).unlink(missing_ok=True)
        else:
            keep.append(i)
    if len(keep) != len(items):
        _save(keep)


def archive(r: dict, adult: bool = False, camp: str = "", uid: int = 0):
    """Копия готового клипа в архив. Ошибки не мешают основной работе бота.
    camp, uid — чья кампания и кто нарезал: по ним копии для соцсети дописывают теги стримера."""
    try:
        src = Path(r["path"])
        if not src.exists():
            return
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        cid = uuid.uuid4().hex[:10]
        shutil.copy(src, ARCHIVE / f"{cid}.mp4")
        title = (r.get("title") or r.get("text") or "").replace("*", "").strip()
        items = _load()
        items.append({"id": cid, "file": f"{cid}.mp4", "ts": time.time(), "title": title[:90],
                      "content": r.get("content", "auto"), "score": float(r.get("score") or 0),
                      "dur": float(r["end"] - r["start"]), "adult": bool(adult), "used": False,
                      **({"camp": camp, "uid": uid} if camp else {})})
        _save(items)
        cleanup()
    except Exception as e:
        log.warning("архив клипа не сохранился: %s", e)


def forget(path: Path):
    """Клип перерезан: его старой копии в архиве больше не место. Узнаём её по размеру, как в posted."""
    try:
        size, items = Path(path).stat().st_size, _load()
        old = [i for i in items if (f := ARCHIVE / i["file"]).exists() and f.stat().st_size == size]
        if old:
            _save([i for i in items if i not in old])
            for i in old:
                (ARCHIVE / i["file"]).unlink(missing_ok=True)
    except OSError as e:
        log.warning("архив: %s", e)


def posted(path: Path, plat: str):
    """Клип вышел в соцсети: его копию из архива туда второй раз не посылать. Копия та же — узнаём по размеру."""
    try:
        size, items = Path(path).stat().st_size, _load()
        for i in items:
            f = ARCHIVE / i["file"]
            if f.exists() and f.stat().st_size == size and plat not in i.get("posted", []):
                i.setdefault("posted", []).append(plat)
                _save(items)
    except OSError as e:
        log.warning("архив: %s", e)


# до этого момента (14.12.2026 23:00 по Ташкенту, PR #30) знак на клипах мог быть чужим: «KINO CHRONOGATETV» на
# играх, «TWITCH: ONESHOTMLBB» на фильмах. Такие клипы из архива в подборки и соцсети больше не берём —
# через 14 дней архив очистится от них сам.
MARKS_OK_SINCE = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc).timestamp()


def pending(days: int = 7, game: str = "") -> list[dict]:
    cutoff = max(time.time() - days * 86400, MARKS_OK_SINCE)
    return [i for i in _load() if not i["used"] and i["ts"] >= cutoff
            and (not game or i["content"] == game) and (ARCHIVE / i["file"]).exists()]


def one_kind(items: list[dict]) -> list[dict]:
    """Фильмы и игры в одну подборку не смешиваем: берём ту часть, где клипов больше."""
    movies = [i for i in items if i["content"] == "movie"]
    games = [i for i in items if i["content"] != "movie"]
    return movies if len(movies) > len(games) else games


def stats(days: int = 7) -> str:
    items = pending(days)
    if not items:
        return "в архиве пока нет новых клипов"
    by: dict[str, int] = {}
    for i in items:
        by[i["content"]] = by.get(i["content"], 0) + 1
    total = sum(i["dur"] for i in items)
    games = ", ".join(f"{GAME_NAMES.get(k, 'разное')}: {v}" for k, v in by.items())
    return f"{len(items)} клипов (~{total / 60:.0f} мин) — {games}"


def _has_audio(p: Path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "csv=p=0", str(p)], capture_output=True, text=True)
    return bool(r.stdout.strip())


def _landscape(src: Path, dst: Path):
    """Вертикальный клип → 1920×1080: по центру сам клип, по бокам размытая копия (размываем
    в маленьком размере — на слабом процессоре так в разы быстрее)."""
    g = ("[0:v]split[a][b];"
         "[a]scale=480:270:force_original_aspect_ratio=increase,crop=480:270,boxblur=12:2,"
         "scale=1920:1080,eq=brightness=-0.08[bg];"
         "[b]scale=-2:1080[fg];[bg][fg]overlay=(W-w)/2:0,setsar=1,fps=30,format=yuv420p[v]")
    if _has_audio(src):
        inputs, amap = ["-i", str(src)], ["-map", "0:a:0"]
    else:   # без звука склейка рассыпется — подкладываем тишину
        inputs = ["-i", str(src), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        amap = ["-map", "1:a", "-shortest"]
    media.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", g, "-map", "[v]", *amap,
               *enc.video_args("fast", 30), "-c:a", "aac", "-b:a", "256k",   # 15 мин на i5: скорость важнее
               "-ar", "48000", "-ac", "2", str(dst)])


def _fmt(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def build(days: int = 7, game: str = "", progress=None) -> dict:
    """{'path', 'dur', 'count', 'title', 'desc', 'adult', 'ids'} — или ошибка, если клипов мало."""
    items = one_kind(pending(days, game))
    if len(items) < 3:
        raise RuntimeError(f"Для подборки нужно хотя бы 3 новых клипа за {days} дн., а есть {len(items)}. "
                           "Нарежь ещё стримов — каждый готовый клип сам попадает в архив.")
    best = max(items, key=lambda i: i["score"])
    rest = sorted((i for i in items if i is not best), key=lambda i: i["ts"])
    picked, total = [], 0.0
    for i in [best, *rest]:
        if len(picked) >= MAX_CLIPS or total + i["dur"] > TARGET_SEC:
            break
        picked.append(i)
        total += i["dur"]

    work = cfg.DATA_DIR / "digest" / uuid.uuid4().hex[:8]
    work.mkdir(parents=True, exist_ok=True)
    parts, chapters, t = [], [], 0.0
    for n, i in enumerate(picked, 1):
        if progress:
            progress(f"🎞 Подборка: клип {n}/{len(picked)}…")
        part = work / f"p{n:03d}.mp4"
        _landscape(ARCHIVE / i["file"], part)
        d = media.probe(part).get("duration") or i["dur"]
        chapters.append(f"{_fmt(t)} {i['title'] or 'Момент ' + str(n)}")
        parts.append(part)
        t += float(d)
    if progress:
        progress("🎞 Склеиваю подборку…")
    lst = work / "list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    out = work / "digest.mp4"
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst.name,
               "-c", "copy", "-movflags", "+faststart", out.name], cwd=work)
    for p in parts:
        p.unlink(missing_ok=True)

    games = {i["content"] for i in picked}
    g = games.pop() if len(games) == 1 else ""
    now = datetime.now(timezone(timedelta(hours=cfg.TZ_OFFSET)))
    period = f"{(now - timedelta(days=days)).strftime('%d.%m')}–{now.strftime('%d.%m')}"
    title = f"Лучшие моменты {GAME_NAMES.get(g, 'стримов')} за {days} дн. ({period})"[:100]
    desc = (f"Лучшие моменты со стримов за {days} дн. — {len(picked)} шт.\n\n" + "\n".join(chapters) +
            f"\n\n{GAME_TAGS.get(g, '')} #нарезка #лучшиемоменты\nTG: {cfg.TG_NICK}").strip()
    return {"path": out, "dur": t, "count": len(picked), "title": title, "desc": desc[:4900],
            "adult": any(i["adult"] for i in picked), "ids": [i["id"] for i in picked]}


def mark_used(ids: list[str]):
    ids = set(ids)
    items = _load()
    for i in items:
        if i["id"] in ids:
            i["used"] = True
    _save(items)
