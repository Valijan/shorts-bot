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

from . import enc as encmod
from . import fx, media, reframe

log = logging.getLogger(__name__)

N_SHOTS = 3
BEATS_PER_SHOT = 3   # при ~92 BPM это ~2 с на план, как в референсе
EDIT_DIR = fx.MUSIC_DIR / "edit"
DEFAULT_MUSIC_URL = "https://youtu.be/AvXRRSVjtQ4"   # музыка из референса владельца
PIECE_MAX = 2.6

# Музыка референса (канал MoviqHub, названия треков из описаний его роликов) по настроению сцены.
# У него на каждый ролик один трек: тихо под сценой и в полный голос на эдите про героя.
REF_DIR = fx.MUSIC_DIR / "ref"
REF_TRACKS = {
    "ego": "SkyCan - Ego",                                            # Топ Ган
    "matadora": "MATADORA Extended",                                  # Волк с Уолл-стрит
    "enigma": "UMBASA - ENIGMA slowed reverb",                        # Джон Уик, Переводчик
    "pumpit": "Black Eyed Peas - Pump It",                            # Такси 3
    "beggin": "Maneskin - Beggin",                                    # Гонка
    "headlights": "Alan Walker Alok Headlights KIDDO slowed reverb",  # Тёмный рыцарь (грустное)
}
REF_BY_MOOD = {
    "action": ["enigma", "ego", "pumpit"],
    "tension": ["enigma", "matadora"],
    "drama": ["ego", "beggin"],
    "sad": ["headlights"],
    "calm": ["matadora", "pumpit"],
}


def _ref_file(key: str) -> Path:
    return REF_DIR / f"{key}.mp3"


def fetch_ref(key: str) -> Path | None:
    """Скачивает трек референса поиском на YouTube (один раз, дальше берётся с диска)."""
    f = _ref_file(key)
    if f.exists() and f.stat().st_size > 200_000:
        return f
    from yt_dlp import YoutubeDL
    from . import config as cfg
    REF_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REF_DIR / f"_{key}"
    tmp.mkdir(exist_ok=True)
    opts = {"format": "ba/b", "outtmpl": str(tmp / "src.%(ext)s"), "quiet": True, "no_warnings": True,
            "noplaylist": True, "match_filter": lambda i, *a, **k: None if (i.get("duration") or 0) <= 600
            else "слишком длинное — не песня"}
    if getattr(cfg, "YTDLP_COOKIES", "") and Path(cfg.YTDLP_COOKIES).exists():
        opts["cookiefile"] = cfg.YTDLP_COOKIES
    try:
        with YoutubeDL(opts) as y:
            y.download([f"ytsearch1:{REF_TRACKS[key]}"])
        src = next(iter(sorted(tmp.iterdir())), None)
        if not src:
            return None
        media.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100",
                   "-c:a", "libmp3lame", "-b:a", "256k", str(f)])
        return f
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def ref_track(mood: str) -> Path | None:
    """Трек референса под настроение сцены. Не скачался — None (дальше обычные папки музыки)."""
    keys = list(REF_BY_MOOD.get(mood) or REF_BY_MOOD["drama"])
    random.shuffle(keys)
    for k in keys:
        try:
            f = fetch_ref(k)
            if f:
                return f.resolve()
        except Exception as e:
            log.warning("ref track %s failed: %s", k, e)
    return None


def hot_start(track: Path, win: float = 20.0) -> float:
    """С какой секунды у песни самая «жирная» часть (дроп/припев) — громкость низких частот по окнам."""
    import numpy as np
    sr = 2000
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(track), "-ac", "1", "-ar", str(sr),
                        "-af", "lowpass=f=200", "-f", "f32le", "-"], capture_output=True)
    x = np.frombuffer(r.stdout, dtype=np.float32)
    n = int(len(x) / sr)
    if n < win + 10:
        return 0.0
    per = np.sqrt(np.add.reduceat(x * x, np.arange(0, n * sr, sr)) / sr)[:n]
    w = int(win)
    score = np.convolve(per, np.ones(w), mode="valid")       # сумма громкости за окно
    lim = max(1, len(score) - 1)
    sc = score[:lim]
    best = int(np.argmax(sc >= sc.max() * 0.97))   # самое раннее окно почти с максимумом = начало дропа
    return float(max(0, best - 1))   # на секунду раньше — чтобы склейка попала ровно в начало дропа


