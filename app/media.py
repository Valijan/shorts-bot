"""Работа с видео: анализ, поиск склеек, громкость, трекинг лица, рендер 9:16."""
import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from . import enc
from . import config as cfg

log = logging.getLogger(__name__)

W, H = 1080, 1920


def ass_filter(name: str) -> str:
    """Фильтр субтитров ffmpeg; если задана своя папка шрифтов — libass берёт шрифты оттуда."""
    fd = cfg.FONTS_DIR
    if not fd:
        return f"ass={name}"
    # «C:» в пути Windows: двоеточие внутри фильтра надо экранировать, иначе ffmpeg режет путь
    path = Path(fd).as_posix().replace(":", "\\:")
    return f"ass={name}:fontsdir='{path}'"

# сколько секунд ждём один запуск ffmpeg. 28 минут — чуть раньше сторожа (heartbeat перезапускает весь бот
# после 30 минут без движения): зависший ffmpeg убивается, падает только его задача, очередь идёт дальше
FFMPEG_TIMEOUT = cfg._int("FFMPEG_TIMEOUT", 1680)

_FILE_OPT = None  # поддерживает ли ffmpeg синтаксис «-/filter_complex файл» (7.0+)


def _file_opt_supported() -> bool:
    """FFmpeg 8+ удалил -filter_complex_script, а до 7.0 не было «-/filter_complex».
    Проверяем один раз реальным запуском, какой вариант понимает установленный ffmpeg."""
    global _FILE_OPT
    if _FILE_OPT is None:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "g.txt").write_text("[0:v]null[v]")
            r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi",
                                "-i", "nullsrc=s=16x16:d=0.04", "-/filter_complex", "g.txt",
                                "-map", "[v]", "-f", "null", "-"],
                               cwd=d, capture_output=True, text=True)
        _FILE_OPT = r.returncode == 0
    return _FILE_OPT


def _fix_script_opts(cmd):
    if "-filter_complex_script" not in cmd or not _file_opt_supported():
        return cmd
    return ["-/filter_complex" if a == "-filter_complex_script" else a for a in cmd]
def run(cmd, cwd=None, timeout=None):
    cmd = _fix_script_opts(list(cmd))
    limit = timeout or FFMPEG_TIMEOUT
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:   # subprocess.run уже завершил процесс
        name = Path(str(cmd[0])).stem
        took = f"{limit // 60} мин" if limit >= 60 else f"{limit} с"
        raise RuntimeError(f"{name} завис: не закончил за {took} — эту задачу остановил, очередь идёт дальше") from None
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg error: {r.stderr[-1500:]}")
    return r.stdout


def quiet(cmd, timeout: int = 120, text: bool = False):
    """Вспомогательный запуск (замер, один кадр) с пределом ожидания: завис — пустой ответ, а не вечная очередь."""
    try:
        return subprocess.run(cmd, capture_output=True, text=text, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.warning("%s завис: не ответил за %d с", Path(str(cmd[0])).stem, timeout)
        empty = "" if text else b""
        return subprocess.CompletedProcess(cmd, 124, empty, empty)


MUTE_MAX = 3.0   # столько секунд тишины в моменте — уже брак


def silence(path: Path, db: int = -70) -> float:
    """Сколько секунд в файле ничего не слышно (куски от 2 с). Тише −70 дБ — звука нет, а не тихая сцена."""
    return sum(b - a for a, b in silent_spans(path, db))


def silence_in(path: Path, span=None) -> float:
    """Сколько из этого приходится на сам момент; запас до и после может быть и немым."""
    a, b = span or (0.0, float("inf"))
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in silent_spans(path))


