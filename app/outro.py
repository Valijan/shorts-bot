"""Эдит про героя сцены в конце клипа. Стиль по референсу владельца: 3 плана героя по ~2 с,
склейки точно в долю бита, чёрно-белая картинка с высоким контрастом, виньетка, плёночное зерно,
без замедления и зума. Оригинальный звук обрывается — вступает хип-хоп/трэп-бит, в конце затемнение.

Герой = персонаж с самыми крупными планами лица в сцене (чаще всего это и есть главный в этом
фрагменте). Ищем лица по уменьшенной копии сцены тем же детектором, что и для кадрирования.
Музыка: треки без авторских прав из CREDITS.txt и известные, на которые YouTube ответил «чисто» (allowed).
"""
import hashlib
import html
import logging
import random
import re
import subprocess
import time
from pathlib import Path

from . import enc as encmod
from . import config as cfg
from . import delogo, fx, media, reframe, store

log = logging.getLogger(__name__)

N_SHOTS = 3
BEATS_PER_SHOT = 3   # при ~92 BPM это ~2 с на план, как в референсе
EDIT_DIR = fx.MUSIC_DIR / "edit"
DEFAULT_MUSIC_URL = "https://youtu.be/AvXRRSVjtQ4"   # музыка из референса владельца
EDIT_MAX = 6.0       # весь эдит, секунд: он точка в конце сцены, а не второй ролик

# Музыка референса (канал MoviqHub, названия треков из описаний его роликов) по настроению сцены.
# У него на каждый ролик один трек: тихо под сценой и в полный голос на эдите про героя.
REF_DIR = fx.MUSIC_DIR / "ref"
# громкость музыки эдита. Треки-референсы сведены очень громко (Matadora −4.9 LUFS, пик в 0 дБ):
# при −15 эдит выходил на 3 дБ громче диалога сцены и после общего выравнивания клипа «орал».
# −17 — эдит на уровне сцены.
EDIT_LUFS = -17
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


# ---------- допуск музыки ----------
# Свободные — только треки, записанные в data/music/CREDITS.txt. Любой другой (референсы, /editmusic) — известный:
# звучит в эдите, только пока YouTube недавно ответил «чисто».
CREDITS = fx.MUSIC_DIR / "CREDITS.txt"
RIGHTS = cfg.DATA_DIR / "music-rights.json"   # {"tracks": {отпечаток: {state, why, t, try, name}}, "day": "…"}
CLEAN_DAYS = 30
_IDS: dict = {}


def track_id(track: Path) -> str:
    """Отпечаток файла: переименование и копия допуск не сбрасывают и не дают."""
    s = track.stat()
    k = (str(track), s.st_mtime_ns, s.st_size)
    if k not in _IDS:
        _IDS[k] = hashlib.sha1(track.read_bytes()).hexdigest()[:16]
    return _IDS[k]


def free_tracks() -> set[Path]:
    try:
        lines = CREDITS.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return set()
    out = set()
    for ln in lines:
        m = re.match(r"\s*([\w./ -]+?\.(?:mp3|m4a|ogg|wav|aac|opus|flac))\s*\(Pixabay ID \d+\)", ln, re.I)
        if m:
            f = (fx.MUSIC_DIR / m[1]).resolve()
            if f.is_relative_to(fx.MUSIC_DIR.resolve()):
                out.add(f)
    return out


def is_free(track: Path) -> bool:
    return track.resolve() in free_tracks()


def _rights() -> dict:
    return store.read_json(RIGHTS, {}) or {}


def allowed(track: Path) -> bool:
    """Единственная проверка, можно ли треку звучать в эдите."""
    if not track.is_file():
        return False
    if is_free(track):
        return True
    r = (_rights().get("tracks") or {}).get(track_id(track)) or {}
    return r.get("state") == "clean" and time.time() - float(r.get("t") or 0) < CLEAN_DAYS * 86400


def _note(tid: str, **kw):
    def put(d):
        d = d or {}
        d["tracks"] = {**(d.get("tracks") or {}), tid: {**((d.get("tracks") or {}).get(tid) or {}), **kw}}
        return d
    store.update_json(RIGHTS, put, {}, ensure_ascii=False)


