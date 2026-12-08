"""Эдит про героя сцены в конце клипа. Стиль по референсу владельца: 3 плана героя по ~2 с,
склейки точно в долю бита, чёрно-белая картинка с высоким контрастом, виньетка, плёночное зерно,
без замедления и зума. Оригинальный звук обрывается — вступает хип-хоп/трэп-бит, в конце затемнение.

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

N_SHOTS = 3
BEATS_PER_SHOT = 3   # при ~92 BPM это ~2 с на план, как в референсе
EDIT_DIR = fx.MUSIC_DIR / "edit"
DEFAULT_MUSIC_URL = "https://youtu.be/AvXRRSVjtQ4"   # музыка из референса владельца
PIECE_MAX = 2.6


def plan_music() -> tuple[Path | None, float, float]:
    """Трек для эдита, где в нём первая сильная доля и длина плана (BEATS_PER_SHOT долей)."""
    track = _edit_track()
    if not track:
        return None, 0.0, 2.0
    try:
        first, beat = beat_info(track)
    except Exception as e:
        log.warning("beat detect failed: %s", e)
        first, beat = 0.0, 60 / 92
    piece = beat * BEATS_PER_SHOT
    while piece < 1.4:
        piece += beat
    return track, first, min(piece, PIECE_MAX)


def _edit_track() -> Path | None:
    files = fx.mood_files("edit") if EDIT_DIR.is_dir() else []
    if not files:
        files = [f for m in ("tension", "action", "drama") for f in fx.mood_files(m)]
    return random.choice(files).resolve() if files else None


def beat_info(track: Path) -> tuple[float, float]:
    """(первая сильная доля, длина доли в сек.) — по огибающей громкости низких частот, без librosa."""
    import numpy as np
    sr = 11025
    r = subprocess.run(["ffmpeg", "-v", "error", "-t", "30", "-i", str(track), "-ac", "1", "-ar", str(sr),
                        "-af", "lowpass=f=180", "-f", "f32le", "-"], capture_output=True)
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if len(x) < sr * 4:
        return 0.0, 60 / 92
    hop = 256
    env = np.sqrt(np.convolve(x * x, np.ones(hop) / hop, mode="same")[::hop])
    on = np.maximum(np.diff(env, prepend=env[0]), 0)
    on = (on - on.mean()) / (on.std() + 1e-9)
    fr = sr / hop
    lags = np.arange(int(fr * 60 / 160), int(fr * 60 / 70))   # 70–160 BPM
    ac = [float(np.dot(on[:-L], on[L:])) for L in lags]
    beat = lags[int(np.argmax(ac))] / fr
    first = float(np.argmax(on[: int(fr * 3)] > 2.0)) / fr if (on[: int(fr * 3)] > 2.0).any() else 0.0
    return first, float(beat)


def _adur(f: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def import_music(url: str = DEFAULT_MUSIC_URL, minutes: int = 12, chunk: int = 40) -> int:
    """Скачивает звук (первые N минут) и режет на треки по chunk секунд в data/music/edit. Сколько треков."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import download_range_func
    from . import config as cfg
    EDIT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = EDIT_DIR / "_dl"
    tmp.mkdir(exist_ok=True)
    opts = {"format": "ba/b", "outtmpl": str(tmp / "src.%(ext)s"), "quiet": True, "noplaylist": True,
            "download_ranges": download_range_func([], [(0, minutes * 60)]), "force_keyframes_at_cuts": False}
    if getattr(cfg, "YTDLP_COOKIES", "") and Path(cfg.YTDLP_COOKIES).exists():
        opts["cookiefile"] = cfg.YTDLP_COOKIES
    with YoutubeDL(opts) as y:
        y.download([url])
    src = next(iter(sorted(tmp.iterdir())), None)
    if not src:
        return 0
    vid = url.rstrip("/").split("/")[-1].split("=")[-1][:11]
    media.run(["ffmpeg", "-y", "-v", "error", "-ss", "3", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100",
               "-c:a", "libmp3lame", "-b:a", "192k", "-f", "segment", "-segment_time", str(chunk),
               str(EDIT_DIR / f"{vid}_%02d.mp3")])
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    for f in EDIT_DIR.glob(f"{vid}_*.mp3"):   # хвостик короче 15 с не нужен
        if _adur(f) < 15:
            f.unlink(missing_ok=True)
    return len(list(EDIT_DIR.glob(f"{vid}_*.mp3")))


def ensure_music():
    """При старте бота: папка эдита пустая — сами качаем музыку из референса."""
    try:
        if not fx.mood_files("edit") if EDIT_DIR.is_dir() else True:
            n = import_music()
            log.info("edit music: скачал %d треков в %s", n, EDIT_DIR)
    except Exception as e:
        log.warning("edit music import failed: %s", e)


def find_hero_shots(src: Path, a: float, b: float, cuts: list[float], work: Path,
                    piece: float = 2.0) -> list[float]:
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
        s0 = max(prv + 0.05, min(t - piece / 2, nxt - piece - 0.05))
        if nxt - prv < piece + 0.1:
            continue
        picked.append((s0, x))
        used.add(sh)
        if len(picked) >= N_SHOTS:
            break
    return sorted(picked)   # по времени — как в фильме


def build(src: Path, info: dict, picks, out_w: int, out_h: int, work: Path, enc: list[str],
          piece: float = 2.0) -> Path | None:
    """Склеивает эдит из найденных планов. picks: [(старт, x центра лица 0..1)]."""
    if not picks:
        return None
    parts = []
    fps = 30
    for k, (s0, xr) in enumerate(picks):
        p = work / f"hero_{k}.mp4"
        cw = min(info["w"], int(info["h"] * out_w / out_h)) // 2 * 2   # кадр 4:5 по высоте исходника
        cx = int(min(max(xr * info["w"] - cw / 2, 0), info["w"] - cw))
        frames = int(round(piece * fps))
        last = k == len(picks) - 1
        fade = f",fade=t=out:st={piece - 0.6:.2f}:d=0.6" if last else ""
        # ч/б, жёсткий контраст, глубокие тени, виньетка, плёночное зерно
        vf = (f"crop={cw}:{info['h']}:{cx}:0,fps={fps},scale={out_w}:{out_h}:flags=lanczos,"
              f"hue=s=0,eq=contrast=1.45:brightness=-0.04:gamma=0.92,"
              f"unsharp=5:5:0.5:5:5:0,vignette=angle=PI/3.6,noise=alls=10:allf=t,setsar=1,format=yuv420p{fade}")
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{s0:.3f}", "-t", f"{piece:.3f}", "-i", str(src),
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


def attach(clip: Path, edit: Path, out: Path, enc: list[str], track: Path | None = None,
           start: float = 0.0) -> bool:
    """Клип + эдит. Звук клипа обрывается на склейке, на эдите — бит с первой сильной доли."""
    track = track or _edit_track()
    cd = media.probe(clip)["duration"]
    ed = media.probe(edit)["duration"]
    has_a = media.probe(clip).get("audio")
    if track:
        music = (f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo,atrim={start:.3f}:{start + ed:.3f},"
                 f"asetpts=PTS-STARTPTS,afade=t=in:d=0.03,afade=t=out:st={max(0.0, ed - 0.9):.2f}:d=0.9,volume=0.9[m]")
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