def silent_spans(path: Path, db: int = -70) -> list[tuple[float, float]]:
    """Где в файле ничего не слышно: (начало, конец)."""
    r = quiet(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(path), "-vn", "-map", "0:a:0?",
               "-af", f"silencedetect=n={db}dB:d=2", "-f", "null", "-"], text=True)
    return [(float(e) - float(d), float(e))
            for e, d in re.findall(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", r.stderr or "")]


STALL = 600   # столько секунд ffmpeg может не отдавать ни одного кадра


class StallGuard:
    """Долгое чтение кадров из ffmpeg: сколько оно идёт, зависит от видео, поэтому следим не за общим временем,
    а за тем, что кадры идут. alive() — после каждого чтения; hung — процесс пришлось убить."""

    def __init__(self, proc, limit: float = 0):
        self.t, self.hung = time.monotonic(), False
        limit = limit or STALL

        def watch():
            while proc.poll() is None:
                if time.monotonic() - self.t > limit:
                    self.hung = True
                    proc.kill()
                    return
                time.sleep(min(5.0, limit / 4))
        threading.Thread(target=watch, daemon=True).start()

    def alive(self):
        self.t = time.monotonic()

    def check(self, what: str):
        if self.hung:
            raise RuntimeError(f"ffmpeg завис: {what} — эту задачу остановил, очередь идёт дальше")


def probe(path: Path) -> dict:
    out = run([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,width,height,avg_frame_rate,r_frame_rate:stream_tags=rotate:stream_side_data=rotation:format=duration",
        "-of", "json", str(path),
    ], timeout=120)
    data = json.loads(out)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("В файле нет видеодорожки")
    w, h = int(v["width"]), int(v["height"])
    if _rotation(v) % 180 == 90:   # снято на телефон: ffmpeg сам повернёт кадр при вырезке
        w, h = h, w
    has_audio = any(s.get("codec_type") == "audio" for s in data["streams"])
    return {"w": w, "h": h, "duration": float(data["format"]["duration"]), "audio": has_audio,
            "fps": _rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")) or 30.0}


def _rotation(stream: dict) -> int:
    """Поворот кадра из метки: новые ffmpeg отдают его в side_data, старые — в теге rotate."""
    vals = [d.get("rotation") for d in stream.get("side_data_list") or []] + [(stream.get("tags") or {}).get("rotate")]
    for v in vals:
        try:
            return int(round(float(v)))
        except (TypeError, ValueError):
            continue
    return 0


def _rate(r) -> float:
    """«60000/1001» → 59.94; мусор и 0/0 → 0."""
    try:
        a, _, b = str(r).partition("/")
        f = float(a) / float(b or 1)
        return f if 1 <= f <= 240 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def loudness_per_sec(path: Path) -> np.ndarray:
    """Громкость (дБ) по секундам — стримингом, без загрузки всего аудио в память."""
    sr = 4000
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sr),
         "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    vals, hung = [], threading.Event()
    guard = threading.Timer(FFMPEG_TIMEOUT, lambda: (hung.set(), proc.kill()))   # завис — не держим очередь вечно
    guard.daemon = True
    guard.start()
    while True:
        buf = proc.stdout.read(sr * 2)
        if not buf:
            break
        a = np.frombuffer(buf, dtype=np.int16).astype(np.float32)
        vals.append(float(np.sqrt(np.mean(a * a))) + 1e-3)
    guard.cancel()
    proc.wait()
    if hung.is_set():
        raise RuntimeError(f"ffmpeg завис на замере громкости: не закончил за {FFMPEG_TIMEOUT // 60} мин")
    if not vals:
        return np.zeros(1)
    return 20 * np.log10(np.array(vals) / 32768)


def detect_letterbox(path: Path, duration: float) -> tuple[int, int, int, int] | None:
    """Чёрные полосы фильма (2.39:1 внутри 16:9): (w, h, x, y) полезной картинки или None.
    Смотрим 8 мест по всему фильму и берём самую большую найденную область — тёмная сцена
    не должна обрезать лишнего."""
    import re
    best = None
    for k in range(8):
        t = duration * (k + 1) / 9
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{t:.1f}", "-i", str(path), "-t", "2",
                                "-vf", "cropdetect=limit=24:round=2:reset=0", "-an", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            continue
        found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
        if not found:
            continue
        w, h, x, y = map(int, found[-1])
        if best is None or w * h > best[0] * best[1]:
            best = (w, h, x, y)
    if not best:
        return None
    info = probe(path)
    w, h, x, y = best
    if h >= info["h"] * 0.96 and w >= info["w"] * 0.96:   # полос нет
        return None
    if h < info["h"] * 0.5 or w < info["w"] * 0.5:         # что-то не то (титры, затемнение)
        return None
    return best


def extract(src: Path, start: float, end: float, dst: Path, crop: tuple | None = None, logos=None):
    """Точная вырезка фрагмента (с перекодированием, чтобы не было рывков на старте).
    crop=(w, h, x, y) — сразу отрезать чёрные полосы фильма; logos — замазать чужие логотипы (после обрезки)."""
    from . import delogo
    pre = (f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}," if crop else "") + delogo.vf(logos)
    run([
        "ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src),
        "-t", f"{end - start:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
        # ровно 30 кадров/с: у скачанных видео бывает «плавающая» частота, из-за неё после
        # вырезания пауз картинка уезжала от звука и субтитров всё сильнее к концу клипа
        "-vf", f"{pre}fps={FPS}",
        *enc.MID,
        *enc.MID_A, str(dst),
    ])


def render(clip: Path, out: Path, ass_name: str, mode: str, src_w: int, src_h: int,
           shots: list | None = None):
    """Рендер вертикального ролика 1080x1920 с субтитрами. Работает в папке клипа."""
    cwd = clip.parent
    vertical = src_h >= src_w
    if mode == "crop" and not vertical and shots:
        crop_w = int(src_h * 9 / 16) // 2 * 2
        (cwd / "cmds.txt").write_text(
            "".join(f"{t:.3f} crop@fc x {x};\n" for t, x in shots[1:])
        )
        sendcmd = "sendcmd=f=cmds.txt," if len(shots) > 1 else ""
        vf = (f"{sendcmd}crop@fc=w={crop_w}:h={src_h // 2 * 2}:x={shots[0][1]}:y=0,"
              f"scale={W}:{H},setsar=1,{ass_filter(ass_name)}")
        args = ["-vf", vf]
    else:
        fc = (
            f"[0:v]split=2[a][b];"
            f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            f"gblur=sigma=12,eq=brightness=-0.12,scale={W}:{H}[bg];"
            f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,{ass_filter(ass_name)}[v]"
        )
        args = ["-filter_complex", fc, "-map", "[v]", "-map", "0:a:0?"]
    run([
        "ffmpeg", "-y", "-v", "error", "-i", clip.name, *args, "-r", str(FPS),
        *enc.MID, 
        *enc.MID_A, "-movflags", "+faststart", out.name,
    ], cwd=cwd)


def cut_points(path: Path, start: float = 0.0, dur: float = 0.0) -> list[float]:
    """Точные склейки в куске фильма (секунды от его начала), по каждому кадру. Порог зависит от движения вокруг,
    а не от яркости: в тёмных сценах общий просмотр (scan_video) склеек почти не видит."""
    w, h = 96, 54
    fps = probe(path)["fps"] or 30.0
    part = ["-ss", f"{start:.3f}"] if start else []
    cmd = ["ffmpeg", "-v", "error", "-threads", "3", *part, "-i", str(path), *(["-t", f"{dur:.3f}"] if dur else []),
           "-an", "-sn", "-vf", f"fps={fps},scale={w}:{h}", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    guard = StallGuard(proc)
    size, frames, d, hist, last = w * h * 3, [], [], [], None

    def diff(a, b):
        return float(np.abs(a.astype(np.int16) - b).mean())
    while True:
        buf = proc.stdout.read(size)
        guard.alive()
        if len(buf) < size:
            break
        f = np.frombuffer(buf, np.uint8).reshape(-1, 3)
        # по 4 уровня: тёмный кадр занимает малую часть шкалы, при крупных делениях два разных плана почти совпадали
        hs = np.concatenate([np.bincount(f[:, c] >> 2, minlength=64) for c in range(3)])
        if frames:
            d.append(diff(f, frames[-1]))
            hist.append(float(np.abs(hs - last).sum()) / (2 * size))
        frames.append(f)
        last = hs
    proc.wait()
    guard.check("поиск склеек")
    if proc.returncode or not frames:
        raise RuntimeError(f"кадры не прочитались (код {proc.returncode})")

    def flash(i):
        """Вспышка: через несколько кадров та же картинка, что была (или до неё — та же, что стала)."""
        lim = max(3.0, 0.35 * d[i])
        return any(diff(frames[i], f) < lim for f in frames[i + 2:i + 13]) \
            or any(diff(frames[i + 1], f) < lim for f in frames[max(0, i - 11):i])
    out = []
    for i, x in enumerate(d):
        if x > max(6.0, 3.2 * float(np.median(d[max(0, i - 8):i + 9]))) and hist[i] > 0.09 \
                and x == max(d[max(0, i - 4):i + 5]) and not flash(i):
            out.append(round((i + 0.5) / fps, 4))   # между кадрами: новый план начинается со своего кадра
    return out


def scan_video(path: Path, duration: float = 0.0, progress=None) -> tuple[np.ndarray, list[float]]:
    """Один быстрый проход ffmpeg по маленьким серым кадрам (10 к/с, 96×54): сразу и движение по секундам,
    и смены сцен. Раньше смены сцен искал PySceneDetect по каждому кадру в полном размере — на часовом
    стриме это занимало десятки минут."""
    fps, w, h = 10, 96, 54
    # быстрые настройки декодера: без деблокинга и с упрощёнными приёмами — для серых 96×54 качество не важно
    # Без -hwaccel: на встроенной Intel UHD «auto» выбирал d3d11va, и копирование каждого
    # кадра 1080p из видеопамяти делало проход в 7 раз медленнее процессорного (55 с против 7.6 с
    # на 5 минутах 1080p60).
    cmd = ["ffmpeg", "-v", "error", "-threads", "0", "-skip_loop_filter", "all", "-flags2", "fast",
           "-i", str(path), "-an", "-sn",
           "-vf", f"fps={fps},scale={w}:{h}:flags=fast_bilinear,format=gray", "-f", "rawvideo", "-"]
    size, prev, diffs = w * h, None, []
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    guard = StallGuard(proc)
    while True:
        buf = proc.stdout.read(size)
        guard.alive()
        if len(buf) < size:
            break
        f = np.frombuffer(buf, dtype=np.uint8).astype(np.float32)
        if prev is not None:
            diffs.append((float(np.mean(np.abs(f - prev))), abs(float(f.mean() - prev.mean()))))
            if progress and duration and len(diffs) % (fps * 60) == 0:   # раз в минуту видео
                progress(min(len(diffs) / fps / duration, 1.0))
        prev = f
    proc.wait()
    guard.check("просмотр видео")
    if not diffs:
        return np.zeros(1), []
    d = np.array([x for x, _ in diffs])
    per_frame = d + 0.5 * np.array([y for _, y in diffs])
    # смена сцены: кадр резко отличается от предыдущего и от обычного уровня движения вокруг
    base = np.convolve(d, np.ones(21) / 21, mode="same")
    cuts, last = [], -1e9
    for i in np.where((d > 30) & (d > 3 * base + 8))[0]:
        t = (i + 1) / fps
        if t - last >= 1.0:
            cuts.append(round(float(t), 2))
            last = t
    # движение по секундам — как раньше: максимум за секунду (4 к/с ≈ берём каждые 2–3 кадра)
    n = len(per_frame) // fps + 1
    a2 = np.resize(np.concatenate([per_frame, np.zeros(fps)]), n * fps)[: n * fps]
    return a2.reshape(n, fps).max(axis=1), cuts


FPS = 30   # кадр/с текущей задачи: 30, у игр в профиле «Максимум» — 60 (см. set_fps)


def set_fps(fps: int):
    """Задачи идут по одной, поэтому частота кадров — общая на весь монтаж текущего видео."""
    global FPS
    FPS = int(fps)


def snap_keep(keep: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Границы кусков — точно по кадрам (1/30 с): тогда картинка, звук и субтитры режутся одинаково."""
    out = []
    for a, b in keep:
        a, b = round(a * FPS) / FPS, round(b * FPS) / FPS
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        elif b > a:
            out.append((a, b))
    return out


def jumpcut(src: Path, keep: list[tuple[float, float]], dst: Path):
    """Оставляет только куски keep (секунды, уже выровненные snap_keep), паузы вырезает."""
    half = 0.5 / FPS   # кадр с t ровно на границе b не берём — иначе каждый стык добавлял лишний кадр
    expr = "+".join(f"between(t,{a - half:.4f},{b - half:.4f})" for a, b in keep)
    aexpr = "+".join(f"between(t,{a:.4f},{b:.4f})" for a, b in keep)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-vf", f"select='{expr}',setpts=N/{FPS}/TB",
        "-af", f"aselect='{aexpr}',asetpts=N/SR/TB",
        "-r", str(FPS), *enc.MID, *enc.MID_A,
        str(dst),
    ])


def teaser(src: Path, at: float, dst: Path, length: float = 1.5, plate: str = ""):
    """Ставит в начало самый яркий момент (at, с) + белую вспышку-переход.
    Тизер читаем вторым входом: из одного входа ffmpeg держал в памяти все кадры от начала клипа до яркого
    момента (гигабайты), и на слабом ПК тизер молча пропадал.
    plate — файл надписей рядом с dst: суть клипа видна с первого кадра, а не после тизера."""
    a = max(0.0, at - length * 0.55)
    g = (f"[1:v]setpts=PTS-STARTPTS,{ass_filter(plate) + ',' if plate else ''}"
         f"fade=t=out:st={length - 0.12:.3f}:d=0.12:color=white[tv];"
         f"[1:a]asetpts=PTS-STARTPTS[ta];"
         f"[0:v]fade=t=in:st=0:d=0.15:color=white[mv];"
         f"[tv][ta][mv][0:a]concat=n=2:v=1:a=1[v][a]")
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-ss", f"{a:.3f}", "-t", f"{length:.3f}", "-i", str(src), "-filter_complex", g,
        "-map", "[v]", "-map", "[a]", *enc.MID,
         *enc.MID_A, "-movflags", "+faststart", str(dst),
    ], cwd=dst.parent)


def progress_bar(src: Path, dst: Path, duration: float, color: str = "0xFFD400"):
    """Тонкая полоска внизу, заполняется к концу ролика."""
    d = max(duration, 0.1)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-filter_complex", f"color=c={color}:s={W}x14:r={FPS}[c];"
                           f"[0:v][c]overlay=x='-W+W*t/{d:.3f}':y=H-14:shortest=1[v]",
        "-map", "[v]", "-map", "0:a?", *enc.MID,
         "-c:a", "copy", "-movflags", "+faststart", str(dst),
    ])


def beep(src: Path, dst: Path, spans: list[tuple[float, float]]):
    """Глушит мат и ставит писк 1 кГц."""
    spans = [(max(0.0, a - 0.03), b + 0.03) for a, b in spans]
    en = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in spans)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-filter_complex",
        f"[0:a]volume=0:enable='{en}'[m];"
        f"sine=f=1000:r=44100,volume=0.35,aformat=channel_layouts=stereo,"
        f"volume='if({en},1,0)':eval=frame[b];"
        f"[m][b]amix=inputs=2:duration=first:normalize=0[a]",
        "-map", "0:v", "-map", "[a]", "-c:v", "copy", *enc.MID_A, str(dst),
    ])


def loopify(src: Path, dst: Path, fade: float = 0.35):
    """Петля: последние доли секунды плавно переходят в первый кадр — повтор без шва."""
    dur = probe(src)["duration"]
    if dur < 4:
        raise RuntimeError("too short")
    off = dur - fade
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(src), "-i", str(src),
        "-filter_complex",
        f"[1:v]trim=0:{fade + 0.05:.2f},setpts=PTS-STARTPTS[h];"
        f"[0:v][h]xfade=transition=fade:duration={fade}:offset={off:.3f}[v];"
        f"[0:a]afade=t=out:st={off:.3f}:d={fade}[a]",
        "-map", "[v]", "-map", "[a]", *enc.MID,
         *enc.MID_A, "-movflags", "+faststart", str(dst),
    ])
