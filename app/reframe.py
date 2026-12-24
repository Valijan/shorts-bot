"""Умное кадрирование 16:9 -> 9:16.

Для каждой сцены (между склейками) отдельно решаем:
  * track — следим камерой за лицом (живые лица YuNet + аниме-лица) или за движением;
  * fit   — кадр целиком на размытом фоне (двое по краям, общий план, нет объекта).
Камера двигается плавно: мёртвая зона + сглаживание + ограничение скорости.
"""
from pathlib import Path

import numpy as np

from . import enc as encmod
from . import media as _media
from .media import H, W, ass_filter, run

MODELS = Path(__file__).resolve().parent.parent / "models"
FPS_SAMPLE = 5          # анализ кадров в секунду
AW = 480                # ширина кадра для анализа

_yunet = None
_anime = None
_haar = None


def _detectors():
    global _yunet, _anime, _haar
    import cv2

    if _yunet is None:
        try:
            _yunet = cv2.FaceDetectorYN.create(str(MODELS / "face_yunet.onnx"), "", (320, 320),
                                               0.6, 0.3, 50)
        except Exception:
            _yunet = False
    if _anime is None:
        try:
            c = cv2.CascadeClassifier(str(MODELS / "anime_face.xml"))
            _anime = c if not c.empty() else False
        except Exception:
            _anime = False
    if _haar is None and _yunet is False:
        try:
            _haar = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        except Exception:
            _haar = False
    return _yunet, _anime, _haar


def _faces(frame, gray):
    """Список лиц (x_center, ширина, уверенность) в координатах кадра анализа."""
    yunet, anime, haar = _detectors()
    out = []
    h, w = frame.shape[:2]
    if yunet:
        yunet.setInputSize((w, h))
        _, res = yunet.detect(frame)
        if res is not None:
            for r in res:
                x, y, fw, fh, score = r[0], r[1], r[2], r[3], r[-1]
                out.append((x + fw / 2, fw, float(score)))
    elif haar:
        for x, y, fw, fh in haar.detectMultiScale(gray, 1.1, 6, minSize=(24, 24)):
            out.append((x + fw / 2, fw, 0.7))
    if anime and not out:
        for x, y, fw, fh in anime.detectMultiScale(gray, 1.1, 4, minSize=(28, 28)):
            out.append((x + fw / 2, fw, 0.65))
    return out


def _motion_center(prev, gray):
    """Центр движения по горизонтали и насколько оно сосредоточено (0..1)."""
    import cv2

    diff = cv2.absdiff(cv2.GaussianBlur(prev, (5, 5), 0), cv2.GaussianBlur(gray, (5, 5), 0))
    cols = (diff > 25).sum(axis=0).astype(np.float32)
    total = cols.sum()
    if total < gray.size * 0.004:  # почти нет движения
        return None, 0.0
    xs = np.arange(len(cols))
    cx = float((cols * xs).sum() / total)
    spread = float(np.sqrt((cols * (xs - cx) ** 2).sum() / total))
    return cx, max(0.0, 1.0 - spread / (len(cols) * 0.35))


def _analyze(clip: Path):
    import cv2

    cap = cv2.VideoCapture(str(clip))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    step = max(1, int(round(fps / FPS_SAMPLE)))
    samples, idx, prev, scale = [], 0, None, 1.0
    while True:
        if not cap.grab():
            break
        if idx % step == 0:
            ok, frame = cap.retrieve()
            if ok:
                fh, fw = frame.shape[:2]
                scale = AW / fw
                small = cv2.resize(frame, (AW, int(fh * scale)))
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                faces = _faces(small, cv2.equalizeHist(gray))
                mx, conc = _motion_center(prev, gray) if prev is not None else (None, 0.0)
                samples.append({"t": idx / fps, "faces": faces, "mx": mx, "mc": conc,
                                "lum": float(gray.mean()) / 255})
                prev = gray
        idx += 1
    cap.release()
    return samples, scale


