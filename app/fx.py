"""Эффекты монтажа: удар-зум, тряска, вспышка, звук удара, замедление; фоновая музыка."""
import logging
import math
import random
import re
import subprocess
from pathlib import Path

from . import enc
from . import config as cfg
from . import media as _media
from .media import H, W, run

log = logging.getLogger(__name__)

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


def push_expr(spans, start_zoom: float = 0.0, amt: float = 0.08, start_len: float = 1.8) -> str:
    """Масштаб кадра во времени для плавного наезда: 1 + крупный план на старте + «горбы» на spans
    (подъём 0,5 с, удержание, спад 0,4 с). Не больше 1 + max(start_zoom, amt)."""
    terms = []
    if start_zoom:
        hold = min(0.6, start_len / 3)
        terms.append(f"{start_zoom:.3f}*clip(({start_len:.2f}-t)/{start_len - hold:.2f},0,1)")
    for a, b in spans:
        terms.append(f"{amt:.3f}*clip(min((t-{a:.2f})/0.5,({b + 0.4:.2f}-t)/0.4),0,1)")
    if not terms:
        return "1"
    top = 1 + max(start_zoom, amt)
    return f"min({top:.3f},1+" + "+".join(terms) + ")"


def push_in(src: Path, out: Path, spans, start_zoom: float = 0.0, amt: float = 0.08):
    """Плавный наезд (без тряски и вспышек) на сыром куске фильма — до кадрирования и субтитров.
    Звук не трогаем."""
    from .media import probe
    pi = probe(src)
    w, h = pi["w"] // 2 * 2, pi["h"] // 2 * 2
    z = push_expr(spans, start_zoom, amt)
    if z == "1":
        return False
    cwd = src.parent
    (cwd / "push.txt").write_text(
        f"[0:v]scale=w='trunc({w}*{z}/2)*2':h='trunc({h}*{z}/2)*2':eval=frame,"
        f"crop={w}:{h}:(iw-{w})/2:(ih-{h})/2,setsar=1[v]")
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-filter_complex_script", "push.txt",
         "-map", "[v]", "-map", "0:a?", *enc.MID, "-c:a", "copy", "-movflags", "+faststart", out.name], cwd=cwd)
    return True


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


# Громкость музыки — в LUFS через loudnorm, а не «volume=0.2»: треки сведены по-разному
# (фонк бывает на 10 дБ громче спокойной музыки), и одинаковый множитель давал то шёпот, то «музыка глушит голос».
MUSIC_LUFS = -28.0         # под речью/игрой: на ~14 дБ тише обычного клипа (около -14 LUFS)
MUSIC_LUFS_MOVIE = -31.0   # под диалогом фильма — ещё тише (если громкость речи не измерить)
# Фильм: громкость музыки считаем от громкости речи самого клипа, а не абсолютной — у фильмов речь бывает
# и −20, и −35 LUFS, и с «−31 для всех» музыка у тихих фильмов выходила громче разговора.
MOVIE_BED_BELOW = 13.5     # тихий бит под сценой — на 12–15 дБ тише речи клипа (OpenSpec edit-quality)
MOVIE_DUCK = 0.5           # во время реплик музыка ещё на 6 дБ ниже (плюс компрессор): ~25 дБ под голосом
MOVIE_DUCK_RAMP = 0.2      # вход/выход приглушения, с
MUSIC_LUFS_SOLO = -17.0    # у клипа нет своего звука — музыка и есть звук
_DUR: dict[str, float] = {}


def track_duration(p: Path) -> float:
    k = str(p)
    if k not in _DUR:
        try:
            _DUR[k] = float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                 "-of", "csv=p=0", k]).strip() or 0)
        except Exception:
            _DUR[k] = 0.0
    return _DUR[k]


def pick_track(files: list[Path], need: float) -> Path | None:
    """Случайный трек, которого хватает на весь клип (без «перезапуска» музыки посередине)."""
    if not files:
        return None
    long_enough = [f for f in files if track_duration(f) >= need + 2]
    return random.choice(long_enough or files).resolve()


SWELL_GAIN = 2.2   # кульминация фильма: музыка на ~7 дБ громче (у рефов владельца +7–8 дБ)


def _swell_expr(swell, gain: float = SWELL_GAIN, ramp: float = 0.6) -> str:
    """Громкость музыки по времени: 1 везде, gain в кульминации, с плавным входом и выходом за ramp с."""
    parts = [f"clip((t-{a - ramp:.2f})/{ramp},0,1)*clip(({b + ramp:.2f}-t)/{ramp},0,1)" for a, b in swell if b > a]
    if not parts:
        return ""
    return f"1+{gain - 1:.2f}*min(1," + "+".join(parts) + ")"


def _ramps(spans, ramp: float) -> str:
    """0..1 по времени: 1 внутри кусков spans, плавно (за ramp с) по краям. Пусто — ''."""
    parts = [f"clip((t-{a - ramp:.2f})/{ramp},0,1)*clip(({b + ramp:.2f}-t)/{ramp},0,1)" for a, b in spans if b > a]
    return "min(1," + "+".join(parts) + ")" if parts else ""


def merge_spans(spans, gap: float = 0.5) -> list[tuple[float, float]]:
    out = []
    for a, b in sorted(spans):
        if out and a - out[-1][1] <= gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        elif b > a:
            out.append((a, b))
    return out