def set_rights(track: Path | str, state: str, why: str = ""):
    """Ответ о треке: clean — можно 30 дней, claim/block — больше не берём. track — файл или его отпечаток."""
    kw = {"name": track.stem} if isinstance(track, Path) else {}
    _note(track_id(track) if isinstance(track, Path) else track, state=state, why=why, t=time.time(), **kw)


def note_try(track: Path, day: str):
    _note(track_id(track), **{"try": time.time(), "name": track.stem})
    store.update_json(RIGHTS, lambda d: {**(d or {}), "day": day}, {}, ensure_ascii=False)


def last_try_day() -> str:
    return _rights().get("day", "")


def known_tracks() -> list[Path]:
    """Известные треки: сначала шесть референсов, потом нарезка /editmusic."""
    refs = [f for k in REF_TRACKS if (f := _ref_file(k)).is_file()]
    return refs + [f for f in fx.mood_files("edit") if not is_free(f)]


def next_to_check() -> Path | None:
    """Кого проверять: без ответа или с устаревшим «чисто»; кого давно не пробовали — раньше."""
    got = _rights().get("tracks") or {}

    def rec(f):
        return got.get(track_id(f)) or {}
    todo = [f for f in known_tracks() if rec(f).get("state") not in ("claim", "block") and not allowed(f)]
    return min(todo, key=lambda f: float(rec(f).get("try") or 0), default=None)


def music_text() -> str:
    """Состояние музыки эдита для владельца."""
    got = _rights().get("tracks") or {}
    known = [(f, got.get(track_id(f)) or {}) for f in known_tracks()]
    ok = [f.stem for f, _ in known if allowed(f)]
    bad = [f"{f.stem} — {r.get('why') or 'чужой контент'}" for f, r in known if r.get("state") in ("claim", "block")]
    wait = len(known) - len(ok) - len(bad)
    lines = [f"🎵 <b>Музыка эдита</b>\nБез авторских прав: {sum(f.is_file() for f in free_tracks())}"]
    if ok:
        lines.append("Известные, YouTube ответил «чисто»: " + html.escape(", ".join(ok)))
    if bad:
        lines.append("Не беру:\n" + "\n".join(f"• {html.escape(x)}" for x in bad))
    if wait:
        lines.append(f"Ждут проверки: {wait}. Проверяю по одному в день, до ответа в эдит не беру.")
    return "\n".join(lines)


def track_video(track: Path, dst: Path):
    """Ролик для проверки трека: одноцветный фон и та часть песни, что звучит в эдите (с запасом до 30 с)."""
    _, start, _ = _timing(track)
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202830:s=720x1280:r=25",
               "-ss", f"{start:.2f}", "-t", "30", "-i", str(track), "-map", "0:v", "-map", "1:a", "-shortest",
               "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(dst)])


USED = cfg.DATA_DIR / "music_used.json"   # имена последних треков эдита, новые в конце
NO_REPEAT = 10                            # трек не повторяется чаще раза в столько роликов


def recent() -> list:
    return list(store.read_json(USED, []) or [])[-NO_REPEAT:]


def remember(track: Path):
    store.update_json(USED, lambda v: (list(v or []) + [track.name])[-NO_REPEAT * 3:], [])


def by_freshness(names: list) -> list:
    """Сначала треки, которых не было в последних роликах; среди звучавших — давние раньше свежих."""
    rec = recent()
    random.shuffle(names)
    return sorted(names, key=lambda n: (rec.index(n) + 1) if n in rec else 0)


def edit_track(mood: str = "") -> Path | None:
    """Допущенный трек под настроение сцены: свободные и проверенные известные вместе, давно не звучавшие — раньше.
    Допущенных нет — None: эдит идёт без добавленной музыки."""
    near = [_ref_file(k) for k in REF_BY_MOOD.get(mood) or REF_BY_MOOD["drama"]] + fx.mood_files(mood or "drama")
    rest = fx.mood_files("edit") + [f for m in ("tension", "action", "drama") for f in fx.mood_files(m)]
    for files in (near, rest):
        ok = {f.name: f for f in files if allowed(f)}
        if ok:
            return ok[by_freshness(list(ok))[0]].resolve()
    return None