def _smooth(ts, xs, crop_w, max_x):
    """Спокойная «операторская» камера: внутри плана по возможности стоим на месте,
    едем только если человек ушёл далеко, и едем медленно и плавно."""
    xs = np.array(xs, dtype=np.float32)
    if len(xs) >= 7:  # медианный фильтр убирает выбросы детектора (мелькнувшее чужое лицо)
        pad = np.pad(xs, 3, mode="edge")
        xs = np.array([np.median(pad[i:i + 7]) for i in range(len(xs))])
    # человек в пределах ~трети кадра весь план — ставим камеру статично (так снимают люди)
    if xs.max() - xs.min() < crop_w * 0.35:
        return [(0.0, float(np.clip(np.median(xs) - crop_w / 2, 0, max_x)))]
    dead = crop_w * 0.18
    max_step = crop_w * 0.4 / FPS_SAMPLE  # не быстрее ~0.4 ширины кадра в секунду
    cam, vel = [float(xs[0])], 0.0
    for x in xs[1:]:
        c = cam[-1]
        d = x - c
        target = (d - np.sign(d) * dead) * 0.25 if abs(d) > dead else 0.0
        vel = vel * 0.6 + target * 0.4            # разгон и торможение без рывков
        c += float(np.clip(vel, -max_step, max_step))
        cam.append(c)
    cam = np.clip(np.array(cam) - crop_w / 2, 0, max_x)
    if cam.max() - cam.min() < crop_w * 0.12:
        return [(0.0, float(np.median(cam)))]
    return list(zip(ts, cam.tolist()))


def _lift(lum: list[float]) -> float:
    """Насколько осветлить план: тёмный — до 1.5, обычный и светлый не трогаем."""
    return round(float(np.clip(1 + (0.33 - np.median(lum)) * 2, 1.0, 1.5)), 2)


