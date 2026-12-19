"""Короткая версия ролика фильма до 59 с, если YouTube заблокировал длинный по заявке Content ID.

YouTube блокирует Shorts длиннее минуты, на которые пришла заявка правообладателя. Длинный ролик фильма
после выкладки бот держит здесь KEEP_DAYS дней (файл + где кончается сцена и где реплики). Если ролик
заблокирован во всём мире (видно через YouTube API) или владелец нажал «✂️ Короткая версия», бот
собирает версию до 59 с: начало сцены до конца реплики + эдит про героя, и ставит её на публикацию
так же, как обычный клип. Заблокированный ролик с канала сам не удаляется.
"""
import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

from . import config as cfg
from . import store

log = logging.getLogger(__name__)

DIR = cfg.DATA_DIR / "shortfix"
LIMIT = 59.0        # Shorts с заявкой Content ID не блокируются, если короче минуты
LONG = 60.5         # ролик длиннее — кандидат на короткую версию
KEEP_DAYS = 3       # блокировка приходит в первые часы после выкладки; дольше файл не держим
EDIT_MAX = 15.0     # эдит про героя длиннее — не сохраняем, режем просто по реплике
WORLD_MIN = 150     # «заблокировано во всём мире»: в blocked столько стран или allowed почти пуст


def merge(spans, gap: float = 0.25):
    out = []
    for a, b in sorted((float(a), float(b)) for a, b in spans or [] if b > a):
        if out and a - out[-1][1] <= gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def plan(dur: float, body_end: float | None, speech, limit: float = LIMIT) -> list[tuple[float, float]]:
    """Куски длинного ролика для короткой версии: начало сцены до конца реплики + эдит в конце.
    Не обрывает реплику, если в первых секундах есть её конец."""
    edit = 0.0
    if body_end and 0 < body_end < dur and dur - body_end <= EDIT_MAX:
        edit = dur - body_end
    room = limit - edit - 0.2
    ends = [b for a, b in merge(speech) if b + 0.25 <= room]
    starts_inside = [(a, b) for a, b in merge(speech) if a < room < b]
    if ends:
        cut = max(ends) + 0.25
        if not starts_inside and room - cut > 3.0:
            cut = room   # после последней реплики тишина/действие — берём до предела
    else:
        cut = room
    keep = [(0.0, round(cut, 3))]
    if edit:
        keep.append((round(body_end, 3), round(dur, 3)))
    return keep


def blocked_world(region: dict) -> bool:
    """По regionRestriction из YouTube API: ролик закрыт почти везде (а не в нескольких странах)."""
    if not region:
        return False
    if "allowed" in region:
        return len(region.get("allowed") or []) < 10
    return len(region.get("blocked") or []) >= WORLD_MIN


def make(src: Path, dst: Path, keep) -> Path:
    """Склеивает куски keep в новый файл (короткая склейка звука, чтобы не щёлкало)."""
    parts, ins = [], []
    for i, (a, b) in enumerate(keep):
        fo = max(0.0, b - a - 0.05)
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}];"
                     f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,"
                     f"afade=t=in:d=0.04,afade=t=out:st={fo:.3f}:d=0.05[a{i}]")
        ins.append(f"[v{i}][a{i}]")
    g = ";".join(parts) + ";" + "".join(ins) + f"concat=n={len(keep)}:v=1:a=1[v][a]"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-filter_complex", g, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(dst)], check=True, timeout=900)
    return dst


def stash(cid: str, mp4: Path, meta: dict, yt_url: str, chat: int) -> bool:
    """После выкладки: длинный ролик фильма сохранить на KEEP_DAYS дней. True — файл перенесён сюда."""
    if meta.get("chan") != "kino" or float(meta.get("dur") or 0) <= LONG or not yt_url or meta.get("short_of"):
        return False
    DIR.mkdir(parents=True, exist_ok=True)
    shutil.move(str(mp4), DIR / f"{cid}.mp4")
    info = {k: meta.get(k) for k in ("title", "desc", "adult", "reasons", "content", "chan", "key", "body_end",
                                     "speech", "dur", "uid", "src_url", "src_tg", "src_name", "expect", "pattern")}
    info.update(yt_url=yt_url, chat=chat, ts=time.time(), state="watch")
    (DIR / f"{cid}.json").write_text(json.dumps(info, ensure_ascii=False))
    return True


def items() -> list[tuple[str, dict]]:
    if not DIR.exists():
        return []
    out = []
    for mf in sorted(DIR.glob("*.json")):
        m = store.read_json(mf, {}) or {}
        if m and (DIR / f"{mf.stem}.mp4").exists():
            out.append((mf.stem, m))
    return out


def cleanup(now: float | None = None):
    now = now or time.time()
    if not DIR.exists():
        return
    for f in DIR.iterdir():
        try:
            if f.stat().st_mtime < now - KEEP_DAYS * 86400:
                f.unlink(missing_ok=True)
        except OSError:
            pass


def build(cid: str, outbox: Path) -> str | None:
    """Собрать короткую версию сохранённого ролика и положить в «исходящие» YouTube. → id нового клипа."""
    mf = DIR / f"{cid}.json"
    m = store.read_json(mf, {}) or {}
    src = DIR / f"{cid}.mp4"
    if not m or not src.exists() or m.get("state") == "done":
        return None
    keep = plan(float(m.get("dur") or 0), m.get("body_end"), m.get("speech") or [])
    new = f"{cid}s"
    outbox.mkdir(parents=True, exist_ok=True)
    make(src, outbox / f"{new}.mp4", keep)
    meta = {k: v for k, v in m.items() if k not in ("yt_url", "chat", "ts", "state", "speech", "body_end")}
    meta.update(key=(m.get("key") or cid) + "|short", short_of=m.get("yt_url", ""),
                dur=round(sum(b - a for a, b in keep), 2))
    (outbox / f"{new}.json").write_text(json.dumps(meta, ensure_ascii=False))
    m["state"], m["short"] = "done", new
    mf.write_text(json.dumps(m, ensure_ascii=False))
    src.unlink(missing_ok=True)
    log.info("shortfix: %s → %s, куски %s", cid, new, keep)
    return new
