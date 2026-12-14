"""Чужой логотип на фильме (значок ТВ-канала, сайта, другого паблика): находим неподвижный рисунок в углу
кадра и замазываем его (ffmpeg delogo) ещё при вырезке клипа. Только для фильмов: в играх и стримах
неподвижны интерфейс игры и оверлей стримера — их трогать нельзя."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

log = logging.getLogger("delogo")

SW = 320              # ширина кадра для поиска
SAMPLES = 40          # сколько кадров берём по всему фильму
CORNER_X, CORNER_Y = 0.32, 0.26   # логотипы живут в углах


def _frames(src: Path, dur: float, crop: tuple | None, w: int, h: int):
    import numpy as np
    sh = max(2, int(round(SW * h / w / 2)) * 2)
    pre = f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}," if crop else ""
    out = []
    step = dur / (SAMPLES + 1)
    for k in range(1, SAMPLES + 1):
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{k * step:.2f}", "-i", str(src), "-frames:v", "1",
                            "-vf", f"{pre}scale={SW}:{sh},format=gray", "-f", "rawvideo", "-"],
                           capture_output=True, timeout=60)
        if len(r.stdout) == SW * sh:
            out.append(np.frombuffer(r.stdout, dtype=np.uint8).reshape(sh, SW))
    return out, sh


def find_boxes(frames: list, sh: int) -> list[tuple[float, float, float, float]]:
    """Рамки логотипов в долях кадра (x, y, w, h). frames — серые кадры одного размера из разных сцен."""
    import cv2
    import numpy as np
    if len(frames) < 24:
        return []
    st = np.stack(frames).astype(np.float32)
    std = st.std(axis=0)
    med = np.median(st, axis=0).astype(np.uint8)
    # рисунок логотипа — края на медианном кадре (в меняющихся сценах края размываются в серое)
    edge = cv2.magnitude(cv2.Sobel(med, cv2.CV_32F, 1, 0), cv2.Sobel(med, cv2.CV_32F, 0, 1))
    h, w = std.shape
    cx0, cx1, cy0, cy1 = int(w * 0.3), int(w * 0.7), int(h * 0.3), int(h * 0.7)
    if np.mean(std[cy0:cy1, cx0:cx1] < 8) > 0.5:   # середина кадра почти не меняется — сцены одинаковые,
        return []                                  # отличить логотип от картинки нельзя
    mask = ((std < 6) & (edge > 80)).astype(np.uint8)
    corner = np.zeros_like(mask)
    xw, yh = int(w * CORNER_X), int(h * CORNER_Y)
    for ys in (slice(0, yh), slice(h - yh, h)):
        for xs in (slice(0, xw), slice(w - xw, w)):
            corner[ys, xs] = 1
    mask &= corner
    mask = cv2.dilate(mask, np.ones((7, 15), np.uint8))   # буквы надписи — в одну рамку
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    boxes = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if bw < 10 or bh < 6 or bw > w * 0.3 or bh > h * 0.2:   # пиксельный шум или край чёрной полосы
            continue
        if area < bw * bh * 0.25:
            continue
        # логотип прижат к краям кадра: до ближайшего края по горизонтали и вертикали — не больше 12 %
        if min(x, w - x - bw) > w * 0.12 or min(y, h - y - bh) > h * 0.12:
            continue
        pad = 3
        x0, y0 = max(1, x - pad), max(1, y - pad)
        x1, y1 = min(w - 2, x + bw + pad), min(h - 2, y + bh + pad)
        boxes.append((x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h))
    boxes.sort(key=lambda b: -b[2] * b[3])
    return boxes[:2]


def detect(src: Path, dur: float, w: int, h: int, crop: tuple | None = None) -> list[tuple[int, int, int, int]]:
    """Логотипы фильма в пикселях кадра после обрезки чёрных полос. Ошибка — просто без замазки."""
    try:
        cw, ch = (crop[0], crop[1]) if crop else (w, h)
        frames, sh = _frames(src, dur, crop, cw, ch)
        out = []
        for fx, fy, fw, fh in find_boxes(frames, sh):
            x, y = max(1, int(fx * cw)), max(1, int(fy * ch))
            bw, bh = int(fw * cw), int(fh * ch)
            bw, bh = min(bw, cw - x - 2), min(bh, ch - y - 2)
            if bw > 4 and bh > 4:
                out.append((x, y, bw, bh))
        if out:
            log.info("чужой логотип: %s", out)
        return out
    except Exception as e:
        log.warning("поиск логотипа не вышел: %s", e)
        return []


def to_src(boxes, crop):
    """Рамки после обрезки чёрных полос → координаты исходного кадра (для обложки и эдита, они режут сами)."""
    dx, dy = (crop[2], crop[3]) if crop else (0, 0)
    return [(x + dx, y + dy, w, h) for x, y, w, h in boxes or []]


def vf(boxes) -> str:
    return "".join(f"delogo=x={x}:y={y}:w={w}:h={h}," for x, y, w, h in boxes or [])