def speech_lufs(src: Path) -> float | None:
    """Громкость речи клипа (ebur128 отбрасывает тишину и паузы). None — не измерить."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src), "-vn", "-af", "ebur128", "-f", "null",
                            "-"], capture_output=True, text=True, timeout=_media.FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    m = re.findall(r"I:\s*(-?[\d.]+) LUFS", r.stderr)
    try:
        v = float(m[-1]) if m else None
    except ValueError:
        return None
    return v if v is not None and v > -60 else None


def music_graph(dur: float, has_audio: bool, lufs: float, quiet: list[tuple[float, float]] = (),
                start: float = 0.0, swell: list[tuple[float, float]] = (),
                speech: list[tuple[float, float]] = ()) -> str:
    """Граф ffmpeg: [0:a] — звук клипа, [1:a] — трек → [a].

    - тишину в начале трека срезаем (иначе музыка «вступала» на середине клипа);
    - громкость трека выравниваем loudnorm до lufs;
    - start — секунда клипа, с которой музыка входит (после тизера), quiet — куски, где она почти молчит
      (килы, тизер), чтобы не забивала самое важное;
    - под голосом/звуком игры музыка уходит вниз сильнее и не «качает» между словами;
    - swell — кульминация фильма: там музыка громче, но только между репликами;
    - speech — куски с репликами (по словам субтитров): там музыка уходит ещё на MOVIE_DUCK вниз,
      плавно — не полагаемся только на компрессор, который у тихой киноречи почти не срабатывал.
    """
    dips = [(max(0.0, a), b) for a, b in quiet if b > a]
    if start > 0:
        dips.append((0.0, start))
    vol = "1" if not dips else "if(" + "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in dips) + ",0.18,1)"
    fin = min(0.8, max(0.1, (dur - start) / 4))
    m = (f"[1:a]aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100,"
         f"silenceremove=start_periods=1:start_threshold=-45dB,asetpts=PTS-STARTPTS,"
         f"loudnorm=I={lufs:.1f}:TP=-3:LRA=7,aresample=44100,"
         f"adelay={int(start * 1000)}|{int(start * 1000)},"
         f"volume='{vol}':eval=frame,"
         f"afade=t=in:st={start:.2f}:d={fin:.2f},afade=t=out:st={max(start, dur - 1.5):.2f}:d=1.5")
    up = _swell_expr(swell)
    if speech and has_audio:
        P = _ramps(merge_spans(speech), MOVIE_DUCK_RAMP)
        S = _ramps(swell, 0.6)
        # громкость = (подъём кульминации, но не под репликой) × (приглушение под репликой)
        boost = f"(1+{SWELL_GAIN - 1:.2f}*{S}*(1-{P}))" if S else "1"
        up = f"{boost}*(1-{1 - MOVIE_DUCK:.2f}*{P})"
    if not has_audio:
        return m + (f",volume='{up}':eval=frame[a]" if up else "[a]")
    return (m + "[m];"
            "[0:a]aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100,asplit=2[k][o];"
            "[m][k]sidechaincompress=threshold=0.01:ratio=20:attack=10:release=700"
            + (f",volume='{up}':eval=frame" if up else "") + "[d];"
            "[o][d]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")


def mix_music(src: Path, out: Path, track: Path, has_audio=True, lufs=MUSIC_LUFS,
              quiet: list[tuple[float, float]] = (), start: float = 0.0,
              swell: list[tuple[float, float]] = (), speech: list[tuple[float, float]] = ()) -> bool:
    from .media import probe
    dur = probe(src)["duration"]
    if dur - start < 3:
        return False
    cwd = src.parent
    (cwd / "mus.txt").write_text(music_graph(dur, has_audio, lufs, quiet, start, swell, speech))
    run(["ffmpeg", "-y", "-v", "error", "-i", src.name, "-stream_loop", "-1", "-i", str(track),
         "-filter_complex_script", "mus.txt", "-map", "0:v", "-map", "[a]", "-t", f"{dur:.3f}",
         "-c:v", "copy", *enc.MID_A, "-movflags", "+faststart", out.name], cwd=cwd)
    return True


def add_mood_music(src: Path, out: Path, mood: str, has_audio=True, track: Path | None = None,
                   swell: list[tuple[float, float]] = (), speech: list[tuple[float, float]] = ()) -> bool:
    """Тихая музыка под сцену фильма: приглушается под речью, плавно входит и уходит. Нет треков — False."""
    track = track or pick_mood_track(mood)
    if not track:
        return False
    lufs = MUSIC_LUFS_MOVIE if has_audio else MUSIC_LUFS_SOLO
    if has_audio:   # фон — на MOVIE_BED_BELOW тише речи этого клипа
        sp = speech_lufs(src)
        if sp is not None:
            lufs = max(-45.0, min(-24.0, sp - MOVIE_BED_BELOW))
        log.info("кино-музыка: речь %s LUFS → фон %.1f LUFS, под репликами ещё %.0f дБ", sp, lufs,
                 20 * math.log10(MOVIE_DUCK))
    return mix_music(src, out, track, has_audio, lufs, swell=swell, speech=speech)


def any_music() -> list[Path]:
    """Фоновая музыка: свои треки из data/music; если их нет — допущенные из папок эдита и настроений."""
    files = music_files()
    if not files:
        from . import outro
        files = [p for sub in ("edit", *MOODS) for p in mood_files(sub) if outro.allowed(p)]
    return files


def add_music(src: Path, out: Path, has_audio=True, quiet: list[tuple[float, float]] = (),
              start: float = 0.0) -> bool:
    """Фоновая музыка к клипу: громкость по LUFS, тише на килах, после тизера, под голосом уходит вниз."""
    from .media import probe
    track = pick_track(any_music(), probe(src)["duration"] - start)
    if not track:
        return False
    return mix_music(src, out, track, has_audio, MUSIC_LUFS if has_audio else MUSIC_LUFS_SOLO, quiet, start)