def hot_start(track: Path, win: float = 20.0) -> float:
    """С какой секунды у песни самая «жирная» часть (дроп/припев) — громкость низких частот по окнам."""
    import numpy as np
    sr = 2000
    r = media.quiet(["ffmpeg", "-v", "error", "-i", str(track), "-ac", "1", "-ar", str(sr),
                     "-af", "lowpass=f=200", "-f", "f32le", "-"])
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
    """Трек для эдита (тот же, что под сценой, или допущенный по настроению), откуда его играть
    (самая сильная часть песни, первая доля в ней) и длина плана (BEATS_PER_SHOT долей)."""
    track = track if track and allowed(track) else edit_track(mood)
    if not track:
        return None, 0.0, 2.0
    try:
        remember(track)
    except Exception as e:
        log.warning("история треков: %s", e)
    return _timing(track)


def _timing(track: Path) -> tuple[Path, float, float]:
    try:   # у нарезки /editmusic куски по 40 с и так из середины песни
        hot = 0.0 if track.parent.resolve() == EDIT_DIR.resolve() else hot_start(track)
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
    while piece * N_SHOTS > EDIT_MAX and piece - beat > 1.0:   # на долю короче, но всё ещё в ритм
        piece -= beat
    return track, first, min(piece, EDIT_MAX / N_SHOTS)


def beat_info(track: Path, start: float = 0.0) -> tuple[float, float]:
    """(первая сильная доля от start, длина доли в сек.) — по огибающей низких частот, без librosa."""
    import numpy as np
    sr = 11025
    r = media.quiet(["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-t", "30", "-i", str(track), "-ac", "1", "-ar", str(sr),
                     "-af", "lowpass=f=180", "-f", "f32le", "-"])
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
    r = media.quiet(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], text=True)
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
    import shutil
    vid = url.rstrip("/").split("/")[-1].split("=")[-1][:11]
    try:   # временная папка убирается и при ошибке скачивания
        with YoutubeDL(opts) as y:
            y.download([url])
        src = next(iter(sorted(tmp.iterdir())), None)
        if not src:
            return 0
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", "3", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100",
                   "-c:a", "libmp3lame", "-b:a", "192k", "-f", "segment", "-segment_time", str(chunk),
                   str(EDIT_DIR / f"{vid}_%02d.mp3")])
    finally:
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
# контрольная сумма модели (как в git-lfs указателе opencv_zoo): подменённый или битый файл не загружаем
SFACE_SHA256 = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
_sface = None


def _sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fetch_sface(f: Path, url: str = SFACE_URL, sha: str = SFACE_SHA256):
    """Модель на месте и с верной суммой; иначе качаем во временный файл, сверяем и только потом кладём."""
    if f.exists() and _sha256(f) == sha:
        return
    import shutil
    import urllib.request
    tmp = f.with_name(f.name + ".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as out:
            shutil.copyfileobj(r, out)
        if _sha256(tmp) != sha:
            raise RuntimeError("контрольная сумма модели SFace не совпала — файл не используем")
        tmp.replace(f)
    finally:
        tmp.unlink(missing_ok=True)   # оборванная или подменённая загрузка не остаётся на диске


def _recognizer():
    """SFace — «отпечаток» лица, чтобы отличать одного актёра от другого. Модель качаем один раз (~38 МБ)."""
    global _sface
    if _sface is None:
        import cv2
        f = reframe.MODELS / "face_sface.onnx"
        try:
            _fetch_sface(f)
            _sface = cv2.FaceRecognizerSF.create(str(f), "")
        except Exception as e:
            log.warning("sface недоступен (%s) — герой по самому крупному лицу", e)
            _sface = False
    return _sface


def _faces_in(frame, yunet, rec):
    """Лица на кадре: [{'x','y','w','h' (доли кадра), 'feat'}]."""
    import numpy as np
    h, w = frame.shape[:2]
    yunet.setInputSize((w, h))
    _, faces = yunet.detect(frame)
    out = []
    for f in faces if faces is not None else []:
        if f[14] < 0.7 or f[2] < w * 0.06:   # уверенность и не крошечное лицо
            continue
        feat = None
        if rec:
            try:
                feat = rec.feature(rec.alignCrop(frame, f)).flatten()
                feat = feat / (np.linalg.norm(feat) + 1e-9)
            except Exception:
                feat = None
        out.append({"x": float((f[0] + f[2] / 2) / w), "y": float((f[1] + f[3] / 2) / h),
                    "w": float(f[2] / w), "h": float(f[3] / h), "feat": feat})
    return out


def _frames(cmd, w, h):
    """Читает сырые кадры BGR из ffmpeg по одному."""
    import numpy as np
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size = w * h * 3
    guard = media.StallGuard(proc)
    try:
        while True:
            guard.alive()
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            yield np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
    finally:
        proc.stdout.close()
        proc.wait()


def _scene_faces(src: Path, a: float, b: float, info: dict) -> list[dict]:
    """Лица в самой сцене, 4 кадра в секунду."""
    yunet, _, _ = reframe._detectors()
    if not yunet:
        return []
    rec = _recognizer()
    W = 640
    H = int(info["h"] * W / info["w"]) // 2 * 2
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src), "-an",
           "-vf", f"fps=4,scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    out = []
    for k, fr in enumerate(_frames(cmd, W, H)):
        for f in _faces_in(fr, yunet, rec):
            out.append({**f, "t": a + k / 4.0})
    return out