def plan_music(mood: str = "", track: Path | None = None) -> tuple[Path | None, float, float]:
    """Трек для эдита (тот же, что под сценой, или трек референса по настроению), откуда его играть
    (самая сильная часть песни, первая доля в ней) и длина плана (BEATS_PER_SHOT долей)."""
    track = track or ref_track(mood) or _edit_track()
    if not track:
        return None, 0.0, 2.0
    try:
        hot = hot_start(track) if track.parent.resolve() == REF_DIR.resolve() else 0.0
    except Exception:
        hot = 0.0
    try:
        first, beat = beat_info(track, hot)
        first += hot
    except Exception as e:
        log.warning("beat detect failed: %s", e)
        first, beat = hot, 60 / 92
    piece = beat * BEATS_PER_SHOT
    while piece < 1.4:
        piece += beat
    return track, first, min(piece, PIECE_MAX)


def _edit_track() -> Path | None:
    files = fx.mood_files("edit") if EDIT_DIR.is_dir() else []
    if not files:
        files = [f for m in ("tension", "action", "drama") for f in fx.mood_files(m)]
    return random.choice(files).resolve() if files else None


def beat_info(track: Path, start: float = 0.0) -> tuple[float, float]:
    """(первая сильная доля от start, длина доли в сек.) — по огибающей низких частот, без librosa."""
    import numpy as np
    sr = 11025
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-t", "30", "-i", str(track), "-ac", "1", "-ar", str(sr),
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
    """При старте бота: заранее качаем треки референса (MoviqHub), чтобы монтаж их не ждал."""
    for k in REF_TRACKS:
        try:
            fetch_ref(k)
        except Exception as e:
            log.warning("ref track %s: %s", k, e)
    try:
        if not fx.mood_files("edit") if EDIT_DIR.is_dir() else True:
            n = import_music()
            log.info("edit music: скачал %d треков в %s", n, EDIT_DIR)
    except Exception as e:
        log.warning("edit music import failed: %s", e)


SFACE_URL = ("https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
             "face_recognition_sface/face_recognition_sface_2021dec.onnx")
_sface = None


def _recognizer():
    """SFace — «отпечаток» лица, чтобы отличать одного актёра от другого. Модель качаем один раз (~38 МБ)."""
    global _sface
    if _sface is None:
        import cv2
        f = reframe.MODELS / "face_sface.onnx"
        try:
            if not f.exists() or f.stat().st_size < 1_000_000:
                import urllib.request
                urllib.request.urlretrieve(SFACE_URL, f)
            _sface = cv2.FaceRecognizerSF.create(str(f), "")
        except Exception as e:
            log.warning("sface недоступен (%s) — герой по самому крупному лицу", e)
            _sface = False
    return _sface


def find_hero(src: Path, a: float, b: float, work: Path) -> list[dict]:
    """Все появления героя в сцене: [{'t', 'x' (0..1), 'w' (доля ширины кадра)}].
    Герой = человек, который больше всех занимает экран (сумма площадей его лица по кадрам)."""
    import cv2
    import numpy as np
    proxy = work / "hero_proxy.mp4"
    media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src),
               "-an", "-vf", "scale=640:-2,fps=4", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
               str(proxy)])
    yunet, _, _ = reframe._detectors()
    rec = _recognizer()
    cap = cv2.VideoCapture(str(proxy))
    dets, k = [], 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        t = a + k / 4.0
        k += 1
        if not yunet:
            continue
        h, w = fr.shape[:2]
        yunet.setInputSize((w, h))
        _, faces = yunet.detect(fr)
        for f in faces if faces is not None else []:
            if f[14] < 0.7 or f[2] < w * 0.06:   # уверенность и не крошечное лицо
                continue
            feat = None
            if rec:
                try:
                    feat = rec.feature(rec.alignCrop(fr, f)).flatten()
                    feat = feat / (np.linalg.norm(feat) + 1e-9)
                except Exception:
                    feat = None
            dets.append({"t": t, "x": float((f[0] + f[2] / 2) / w), "w": float(f[2] / w), "feat": feat})
    cap.release()
    proxy.unlink(missing_ok=True)
    if not dets:
        return []
    if not rec or any(d["feat"] is None for d in dets):
        return [{k_: d[k_] for k_ in ("t", "x", "w")} for d in dets]
    # жадная кластеризация по сходству лиц (свой ≈ 0.75–0.85, чужой ≈ 0.3 — порог 0.5)
    clusters = []   # [centroid, [dets]]
    for d in sorted(dets, key=lambda d: -d["w"]):
        best, bs = None, 0.5
        for c in clusters:
            sim = float(np.dot(c[0], d["feat"]))
            if sim > bs:
                best, bs = c, sim
        if best is None:
            clusters.append([d["feat"].copy(), [d]])
        else:
            best[1].append(d)
            m = np.mean([x["feat"] for x in best[1]], axis=0)
            best[0] = m / (np.linalg.norm(m) + 1e-9)
    hero = max(clusters, key=lambda c: sum(x["w"] ** 2 for x in c[1]))
    log.info("hero: %d человек в сцене, у героя %d появлений", len(clusters), len(hero[1]))
    return [{k_: d[k_] for k_ in ("t", "x", "w")} for d in hero[1]]