def plan(clip: Path, cuts: list[float], duration: float, src_w: int, src_h: int,
         mode: str = "auto", aspect: float = 9 / 16, film: bool = False) -> list[dict]:
    """Возвращает сцены: [{"s","e","kind": "track"|"fit"|"game", "keys": [(t, x), ...]}].
    aspect — ширина/высота итогового кадра (9/16 для Shorts, 4/5 для нарезок фильмов).
    film — склейки точные: короткий план со своим лицом стоит на нём, тёмный план осветляется (gamma)."""
    if mode == "split" and src_w > src_h:
        return [{"s": 0.0, "e": duration, "kind": "game", "keys": []}]
    edge = 0.1 if film else 0.4
    bounds = [0.0] + sorted(c for c in cuts if edge < c < duration - edge) + [duration]
    if mode == "blur" or src_h * aspect >= src_w:
        return [{"s": 0.0, "e": duration, "kind": "fit", "keys": []}]

    crop_w = int(src_h * aspect) // 2 * 2
    max_x = src_w - crop_w
    samples, scale = _analyze(clip)
    k = 1 / scale  # из координат анализа в исходные
    crop_a = crop_w * scale  # ширина кропа в координатах анализа

    shots, last_x = [], None
    for a, b in zip(bounds, bounds[1:]):
        ss = [s for s in samples if a <= s["t"] < b]
        kind, xs, ts = "fit", [], []
        with_faces = [s for s in ss if s["faces"]]
        if ss and len(with_faces) / len(ss) >= 0.3:
            # лица есть: если двое далеко друг от друга — показываем целиком
            wide = 0
            for s in with_faces:
                big = [f for f in s["faces"] if f[1] >= max(f2[1] for f2 in s["faces"]) * 0.6]
                if len(big) >= 2 and max(f[0] for f in big) - min(f[0] for f in big) > crop_a * 0.85:
                    wide += 1
            if wide / len(with_faces) < 0.5 or mode == "crop":
                kind = "track"
                prev = None
                for s in ss:
                    if s["faces"]:
                        # держим того же человека, переключаемся только на заметно крупнее
                        best = max(s["faces"], key=lambda f: f[1] * f[2])
                        if prev is not None:
                            near = min(s["faces"], key=lambda f: abs(f[0] - prev))
                            if best[1] < near[1] * 1.5:
                                best = near
                        prev = best[0]
                    if prev is not None:
                        ts.append(s["t"] - a)
                        xs.append(prev * k)
        elif ss:
            moving = [s for s in ss if s["mx"] is not None and s["mc"] > 0.35]
            if len(moving) / len(ss) >= 0.5 or mode == "crop":
                # без лиц камера за «движением» плавает туда-сюда — ставим по центру действия
                kind = "track"
                xs, ts = [float(np.median([s["mx"] for s in moving] or [src_w * scale / 2])) * k], [0.0]
        if kind == "fit" and not (ss and with_faces):
            kind = "track"  # нет лиц и явного движения — всё равно заполняем вертикаль
            # центр «интереса»: среднее движение по сцене, иначе прошлая позиция/центр
            mxs = [s["mx"] * k for s in ss if s["mx"] is not None]
            if mxs:
                xs, ts = [float(np.median(mxs))], [0.0]
        if mode == "crop":
            kind = "track"
        if kind == "track":
            if not xs:  # крупный план без данных — держим прошлую позицию или центр
                xs, ts = [last_x + crop_w / 2 if last_x is not None else src_w / 2], [0.0]
            keys = _smooth(ts, xs, crop_w, max_x)
            last_x = keys[-1][1]
        else:
            keys = []
        shots.append({"s": a, "e": b, "kind": kind, "keys": keys})
        if film:
            shots[-1]["face"] = bool(with_faces)
            shots[-1]["gamma"] = _lift([s["lum"] for s in ss]) if ss else (shots[-2]["gamma"] if len(shots) > 1 else 1.0)

    # очень короткие сцены (< 0.6 c) наследуют решение соседа — без «мигания»
    for i, sh in enumerate(shots):
        if sh["e"] - sh["s"] < 0.6 and i > 0 and not sh.get("face"):
            sh["kind"], sh["keys"] = shots[i - 1]["kind"], shots[i - 1]["keys"][-1:]
            if sh["keys"]:
                sh["keys"] = [(0.0, sh["keys"][0][1])]
    return shots


