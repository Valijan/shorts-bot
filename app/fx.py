"""Эффекты монтажа: удар-зум, тряска, вспышка, звук удара, замедление; фоновая музыка."""
import random
from pathlib import Path

from . import enc
from . import config as cfg
from . import media as _media
from .media import H, W, run

MUSIC_DIR = (cfg.DATA_DIR / "music").resolve()
MUSIC_DIR.mkdir(parents=True, exist_ok=True)
for _m in ("drama", "tension", "sad", "action", "calm"):   # папки для музыки к кино
    (MUSIC_DIR / _m).mkdir(exist_ok=True)


def _bumps(times, width):
    if not times:
        return "0"
    return "+".join(f"exp(-pow((t-{t:.2f})/{width},2))" for t in times)


def punch(src: Path, out: Path, times: list[float], slowmo_at: float | None = None,
          has_audio: bool = True):
    """times — моменты (с) событий внутри клипа. Видео 1080x1920 уже с субтитрами."""
    times = sorted(times)[:6]
    cwd = src.parent
    z = f"(1+0.20*({_bumps(times, 0.16)}))"
    sh = f"({_bumps(times, 0.11)})"
    fl = f"({_bumps(times, 0.07)})"
    v = (f"[0:v]scale=w='trunc({W}*{z}/2)*2':h='trunc({H}*{z}/2)*2':eval=frame,"
         f"crop={W}:{H}:x='clip((iw-{W})/2+22*sin(t*95)*{sh},0,iw-{W})':"
         f"y='clip((ih-{H})/2+16*cos(t*80)*{sh},0,ih-{H})',"
         f"eq=brightness='0.22*{fl}':eval=frame,setsar=1[v]")
    graph = [v]
    amap = []
    if has_audio:
        booms = []
        for i, t in enumerate(times):
            booms.append(
                f"aevalsrc='0.9*sin(2*PI*t*(48+110*exp(-22*t)))*exp(-4.5*t)':d=0.9:s=44100,"
                f"aformat=channel_layouts=stereo,adelay={int(t * 1000)}|{int(t * 1000)}[b{i}]")
        graph += booms
        ins = "[0:a]" + "".join(f"[b{i}]" for i in range(len(times)))
        graph.append(f"{ins}amix=inputs={len(times) + 1}:duration=first:normalize=0,"
                     f"alimiter=limit=0.95[a]")
        amap = ["-map", "[a]"]
    (cwd / "fx.txt").write_text(";\n".join(graph))
    tmp = out if slowmo_at is None else cwd / "fx_tmp.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-filter_complex_script", "fx.txt",
         "-map", "[v]", *amap, *enc.MID,
          *enc.MID_A, "-movflags", "+faststart",
         tmp.name], cwd=cwd)
    if slowmo_at is not None:
        slowmo(tmp, out, slowmo_at, has_audio)
        tmp.unlink(missing_ok=True)


def slowmo(src: Path, out: Path, at: float, has_audio=True, length=0.7, factor=2.0):
    """Замедляет кусок [at-0.1, at+length] в factor раз."""
    a, b = max(0.0, at - 0.1), at + length
    cwd = src.parent
    g = (f"[0:v]split=3[v0][v1][v2];"
         f"[v0]trim=end={a},setpts=PTS-STARTPTS[p0];"
         f"[v1]trim=start={a}:end={b},setpts={factor}*(PTS-STARTPTS),fps={_media.FPS}[p1];"
         f"[v2]trim=start={b},setpts=PTS-STARTPTS[p2];")
    if has_audio:
        g += (f"[0:a]asplit=3[a0][a1][a2];"
              f"[a0]atrim=end={a},asetpts=PTS-STARTPTS[q0];"
              f"[a1]atrim=start={a}:end={b},asetpts=PTS-STARTPTS,atempo={1 / factor}[q1];"
              f"[a2]atrim=start={b},asetpts=PTS-STARTPTS[q2];"
              f"[p0][q0][p1][q1][p2][q2]concat=n=3:v=1:a=1[v][a]")
        maps = ["-map", "[v]", "-map", "[a]"]
    else:
        g += "[p0][p1][p2]concat=n=3:v=1:a=0[v]"
        maps = ["-map", "[v]"]
    (cwd / "slow.txt").write_text(g)
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-filter_complex_script", "slow.txt",
         *maps, *enc.MID, 
         *enc.MID_A, "-movflags", "+faststart", out.name], cwd=cwd)


