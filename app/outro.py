"""Эдит про героя сцены в конце клипа (как в кино-шортсах): 2 крупных плана того, кто выделился,
замедление ×0.5, медленный наезд, контрастный «холодный» цвет, оригинальный звук обрывается —
вступает бас/фонк, в конце затемнение.

Герой = персонаж с самыми крупными планами лица в сцене (чаще всего это и есть главный в этом
фрагменте). Ищем лица по уменьшенной копии сцены тем же детектором, что и для кадрирования.
Музыка: data/music/edit/ (сюда класть фонк/басовые треки); пусто — берём из tension/action/drama.
"""
import logging
import random
import subprocess
from pathlib import Path

from . import fx, media, reframe

log = logging.getLogger(__name__)

PIECE_SRC = 1.1      # сколько секунд оригинала на один план (после замедления ×2 → ~2.2 с)
SLOW = 2.0
N_SHOTS = 2
EDIT_DIR = fx.MUSIC_DIR / "edit"


def _edit_track() -> Path | None:
    files = fx.mood_files("edit") if EDIT_DIR.is_dir() else []
    if not files:
        files = [f for m in ("tension", "action", "drama") for f in fx.mood_files(m)]
    return random.choice(files).resolve() if files else None


def find_hero_shots(src: Path, a: float, b: float, cuts: list[float], work: Path) -> list[float]:
    """Моменты (сек. исходника) с самыми крупными лицами, по одному на план, с разных частей сцены."""
    proxy = work / "hero_proxy.mp4"
    media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src),
               "-an", "-vf", "scale=640:-2,fps=6", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
               str(proxy)])
    samples, scale = reframe._analyze(proxy)
    proxy.unlink(missing_ok=True)
    cand = []
    for s in samples:
        if not s["faces"]:
            continue
        x, w, conf = max(s["faces"], key=lambda f: f[1])
        if conf < 0.6:
            continue
        cand.append((w, a + s["t"], x / (640 * scale) if scale else 0.5))   # ширина лица, время, x 0..1
    if not cand:
        return []
    shot_of = lambda t: sum(1 for c in cuts if c <= t)   # номер плана
    picked, used = [], set()
    for w, t, x in sorted(cand, reverse=True):
        sh = shot_of(t)
        if sh in used or any(abs(t - p[0]) < 3 for p in picked):
            continue
        # кусок не должен перескакивать через склейку
        nxt = min([c for c in cuts if c > t] or [b])
        prv = max([c for c in cuts if c <= t] or [a])
        s0 = max(prv + 0.05, min(t - PIECE_SRC / 2, nxt - PIECE_SRC - 0.05))
        if nxt - prv < PIECE_SRC + 0.1:
            continue
        picked.append((s0, x))
        used.add(sh)
        if len(picked) >= N_SHOTS:
            break
    return sorted(picked)   # по времени — как в фильме


def build(src: Path, info: dict, picks, out_w: int, out_h: int, work: Path, enc: list[str]) -> Path | None:
    """Склеивает эдит из найденных планов. picks: [(старт, x центра лица 0..1)]."""
    if not picks:
        return None
    parts = []
    fps = 30
    for k, (s0, xr) in enumerate(picks):
        p = work / f"hero_{k}.mp4"
        cw = min(info["w"], int(info["h"] * out_w / out_h)) // 2 * 2   # кадр 4:5 по высоте исходника
        cx = int(min(max(xr * info["w"] - cw / 2, 0), info["w"] - cw))
        frames = int(PIECE_SRC * SLOW * fps)
        last = k == len(picks) - 1
        fade = f",fade=t=out:st={PIECE_SRC * SLOW - 0.7:.2f}:d=0.7" if last else ""
        vf = (f"crop={cw}:{info['h']}:{cx}:0,setpts={SLOW}*PTS,fps={fps},"
              f"scale={out_w}:{out_h}:flags=lanczos,"
              # медленный наезд: от 100% до ~108% за план
              f"zoompan=z='1+0.08*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
              f"s={out_w}x{out_h}:fps={fps},"
              f"eq=contrast=1.2:saturation=0.82:brightness=-0.03,colorbalance=bs=0.10:bm=0.04:rh=-0.03,"
              f"unsharp=5:5:0.6:5:5:0,vignette=angle=PI/4,setsar=1,format=yuv420p{fade}")
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{s0:.3f}", "-t", f"{PIECE_SRC:.3f}", "-i", str(src),
                   "-an", "-vf", vf, "-frames:v", str(frames), *enc, str(p)])
        parts.append(p)
    lst = work / "hero_list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    out = work / "hero_edit.mp4"
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy",
               out.name], cwd=work)
    for p in parts:
        p.unlink(missing_ok=True)
    return out


def attach(clip: Path, edit: Path, out: Path, enc: list[str]) -> bool:
    """Клип + эдит. Звук клипа обрывается на склейке, на эдите — бас-трек (быстрый вход, затухание)."""
    track = _edit_track()
    cd = media.probe(clip)["duration"]
    ed = media.probe(edit)["duration"]
    has_a = media.probe(clip).get("audio")
    if track:
        music = (f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo,atrim=0:{ed:.2f},"
                 f"afade=t=in:d=0.15,afade=t=out:st={max(0.0, ed - 0.9):.2f}:d=0.9,volume=0.9[m]")
        inputs = ["-i", str(clip), "-i", str(edit), "-i", str(track)]
    else:   # нет треков — тишина (лучше, чем обрывок диалога)
        music = f"anullsrc=r=44100:cl=stereo,atrim=0:{ed:.2f}[m]"
        inputs = ["-i", str(clip), "-i", str(edit)]
    a0 = ("[0:a]aformat=sample_rates=44100:channel_layouts=stereo,afade=t=out:st="
          f"{max(0.0, cd - 0.08):.2f}:d=0.08[a0]") if has_a else f"anullsrc=r=44100:cl=stereo,atrim=0:{cd:.2f}[a0]"
    g = (f"{a0};{music};[0:v]setsar=1,fps=30,format=yuv420p[v0];[1:v]setsar=1,fps=30,format=yuv420p[v1];"
         "[v0][a0][v1][m]concat=n=2:v=1:a=1[v][a]")
    (out.parent / "hero_mix.txt").write_text(g)
    media.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex_script", "hero_mix.txt",
               "-map", "[v]", "-map", "[a]", *enc, "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
               out.name], cwd=out.parent)
    return True