def find_hero_shots(src: Path, a: float, b: float, cuts: list[float], work: Path,
                    piece: float = 2.0) -> list[tuple[float, float]]:
    """3 плана героя: самые крупные его появления, по одному на план (между склейками), по времени."""
    seen = find_hero(src, a, b, work)
    if not seen:
        return []
    shot_of = lambda t: sum(1 for c in cuts if c <= t)
    picked, used = [], set()
    for d in sorted(seen, key=lambda d: -d["w"]):
        t, sh = d["t"], shot_of(d["t"])
        if sh in used or any(abs(t - p[0]) < 2.5 for p in picked):
            continue
        nxt = min([c for c in cuts if c > t] or [b])
        prv = max([c for c in cuts if c <= t] or [a])
        if nxt - prv < piece + 0.1:   # план короче куска — склейка внутри, не берём
            continue
        s0 = max(prv + 0.05, min(t - piece / 2, nxt - piece - 0.05))
        picked.append((s0, d["x"]))
        used.add(sh)
        if len(picked) >= N_SHOTS:
            break
    if len(picked) < N_SHOTS:   # мало отдельных планов — добираем из длинных планов героя
        for d in sorted(seen, key=lambda d: -d["w"]):
            if len(picked) >= N_SHOTS:
                break
            if all(abs(d["t"] - p[0]) >= piece + 0.5 for p in picked):
                s0 = max(a, min(d["t"] - piece / 2, b - piece))
                picked.append((s0, d["x"]))
    return sorted(picked)


def _font() -> str:
    from . import config as cfg
    for f in ([Path(cfg.FONTS_DIR) / "Montserrat-Black.ttf"] if cfg.FONTS_DIR else []) + [
            Path("C:/Windows/Fonts/impact.ttf"), Path("C:/Windows/Fonts/arialbd.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]:
        if f.exists():
            return str(f).replace("\\", "/").replace(":", "\\:")
    return ""


def _label(text: str, piece: float, out_h: int) -> str:
    """Имя героя крупно внизу кадра — появляется на втором плане эдита."""
    font = _font()
    if not text or not font:
        return ""
    t = text.upper().replace("\\", "").replace("'", "’").replace(":", "\\:").replace("%", "")
    size = int(out_h * 0.075)
    return (f",drawtext=fontfile='{font}':text='{t}':fontcolor=white:fontsize={size}:"
            f"x=(w-text_w)/2:y=h*0.80:borderw={max(2, size // 14)}:bordercolor=black@0.85:"
            f"alpha='min(1,max(0,(t-0.15)/0.25))'")


def build(src: Path, info: dict, picks, out_w: int, out_h: int, work: Path, enc: list[str],
          piece: float = 2.0, hero: str = "") -> Path | None:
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
              f"hue=s=0,eq=contrast=1.3:brightness=0.03:gamma=1.12,"
              f"unsharp=5:5:0.5:5:5:0,vignette=angle=PI/5,noise=alls=9:allf=t,setsar=1,format=yuv420p"
              f"{_label(hero, piece, out_h) if k >= 1 else ''}{fade}")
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
                 f"asetpts=PTS-STARTPTS,loudnorm=I=-15:TP=-2:LRA=7,aformat=sample_rates=44100:channel_layouts=stereo,"
                 f"afade=t=in:d=0.03,afade=t=out:st={max(0.0, ed - 0.9):.2f}:d=0.9[m]")   # треки часто сведены в −8 LUFS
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
               "-map", "[v]", "-map", "[a]", *enc, *encmod.MID_A, "-movflags", "+faststart",
               out.name], cwd=out.parent)
    return True