def music_files() -> list[Path]:
    return sorted(p for p in MUSIC_DIR.iterdir() if p.suffix.lower() in
                  (".mp3", ".m4a", ".ogg", ".wav", ".aac", ".opus", ".flac"))


# Музыка для кино: data/music/<настроение>/ — бот берёт папку по настроению сцены.
MOODS = ("drama", "tension", "sad", "action", "calm")
AUDIO_EXT = (".mp3", ".m4a", ".ogg", ".wav", ".aac", ".opus", ".flac")


def mood_files(mood: str) -> list[Path]:
    d = MUSIC_DIR / mood
    return sorted(p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT) if d.is_dir() else []


def pick_mood_track(mood: str) -> Path | None:
    """Трек из папки настроения; папка пустая/настроение неизвестно — из любой непустой папки настроений."""
    files = mood_files(mood) if mood in MOODS else []
    if not files:
        files = [f for m in MOODS for f in mood_files(m)]
    return random.choice(files).resolve() if files else None


def add_mood_music(src: Path, out: Path, mood: str, has_audio=True, volume=0.16,
                   track: Path | None = None) -> bool:
    """Тихая музыка под сцену фильма: приглушается под речью, плавно входит и уходит. Нет треков — False."""
    track = track or pick_mood_track(mood)
    if not track:
        return False
    from .media import probe
    dur = probe(src)["duration"]
    fade = f"afade=t=in:d=1.5,afade=t=out:st={max(0.0, dur - 1.5):.2f}:d=1.5"
    if has_audio:
        g = (f"[1:a]aformat=channel_layouts=stereo:sample_rates=44100,volume={volume},{fade}[m];"
             f"[0:a]aformat=channel_layouts=stereo:sample_rates=44100,asplit=2[k][o];"
             f"[m][k]sidechaincompress=threshold=0.015:ratio=12:attack=20:release=500[d];"
             f"[o][d]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        g = f"[1:a]aformat=channel_layouts=stereo,volume={volume * 2},{fade}[a]"
    cwd = src.parent
    (cwd / "mus.txt").write_text(g)
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-stream_loop", "-1", "-i", str(track),
         "-filter_complex_script", "mus.txt", "-map", "0:v", "-map", "[a]", "-t", f"{dur:.2f}",
         "-c:v", "copy", *enc.MID_A, "-movflags", "+faststart", out.name], cwd=cwd)
    return True


def any_music() -> list[Path]:
    """Фоновая музыка: свои треки из data/music; если их нет — из папок эдита и настроений."""
    files = music_files()
    if not files:
        files = [p for sub in ("edit", *MOODS) for p in mood_files(sub)]
    return files


def add_music(src: Path, out: Path, has_audio=True, volume=0.22) -> bool:
    files = any_music()
    if not files:
        return False
    track = random.choice(files).resolve()
    cwd = src.parent
    if has_audio:  # музыка приглушается, когда говорит стример
        g = (f"[1:a]volume={volume},aformat=channel_layouts=stereo[m];"
             f"[0:a]asplit=2[k][o];"
             f"[m][k]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=350[d];"
             f"[o][d]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        g = f"[1:a]volume={volume * 2}[a]"
    (cwd / "mus.txt").write_text(g)
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-stream_loop", "-1", "-i", str(track),
         "-filter_complex_script", "mus.txt", "-map", "0:v", "-map", "[a]", "-shortest",
         "-c:v", "copy", *enc.MID_A, "-movflags", "+faststart", out.name],
        cwd=cwd)
    return True