def film_faces(src: Path, info: dict, cache: dict, progress=None) -> list[dict]:
    """Лица по ВСЕМУ фильму — по ключевым кадрам (декодер их отдаёт почти даром, это быстро даже
    на 2-часовом фильме). Считаем один раз на задачу и держим в cache."""
    if "film_faces" in cache:
        return cache["film_faces"]
    yunet, _, _ = reframe._detectors()
    if not yunet:
        cache["film_faces"] = []
        return []
    rec = _recognizer()
    W = 640
    H = int(info["h"] * W / info["w"]) // 2 * 2
    log_f = Path(str(src) + ".kf.log")
    import numpy as np
    out, frames = [], []
    # «-fps_mode» — современный флаг (ffmpeg ≥5.1); в новых сборках старого «-vsync» нет вовсе
    for sync in (["-fps_mode", "passthrough"], ["-vsync", "passthrough"]):
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-skip_frame", "nokey", "-i", str(src), "-an",
               *sync, "-vf", f"showinfo,scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        out, frames = [], []
        with open(log_f, "w", encoding="utf-8", errors="ignore") as lf:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=lf)
            size = W * H * 3
            guard = media.StallGuard(proc)
            try:
                while True:
                    guard.alive()
                    buf = proc.stdout.read(size)
                    if len(buf) < size:
                        break
                    frames.append(len(frames))
                    if progress and len(frames) % 100 == 0:   # заодно даёт отменить долгий поиск по сезону
                        progress(len(frames))
                    fr = np.frombuffer(buf, dtype=np.uint8).reshape(H, W, 3)
                    if len(frames) <= 6000 or len(frames) % 2 == 0:   # очень частые ключевые кадры — через один
                        out.append((len(frames) - 1, _faces_in(fr, yunet, rec)))
                proc.wait()
            except BaseException:   # не оставляем ffmpeg и лог рядом с исходником
                proc.kill()
                proc.wait()
                lf.close()
                log_f.unlink(missing_ok=True)
                raise
        if frames:
            break
        err = log_f.read_text(encoding="utf-8", errors="ignore").strip().splitlines()[-3:]
        log.warning("film faces: ffmpeg не отдал кадры (%s): %s", sync[0], " | ".join(err))
    times = [float(m) for m in re.findall(r"pts_time:\s*([\d.]+)", log_f.read_text(encoding="utf-8", errors="ignore"))]
    log_f.unlink(missing_ok=True)
    r0 = media.quiet(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", str(src)], text=True)
    try:   # у mkv/ts время может начинаться не с нуля, а -ss считает от начала файла
        t0 = float(r0.stdout.strip() or 0)
    except ValueError:
        t0 = 0.0
    times = [t - t0 for t in times]
    res = []
    for k, faces in out:
        if k < len(times):
            res.extend({**f, "t": times[k]} for f in faces)
    out = res
    log.info("film faces: %d ключевых кадров, %d лиц", len(frames), len(out))
    if frames:   # пустой результат не запоминаем — в следующей сцене попробуем снова
        cache["film_faces"] = out
    return out


def _cluster(dets, thr=0.5):
    """Жадная кластеризация лиц по сходству (свой ≈ 0.75–0.85, чужой ≈ 0.3)."""
    import numpy as np
    clusters = []
    for d in sorted(dets, key=lambda d: -d["w"]):
        best, bs = None, thr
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
    return clusters


def find_hero_shots(src: Path, a: float, b: float, cuts: list[float], work: Path, piece: float = 2.0,
                    info: dict | None = None, cache: dict | None = None, n: int = N_SHOTS, rank: int = 0,
                    avoid: list[float] = ()) -> list[tuple]:
    """3 плана героя сцены. Герой = кто больше всех занимает экран в этой сцене. Сами планы ищем
    по всему фильму (его лучшие крупные моменты), а не только внутри нарезанного куска.
    Возвращает [(старт, x, y центра лица 0..1)] по времени.
    rank=1 — второй по заметности персонаж сцены (напарник/противник героя); avoid — моменты, которые
    уже взяты (рядом с ними не берём)."""
    import numpy as np
    info = info or media.probe(src)
    cache = cache if cache is not None else {}
    key = ("scene_faces", round(a, 2), round(b, 2))
    if key not in cache:
        cache[key] = _scene_faces(src, a, b, info)
    scene = cache[key]
    if not scene:
        return []
    if not _recognizer() or any(d["feat"] is None for d in scene):
        if rank:
            return []   # без распознавания лиц не отличить напарника от героя
        hero, cand = None, scene   # без распознавания — просто самые крупные лица сцены
    else:
        clusters = sorted(_cluster(scene), key=lambda c: -sum(x["w"] ** 2 for x in c[1]))
        if cache.get("hero_feat") is not None:   # владелец выбрал героя сезона — эдит про него
            clusters.sort(key=lambda c: float(np.dot(c[0], np.asarray(cache["hero_feat"]))) <= 0.5)
        if rank >= len(clusters):
            return []
        hero = clusters[rank]
        cand = list(hero[1])
        try:
            for d in film_faces(src, info, cache):
                if d["feat"] is not None and float(np.dot(hero[0], d["feat"])) > 0.55:
                    cand.append(d)
        except Exception as e:
            log.warning("film faces failed: %s", e)
        log.info("hero: %d человек в сцене; у героя %d появлений в сцене и %d во всём фильме",
                 len(clusters), len(hero[1]), len(cand) - len(hero[1]))
    if rank == 0:
        best = max(hero[1] if hero else scene, key=lambda d: d["w"])   # кадр для обложки — из самой сцены
        cache.setdefault("cover", {})[(round(a, 2), round(b, 2))] = (best["t"], best["x"], best.get("y", 0.4))
    shot_of = lambda t: sum(1 for c in cuts if c <= t)
    dur = info.get("duration") or b

    def place(t):
        nxt = min([c for c in cuts if c > t] or [dur])
        prv = max([c for c in cuts if c <= t] or [0.0])
        if nxt - prv < piece + 0.1:   # план короче куска — внутри будет склейка
            return None
        return max(prv + 0.05, min(t - piece / 2, nxt - piece - 0.05))

    def is_hero_at(t):
        """Контроль: в середине будущего плана действительно лицо героя."""
        if hero is None:
            return True
        W = 640
        H = int(info["h"] * W / info["w"]) // 2 * 2
        cmd = ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1",
               "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        yunet, _, _ = reframe._detectors()
        for fr in _frames(cmd, W, H):
            return any(f["feat"] is not None and float(np.dot(hero[0], f["feat"])) > 0.5
                       for f in _faces_in(fr, yunet, _recognizer()))
        return False

    def cut_inside(t):
        """В тёмных сценах разбор фильма склейку пропускает — смотрим сам план по кадрам."""
        try:
            return bool(media.cut_points(src, t, piece + 0.05))
        except Exception as e:
            log.warning("склейка внутри плана: %s", e)
            return False

    picked, used, checks, hidden = [], set(), 0, 0
    # крупнее лицо — лучше; моменты из других мест фильма чуть в приоритете (разнообразие)
    for d in sorted(cand, key=lambda d: -(d["w"] * (1.15 if not (a <= d["t"] <= b) else 1.0))):
        sh = shot_of(d["t"])
        if sh in used or any(abs(d["t"] - p[0]) < 6 for p in picked) or any(abs(d["t"] - t) < 6 for t in avoid):
            continue
        if any(abs(d["t"] - c) < 0.3 for c in cuts):   # кадр на склейке — неясно, чей он
            continue
        s0 = place(d["t"])
        if s0 is None:
            continue
        if hidden < 12 and cut_inside(s0):
            hidden += 1
            continue
        if checks < 12:
            checks += 1
            if not is_hero_at(s0 + piece / 2):
                continue
        picked.append((s0, d["x"], d.get("y", 0.4)))
        used.add(sh)
        if len(picked) >= n:
            break
    return sorted(picked)


def _font() -> str:
    from . import config as cfg
    for f in ([Path(cfg.FONTS_DIR) / "Montserrat-Black.ttf"] if cfg.FONTS_DIR else []) + [
            Path("C:/Windows/Fonts/impact.ttf"), Path("C:/Windows/Fonts/arialbd.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]:
        if f.exists():
            return str(f).replace("\\", "/").replace(":", "\\:")
    return ""


def picture_area(info: dict, letterbox) -> tuple[int, int, int, int]:
    """Картинка без чёрных полос: (w, h, x, y)."""
    if letterbox:
        return tuple(int(v) for v in letterbox)
    return info["w"], info["h"], 0, 0


def subtitle_keep(src: Path, info: dict, area, cache: dict | None = None) -> float:
    """Какая доля высоты картинки (сверху) свободна от вшитых субтитров. Смотрим 30 кадров по фильму:
    строка субтитров во многих кадрах намного резче остального кадра (буквы с обводкой) —
    ищем такие строки в нижней части картинки."""
    import numpy as np
    key = ("sub_keep", tuple(area))
    if cache is not None and key in cache:
        return cache[key]
    aw, ah, ax, ay = area
    W = 480
    H = max(2, int(ah * W / aw) // 2 * 2)
    dur = info.get("duration") or 0
    edges = []
    for k in range(30):
        t = dur * (k + 0.5) / 30
        cmd = ["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
               "-vf", f"crop={aw}:{ah}:{ax}:{ay},scale={W}:{H},format=gray", "-f", "rawvideo", "-"]
        r = media.quiet(cmd)
        if len(r.stdout) < W * H:
            continue
        g = np.frombuffer(r.stdout[:W * H], dtype=np.uint8).reshape(H, W).astype(np.float32)
        edges.append(np.abs(np.diff(g, axis=1)).mean(axis=1))   # горизонтальная резкость по строкам
    keep = 0.95
    if len(edges) >= 10:
        E = np.array(edges)                                    # [кадр, строка]
        R = E / (np.median(E, axis=1, keepdims=True) + 1e-6)   # резкость строки относительно кадра
        frac = (R > 2.0).mean(axis=0)                          # в какой доле кадров строка «как текст»
        lo = int(H * 0.55)
        thr = max(0.25, float(frac[:lo].max()) + 0.10)
        rows = [y for y in range(lo, H) if frac[y] >= thr]
        if rows:
            keep = max(0.60, min(0.95, rows[0] / H - 0.03))
        log.info("subtitles: %s — оставляю верхние %.0f%% картинки",
                 f"полоса с {rows[0] / H * 100:.0f}% высоты" if rows else "не нашёл", keep * 100)
    if cache is not None:
        cache[key] = keep
    return keep


# Стили эдита. random — каждый клип в своём, чтобы канал не выглядел одинаково.
STYLES = {
    # ч/б, жёсткий контраст, виньетка, плёночное зерно (референс владельца)
    "bw": "hue=s=0,eq=contrast=1.3:brightness=0.03:gamma=1.12,unsharp=5:5:0.5:5:5:0,"
          "vignette=angle=PI/5,noise=alls=9:allf=t",
    # киношный «бирюза + оранж»: холодные тени, тёплая кожа
    "teal": "eq=contrast=1.22:saturation=1.2:gamma=1.05,colorbalance=rs=-0.10:gs=0.02:bs=0.14:rh=0.10:bh=-0.08,"
            "unsharp=5:5:0.6:5:5:0,vignette=angle=PI/5",
    # тёмный: почти без цвета, глубокие тени, тёплый красноватый оттенок, зерно
    "dark": "eq=contrast=1.38:saturation=0.45:brightness=-0.02:gamma=1.08,colorbalance=rs=0.12:rm=0.06:bs=-0.04,"
            "vignette=angle=PI/4,noise=alls=12:allf=t",
    # цвет + белая вспышка и «удар» зумом на каждой склейке
    "flash": "eq=contrast=1.18:saturation=1.15:gamma=1.04,unsharp=5:5:0.7:5:5:0,vignette=angle=PI/5",
    # реф «Ярость»: цвет фильма (чуть контрастнее, холодные тени), быстрые планы со смазом, вход вспышкой
    "whip": "eq=contrast=1.12:saturation=1.08:gamma=1.03,colorbalance=rs=-0.04:bs=0.06:bm=0.03:rh=0.03,"
            "unsharp=5:5:0.6:5:5:0,vignette=angle=PI/6",
}

# эдит «whip»: короткий план ~0.6–0.9 с (целое число долей), финальный — от 1.6 с
WHIP_SHORT = (0.55, 0.95)
WHIP_HOLD = 1.6
WHIP_BLUR = 0.1     # сколько секунд на краях плана картинка смазана по горизонтали


def track_beat(track: Path | None, start: float = 0.0) -> float:
    """Длина доли трека эдита (с). Не вышло — 92 BPM, как у референса."""
    if not track:
        return 60 / 92
    try:
        return beat_info(track, start)[1] or 60 / 92
    except Exception:
        return 60 / 92


def whip_lengths(beat: float, n: int) -> list[float]:
    """Длины планов эдита в целых долях: n−1 коротких и долгий последний."""
    k = 1
    while beat * k < WHIP_SHORT[0]:
        k += 1
    short = beat * k if beat * k <= WHIP_SHORT[1] or k == 1 else beat * (k - 1)
    kh = 1
    while beat * kh < WHIP_HOLD:
        kh += 1
    return [short] * (n - 1) + [beat * kh]


def whip_sequence(src: Path, a: float, b: float, cuts: list[float], work: Path, beat: float,
                  info: dict | None = None, cache: dict | None = None) -> list[tuple]:
    """Порядок планов как в рефе «Ярость»: герой, его напарник/противник, снова герой…, в конце долгий
    план героя из другого места фильма. Возвращает [(старт, x, y, длина)]; пусто — лиц мало."""
    cache = cache if cache is not None else {}
    lens = whip_lengths(beat, 5)
    hold = lens[-1]
    hero = find_hero_shots(src, a, b, cuts, work, hold, info, cache, n=4)
    if len(hero) < 2:
        return []
    partner = find_hero_shots(src, a, b, cuts, work, hold, info, cache, n=1, rank=1,
                              avoid=[p[0] for p in hero])
    # финал — план героя дальше всех от сцены (обычно другой эпизод фильма), остальные — по времени
    final = max(hero, key=lambda p: min(abs(p[0] - a), abs(p[0] - b)) if not (a <= p[0] <= b) else -1)
    rest = sorted(p for p in hero if p is not final)
    seq = rest[:1] + partner[:1] + rest[1:]
    seq = seq[:4] + [final]
    while len(seq) > 2 and sum(whip_lengths(beat, len(seq))) > EDIT_MAX:   # медленный трек — планов меньше
        seq.pop(-2)
    lens = whip_lengths(beat, len(seq))
    out = []
    for p, ln in zip(seq, lens):
        s0 = p[0] + max(0.0, (hold - ln) / 2)   # короткий план — из середины найденного окна
        out.append((s0, p[1], p[2], ln))
    log.info("whip edit: %d планов (%s), доля %.2f с, всего %.1f с", len(out),
             "с напарником" if partner else "только герой", beat, sum(lens))
    return out


def pick_style(setting: str) -> str:
    return setting if setting in STYLES else random.choice(list(STYLES))


def build(src: Path, info: dict, picks, out_w: int, out_h: int, work: Path, enc: list[str],
          piece: float = 2.0, style: str = "bw", area=None, keep: float = 0.82, logos=None) -> Path | None:
    """Склеивает эдит из планов героя. picks: [(старт, x, y центра лица 0..1)].
    Нижние 18% кадра отрезаем: там у фильмов бывают вшитые субтитры — в эдите их быть не должно."""
    if not picks:
        return None
    style = style if style in STYLES else "bw"
    parts, fps = [], 30
    aw, ah, ax, ay = area or (info["w"], info["h"], 0, 0)      # картинка без чёрных полос
    ch = int(ah * keep) // 2 * 2                               # без нижней полосы с субтитрами
    cw = min(aw, int(ch * out_w / out_h)) // 2 * 2
    if cw < int(ch * out_w / out_h) // 2 * 2:                 # картинка уже кадра — режем по высоте
        ch = int(cw * out_h / out_w) // 2 * 2
    cum = 0.0
    for k, pk in enumerate(picks):
        s0, xr = pk[0], pk[1]
        yr = pk[2] if len(pk) > 2 else 0.4
        ln = pk[3] if len(pk) > 3 else piece
        cx = int(min(max(xr * info["w"] - cw / 2, ax), ax + aw - cw))
        cy = int(min(max(yr * info["h"] - ch * 0.42, ay), ay + int(ah * keep) - ch))
        # кадры считаем от начала эдита — склейки не «уплывают» от долей трека из-за округления
        frames = int(round((cum + ln) * fps)) - int(round(cum * fps))
        cum += ln
        piece_k = frames / fps
        last = k == len(picks) - 1
        fx_in = ""
        if style == "flash":   # вспышка 0.12 с и «удар» зумом в начале плана
            fx_in = (f",zoompan=z='if(lt(on,7),1.14-0.02*on,1)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
                     f"s={out_w}x{out_h}:fps={fps},fade=t=in:st=0:d=0.12:color=white")
        elif style == "whip":   # смаз по горизонтали на стыках, первый план — из белой вспышки
            edges = [] if k == 0 else [f"lt(t,{WHIP_BLUR})"]
            if not last:
                edges.append(f"gt(t,{piece_k - WHIP_BLUR:.3f})")
            if edges:
                fx_in = f",gblur=sigma=36:sigmaV=0.01:steps=2:enable='{'+'.join(edges)}'"
            if k == 0:
                fx_in += ",fade=t=in:st=0:d=0.18:color=white"
        fade = f",fade=t=out:st={piece_k - 0.6:.2f}:d=0.6" if last else ""
        vf = (f"{delogo.vf(logos)}crop={cw}:{ch}:{cx}:{max(ay, cy)},fps={fps},scale={out_w}:{out_h}:flags=lanczos{fx_in},"
              f"{STYLES[style]},setsar=1,format=yuv420p{fade}")
        p = work / f"hero_{k}.mp4"
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{s0:.3f}", "-t", f"{piece_k + 0.1:.3f}", "-i", str(src),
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
    """Клип + эдит. Звук клипа обрывается на склейке, на эдите — бит с первой сильной доли. Без трека — тишина."""
    cd = media.probe(clip)["duration"]
    ed = media.probe(edit)["duration"]
    has_a = media.probe(clip).get("audio")
    if track:
        music = (f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo,atrim={start:.3f}:{start + ed:.3f},"
                 f"asetpts=PTS-STARTPTS,loudnorm=I={EDIT_LUFS}:TP=-2:LRA=7,aformat=sample_rates=44100:channel_layouts=stereo,"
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