def _x_expr(keys) -> str:
    """Кусочно-линейное выражение x(t) для ffmpeg crop."""
    keys = [(round(t, 2), int(x) // 2 * 2) for t, x in keys]
    if len(keys) == 1:
        return str(keys[0][1])
    # прореживаем: ключ каждые ~0.4 с
    thin = [keys[0]]
    for t, x in keys[1:]:
        if t - thin[-1][0] >= 0.4:
            thin.append((t, x))
    if thin[-1] != keys[-1]:
        thin.append(keys[-1])
    segs = list(zip(thin, thin[1:]))
    if not segs:
        return str(thin[0][1])

    # сбалансированное дерево if(): глубина ~log2(n). Цепочка из if() в ряд для клипа длиннее ~45 с
    # превышала предел вложенности выражений ffmpeg (100) — и раскладка стрима падала.
    def build(lo: int, hi: int) -> str:
        if lo == hi:
            (t0, x0), (t1, x1) = segs[lo]
            return f"{x0}+({x1 - x0})*(t-{t0})/{max(t1 - t0, 0.01)}"
        mid = (lo + hi) // 2
        return f"if(lt(t,{segs[mid][1][0]}),{build(lo, mid)},{build(mid + 1, hi)})"
    return (f"if(lt(t,{thin[0][0]}),{thin[0][1]},"
            f"if(gte(t,{thin[-1][0]}),{thin[-1][1]},{build(0, len(segs) - 1)}))")


def render(clip: Path, out: Path, ass_name: str, shots: list[dict], src_w: int, src_h: int,
           aspect: float = 9 / 16, out_w: int = W, out_h: int = H, enc: list[str] | None = None,
           post: str = ""):
    """enc — свои настройки кодека (для фильмов ограничиваем битрейт под лимит Telegram 50 МБ);
    post — фильтры после кадрирования (лёгкая резкость и виньетка для фильмов)."""
    cwd = clip.parent
    crop_w = int(src_h * aspect) // 2 * 2
    ch = src_h // 2 * 2
    if shots and shots[0].get("kind") == "game":
        return render_game(clip, out, ass_name, src_w, src_h)
    bw, bh = max(2, out_w // 4) // 2 * 2, max(2, out_h // 4) // 2 * 2
    parts, labels = [], []
    for i, sh in enumerate(shots):
        trim = f"[0:v]trim=start={sh['s']:.3f}:end={sh['e']:.3f},setpts=PTS-STARTPTS"
        if sh.get("gamma", 1.0) > 1.02:
            # чёрное остаётся чёрным: поднимаем от уровня 16, а не от нуля
            trim += f",lutyuv=y='16+219*pow(clip((val-16)/219,0,1),1/{sh['gamma']})'"
        if sh["kind"] == "track":
            parts.append(f"{trim},crop=w={crop_w}:h={ch}:x='{_x_expr(sh['keys'])}':y=0,"
                         f"scale={out_w}:{out_h}:flags=lanczos,setsar=1[v{i}]")
        else:
            parts.append(
                f"{trim},split=2[a{i}][b{i}];"
                f"[a{i}]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                f"gblur=sigma=12,eq=brightness=-0.12,scale={out_w}:{out_h}[bg{i}];"
                f"[b{i}]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease[fg{i}];"
                f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2,setsar=1[v{i}]")
        labels.append(f"[v{i}]")
    graph = ";\n".join(parts)
    graph += (f";\n{''.join(labels)}concat=n={len(labels)}:v=1:a=0,fps={_media.FPS},"
              f"{post + ',' if post else ''}{ass_filter(ass_name)}[v]")
    (cwd / "graph.txt").write_text(graph)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", clip.name, "-filter_complex_script", "graph.txt",
        "-map", "[v]", "-map", "0:a:0?", "-shortest",
        *(enc or encmod.MID), "-pix_fmt", "yuv420p",
        *encmod.MID_A, "-movflags", "+faststart", out.name,
    ], cwd=cwd)


def render_game(clip: Path, out: Path, ass_name: str, src_w: int, src_h: int):
    """Игровой макет 9:16: сверху весь кадр (килл-фид, миникарта, тимфайт),
    снизу крупно центр экрана — в MLBB там герой, в PUBG — прицел."""
    cwd = clip.parent
    top_h = int(W * src_h / src_w) // 2 * 2          # 1080x608 для 16:9
    bot_h = H - top_h                                  # остаток экрана
    zh = int(src_h * 0.78) // 2 * 2                    # зум ~1.3x по центру
    zw = min(src_w, int(zh * W / bot_h)) // 2 * 2
    zh = int(zw * bot_h / W) // 2 * 2
    graph = (
        f"[0:v]split=2[a][b];"
        f"[a]scale={W}:{top_h},setsar=1[top];"
        f"[b]crop={zw}:{zh}:(iw-{zw})/2:(ih-{zh})/2,scale={W}:{bot_h},setsar=1[bot];"
        f"[top][bot]vstack=inputs=2,drawbox=y={top_h - 3}:w=iw:h=6:color=white@0.85:t=fill,"
        f"fps={_media.FPS},{ass_filter(ass_name)}[v]"
    )
    (cwd / "graph.txt").write_text(graph)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", clip.name, "-filter_complex_script", "graph.txt",
        "-map", "[v]", "-map", "0:a:0?", "-shortest",
        *encmod.MID, 
        *encmod.MID_A, "-movflags", "+faststart", out.name,
    ], cwd=cwd)
