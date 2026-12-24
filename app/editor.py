"""Кадр игрового клипа «как у монтажёра»: лицо сверху, полоса с ником, под ней крупно игра.

Главное отличие от gamecam: стример сам приближает картинку (лицо, драку, миникарту), и тогда камера и игра
оказываются в других местах кадра. Находим такие наезды, считаем, куда всё сдвинулось, и берём лицо и игру
с их настоящих мест. Все прямоугольники плана — в координатах обычного, не приближенного кадра.
"""
import logging
import subprocess
from pathlib import Path

import numpy as np

from . import enc, gamecam
from . import media as _media
from .media import H, W, ass_filter

log = logging.getLogger(__name__)

STRIP = 92                      # полоса с ником под камерой
CAM_MIN, CAM_MAX = 460, 640     # высота окна лица в обычном кадре
CAM_BIG = 1000                  # и на наезде на лицо
FW, SMALL = 960, 160            # ширина кадра для совмещения и для поиска склеек
ZOOM_MIN = 1.08                 # меньше — не наезд, а дрожание оценки
BAR_DARK, BAR_PART, BAR_MAX = 26, 0.7, 0.16   # чёрная полоса: темнее, какая доля строки, не толще доли кадра


# ---------- разбор клипа ----------

def _read(clip: Path):
    """Все кадры, маленькие и серые, — для поиска склеек. Время кадра — его номер / fps."""
    info = _media.probe(clip)
    h = max(2, round(info["h"] * SMALL / info["w"] / 2) * 2)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-an", "-vf", f"scale={SMALL}:{h}:flags=fast_bilinear",
                          "-pix_fmt", "gray", "-f", "rawvideo", "-"], capture_output=True, timeout=600, check=True).stdout
    n = len(raw) // (SMALL * h)
    return np.frombuffer(raw[:n * SMALL * h], np.uint8).reshape(n, h, SMALL), float(info.get("fps") or 30.0)


def _cuts(small, fps) -> list[int]:
    """Номера кадров, с которых картинка резко другая (наезд, отъезд, склейка)."""
    if len(small) < 3:
        return []
    d = np.array([0.0] + [float(np.abs(a.astype(np.int16) - b).mean()) for a, b in zip(small, small[1:])])
    r, out = max(4, int(fps / 4)), []
    for i in range(1, len(d)):
        near = np.concatenate((d[max(0, i - r):i], d[i + 1:i + r + 1]))
        if d[i] > 7 and d[i] > 2.2 * (np.percentile(near, 85) if len(near) else 0) and (not out or i - out[-1] > 3):
            out.append(i)
    return out


def _grab(clip: Path, idx) -> dict:
    """Кадры с этими номерами, ширина FW."""
    import cv2

    want, out = set(idx), {}
    if not want:
        return out
    cap = cv2.VideoCapture(str(clip))
    last = max(want)
    for i in range(last + 1):
        if not cap.grab():
            break
        if i in want:
            ok, f = cap.retrieve()
            if ok:
                out[i] = cv2.resize(f, (FW, int(f.shape[0] * FW / f.shape[1])), interpolation=cv2.INTER_AREA)
    cap.release()
    return out


def _match(ref, img):
    """Как обычный кадр ref лёг в кадр img: (масштаб, сдвиг x, сдвиг y, сколько точек совпало) или None.
    Держится на неподвижном: фон комнаты, рамки, кнопки игры."""
    import cv2

    orb = cv2.ORB_create(2500, 1.2, 8, fastThreshold=7)
    g = [cv2.cvtColor(x, cv2.COLOR_BGR2GRAY) for x in (ref, img)]
    (ka, da), (kb, db) = orb.detectAndCompute(g[0], None), orb.detectAndCompute(g[1], None)
    if da is None or db is None or len(ka) < 20 or len(kb) < 20:
        return None
    good = [m[0] for m in cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
            if len(m) == 2 and m[0].distance < 0.78 * m[1].distance]
    if len(good) < 15:
        return None
    a = np.float32([ka[m.queryIdx].pt for m in good])
    b = np.float32([kb[m.trainIdx].pt for m in good])
    M, inl = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC, ransacReprojThreshold=2.0, maxIters=4000)
    if M is None or inl is None:
        return None
    n, s = int(inl.sum()), float(np.hypot(M[0, 0], M[1, 0]))
    if n < 15 or abs(M[1, 0]) > 0.02 * s or not 0.2 < s < 5:   # поворота у наезда не бывает
        return None
    return s, float(M[0, 2]), float(M[1, 2]), n


def _inv(t):
    return 1 / t[0], -t[1] / t[0], -t[2] / t[0]


def _mul(a, b):
    """Сначала b, потом a."""
    return a[0] * b[0], a[0] * b[1] + a[1], a[0] * b[2] + a[2]


def _scenes(clip: Path, rank: int = 0):
    """Клип по отрезкам между резкими сменами: [{a, b, t0, t1}] (кадры), t0/t1 — куда лёг обычный кадр в начале
    и в конце отрезка (в пикселях ширины FW), None — картинка вообще другая. Обычным считаем самый длинный отрезок (rank — какой по длине).
    → (отрезки, fps, кадров) или None, если такого отрезка нет."""
    small, fps = _read(clip)
    n = len(small)
    if n < 8:
        raise RuntimeError("слишком короткий клип")
    marks = [0] + [c for c in _cuts(small, fps) if 5 < c < n - 5] + [n]
    segs = [{"a": a, "b": b} for a, b in zip(marks, marks[1:])]
    long = sorted(segs, key=lambda s: s["a"] - s["b"])
    if rank >= len(long) or rank and long[rank]["b"] - long[rank]["a"] < fps:
        return None
    for s in segs:   # склейка в первых или последних кадрах клипа отдельным отрезком не стала — меряем в стороне от неё
        s["i"] = 4 if s["a"] == 0 else s["a"]
        s["j"] = max(s["i"], n - 5 if s["b"] == n else s["b"] - 1)
    ends = {x for s in segs for x in (s["i"], (s["i"] + s["j"]) // 2, s["j"])}
    img = _grab(clip, ends)
    if not all(x in img for x in ends):
        raise RuntimeError("кадры клипа не прочитались")
    base = long[rank]

    def measure(base):
        mid = (base["i"] + base["j"]) // 2
        for s in segs:
            if s is base:
                s["t0"] = s["t1"] = (1.0, 0.0, 0.0)
                continue
            near = base["j"] if s["a"] >= base["b"] else base["i"]
            got = []
            for x in (s["i"], s["j"]):
                best = None
                for r in (near, mid):
                    m = _match(img[r], img[x])
                    if m and (best is None or m[3] > best[3]):
                        best = m
                got.append(best)
            s["t0"], s["t1"] = (g[:3] if g else None for g in got)
    measure(base)
    low = min((s for s in segs if s["t0"] and s["t1"]), key=lambda s: max(s["t0"][0], s["t1"][0]))
    if max(low["t0"][0], low["t1"][0]) < 1 / ZOOM_MIN:   # самый длинный отрезок сам был приближен
        measure(low)
    for i, s in enumerate(segs):   # соседний обычный кадр ближе по времени — совпадений больше
        for key, x, j in (("t0", s["i"], i - 1), ("t1", s["j"], i + 1)):
            if s[key] is None and 0 <= j < len(segs):
                o = segs[j]
                side = o["t1"] if j < i else o["t0"]
                m = _match(img[o["j"] if j < i else o["i"]], img[x]) if side else None
                if m:
                    s[key] = _mul(m[:3], side)
        if s["t0"] and not s["t1"]:
            s["t1"] = s["t0"]
        elif s["t1"] and not s["t0"]:
            s["t0"] = s["t1"]
        for key in ("t0", "t1"):
            t = s[key]
            if t and abs(t[0] - 1) < ZOOM_MIN - 1 and max(abs(t[1]), abs(t[2])) < FW * 0.05:
                s[key] = (1.0, 0.0, 0.0)
        s["zoom"] = bool(s["t0"]) and max(s["t0"][0], s["t1"][0]) >= ZOOM_MIN
        s["plain"] = bool(s["t0"]) and s["t0"] == s["t1"] == (1.0, 0.0, 0.0)
    return segs, fps, n


def active(med, cam=None) -> tuple[int, int, int, int]:
    """Кадр без постоянных чёрных полос трансляции: (x0, y0, x1, y1). Надпись на полосе её не спасает."""
    g = med if med.ndim == 2 else med.max(axis=2)
    h, w = g.shape
    dark = g < BAR_DARK
    free = np.ones((h, w), bool)
    if cam:   # в тёмной комнате строки веб-камеры тоже тёмные
        x, y, cw, ch = (int(v) for v in cam)
        free[max(0, y):y + ch, max(0, x):x + cw] = False

    def edge(lines, frees, size):
        k = 0
        for ln, fr in zip(lines, frees):
            if k > size * BAR_MAX:
                return 0   # тёмная игра, а не полоса
            if fr.sum() < len(fr) * 0.3 or ln[fr].mean() < BAR_PART:
                return k
            k += 1
        return 0
    y0, y1 = edge(dark, free, h), h - edge(dark[::-1], free[::-1], h)
    d2, f2 = dark[y0:y1], free[y0:y1]
    x0, x1 = edge(d2.T, f2.T, w), w - edge(d2.T[::-1], f2.T[::-1], w)
    return x0, y0, x1, y1


def _window(med, face):
    """Границы окна веб-камеры вокруг лица: прямые линии на среднем кадре. Из похожих наборов линий берём тот,
    что даёт обычные пропорции камеры: над окном бывает ещё одна линия — край карты или меню."""
    import cv2

    g = med if med.ndim == 2 else cv2.cvtColor(med, cv2.COLOR_BGR2GRAY)
    ah, aw = g.shape
    fx, fy, fw = face
    e = cv2.dilate(cv2.Canny(g, 25, 75), np.ones((3, 3), np.uint8)) > 0

    def peaks(axis, lo, hi, a, b, border):
        size = aw if axis else ah
        lo, hi, a, b = (int(np.clip(v, 0, m)) for v, m in ((lo, size), (hi, size), (a, aw + ah), (b, aw + ah)))
        out = []
        if hi - lo >= 2:
            sc = (e[a:b, lo:hi].mean(axis=0) if axis else e[lo:hi, a:b].mean(axis=1)).copy()
            for _ in range(5):
                i = int(np.argmax(sc))
                if sc[i] < 0.4:
                    break
                run = [j for j in range(max(0, i - 4), min(len(sc), i + 5)) if sc[j] >= sc[i] - 0.02]
                out.append((lo + float(np.mean(run)), float(sc[i])))
                sc[max(0, i - 5):i + 6] = 0
        if (border == 0 and lo <= fw * 0.4) or (border and size - hi <= fw * 0.4):
            out.append((float(border), 0.6))   # окно стоит вплотную к краю кадра
        return out
    v = (fy - fw * 1.0, fy + fw * 1.2)
    hs = (fx - fw * 1.3, fx + fw * 1.3)
    Ls, Rs = peaks(1, fx - fw * 5, fx - fw * 0.8, *v, 0), peaks(1, fx + fw * 0.8, fx + fw * 5, *v, aw)
    Ts, Bs = peaks(0, fy - fw * 3.2, fy - fw * 0.7, *hs, 0), peaks(0, fy + fw * 0.8, fy + fw * 3.5, *hs, ah)
    best, score = None, 1.9
    for L, a in Ls:
        for R, b in Rs:
            for T, c in Ts:
                for B, d in Bs:
                    w, h = R - L, B - T
                    if not (fw * 2 <= w <= aw * 0.6 and fw * 1.5 <= h <= ah * 0.7 and 0.8 <= w / h <= 2.6):
                        continue
                    r = w / h
                    sc = a + b + c + d + max(0.8 * np.exp(-((r / 1.778 - 1) / 0.03) ** 2),
                                             0.4 * np.exp(-((r / 1.333 - 1) / 0.03) ** 2))
                    if sc > score:
                        best, score = (L, T, R, B), sc
    if not best:
        return None
    L, T, R, B = best
    L, T = L + (2 if L > 1 else 0), T + (2 if T > 1 else 0)
    R, B = R - (2 if R < aw - 1 else 0), B - (2 if B < ah - 1 else 0)
    return L / aw, T / ah, (R - L) / aw, (B - T) / ah


def _camera(clip: Path, segs, fps):
    """Окно веб-камеры в обычном кадре (доли) и средний кадр. Смотрим только неприближенные отрезки."""
    spans = [(s["a"] / fps, s["b"] / fps) for s in segs if s["plain"]]
    if not spans:
        return None, None, None, []
    idx = [int(x) for s in segs if s["plain"]
           for x in np.linspace(s["a"] + 1, s["b"] - 2, max(2, min(24, (s["b"] - s["a"]) // 20)))]
    imgs = list(_grab(clip, idx).values())
    if not imgs:
        return None, None, None, []
    med = np.median(np.stack(imgs), axis=0).astype(np.uint8)
    every, aw, ah = gamecam.analyze(clip)
    samples = [s for s in every if any(a <= s["t"] < b for a, b in spans)]
    cam = gamecam.find_facecam(samples, aw, ah)
    if not cam:
        return None, med, None, every
    pts = np.array([f for s in samples for f in s["faces"] if f[2] < aw * 0.16])
    k = FW / aw
    face = tuple(float(v) * k for v in (np.median(pts[:, 0] + pts[:, 2] / 2), np.median(pts[:, 1] + pts[:, 3] / 2),
                                        np.median(pts[:, 2])))
    r = _window(med, face)
    # лицо без рамки — это портрет героя или приближенная миникарта, а не окно веб-камеры
    return r, med, face, every


# ---------- раскладка ----------
# прямоугольники — (x0, y0, x1, y1) в пикселях исходника, обычный кадр

def _cross(a, b):
    r = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return r if r[2] > r[0] and r[3] > r[1] else (0.0, 0.0, 0.0, 0.0)


def _area(r):
    return (r[2] - r[0]) * (r[3] - r[1])


def _fit(v, aspect, at):
    """Самый большой прямоугольник этих пропорций внутри v, как можно ближе центром к at."""
    w = min(v[2] - v[0], (v[3] - v[1]) * aspect)
    h = w / aspect
    x = float(np.clip(at[0] - w / 2, v[0], v[2] - w))
    y = float(np.clip(at[1] - h / 2, v[1], v[3] - h))
    return x, y, x + w, y + h


def _place(v, busy, aspect, at):
    """То же, но мимо окна камеры busy: справа, слева, над или под ним — где крупнее и ближе к герою."""
    whole = _fit(v, aspect, at)
    b = _cross(v, busy) if busy else None
    if not b or not _area(b) or not _area(_cross(whole, b)):
        return whole
    best, score = None, 0.0
    for r in ((b[2], v[1], v[2], v[3]), (v[0], v[1], b[0], v[3]), (v[0], v[1], v[2], b[1]), (v[0], b[3], v[2], v[3])):
        if r[2] - r[0] < 8 or r[3] - r[1] < 8:
            continue
        f = _fit(r, aspect, at)
        off = np.hypot(at[0] - np.clip(at[0], f[0], f[2]), at[1] - np.clip(at[1], f[1], f[3]))
        sc = _area(f) / (1 + 3 * off / (v[2] - v[0]))
        if sc > score:
            best, score = f, sc
    if best and _area(best) >= 0.3 * _area(whole):
        return best
    # мимо не помещается: тот же размер, но подальше от окна камеры
    spots = [_fit(v, aspect, (x, y)) for x in (at[0], v[0], v[2]) for y in (at[1], v[1], v[3])]
    return min(spots, key=lambda r: (round(_area(_cross(r, b)) / _area(whole), 2),
                                     np.hypot(r[0] - whole[0], r[1] - whole[1])))


def _view(t, k, sw, sh):
    """Какая часть обычного кадра видна на экране при наезде t."""
    s, x, y = t[0], t[1] * k, t[2] * k
    return -x / s, -y / s, (sw - x) / s, (sh - y) / s


def plan(clip: Path, src_w: int, src_h: int, content: str = "mlbb") -> dict | None:
    """Раскладка клипа. None — веб-камеры нет, такой клип собирает gamecam."""
    cam = None
    for rank in range(3):   # стример мог приблизить кадр надолго: тогда обычный — следующий по длине
        got = _scenes(clip, rank)
        if not got:
            break
        segs, fps, n = got
        cam, med, face, samples = _camera(clip, segs, fps)
        if cam:
            break
    if not cam:
        return None
    k = src_w / FW
    C = (cam[0] * src_w, cam[1] * src_h, (cam[0] + cam[2]) * src_w, (cam[1] + cam[3]) * src_h)
    A = tuple(v * k for v in active(med, (C[0] / k, C[1] / k, (C[2] - C[0]) / k, (C[3] - C[1]) / k)))
    fx, fy = face[0] * k, face[1] * k
    cam_h = int(np.clip(round(W * (C[3] - C[1]) / (C[2] - C[0]) / 2) * 2, CAM_MIN, CAM_MAX))
    hero = ((A[0] + A[2]) / 2, (A[1] + A[3]) / 2)   # в MLBB и PUBG свой герой всегда в середине
    shots = []
    for s in segs:
        at = hero
        if content not in ("mlbb", "pubg"):   # в остальных играх — туда, где движение
            mx = [m["mx"] for m in samples if m["mx"] is not None and s["a"] <= m["t"] * fps < s["b"]]
            if mx:
                at = ((hero[0] + float(np.median(mx)) / gamecam.AW * src_w) / 2, hero[1])
        t0, t1 = s["t0"], s["t1"]
        seg = [m for m in samples if s["a"] <= m["t"] * fps < s["b"]]
        q = src_w / gamecam.AW
        if not t0 and seg:   # сменилась картинка игры, а лицо в том же окне — камера на месте
            same_face = [m for m in seg if any(abs((f[0] + f[2] / 2) * q - fx) < face[2] * k
                                               and abs((f[1] + f[3] / 2) * q - fy) < face[2] * k
                                               and 0.6 < f[2] * q / (face[2] * k) < 1.6 for f in m["faces"])]
            if len(same_face) >= len(seg) * 0.5:
                t0 = t1 = (1.0, 0.0, 0.0)
        if not t0:   # стример переключил сцену: камеры на прежнем месте нет
            if s["b"] - s["a"] < fps * 0.3 and shots:   # пара кадров перехода
                shots[-1]["b"] = s["b"]
                continue
            t0 = t1 = (1.0, 0.0, 0.0)
            full = (0.0, 0.0, float(src_w), float(src_h))
            big = [f for m in seg for f in m["faces"] if f[2] > gamecam.AW * 0.07]
            if big and len(big) >= len(seg) * 0.5:
                bx, by, bw = (float(np.median([f[i] + (f[i + 2] / 2 if i < 2 else 0) for f in big])) * q for i in range(3))
                top = _fit(_cross(full, (bx - bw * 3, by - bw * 1.5, bx + bw * 3, by + bw * 2.2)), W / cam_h, (bx, by))
                panels = [(0, cam_h, top), (cam_h + STRIP, H - cam_h - STRIP,
                                            _place(full, top, W / (H - cam_h - STRIP), at))]
            else:
                panels = [(0, H, _fit(full, W / H, at))]
            shots.append({"a": s["a"], "b": s["b"], "t0": t0, "t1": t1, "bar": cam_h, "panels": panels, "kind": "scene"})
            continue
        frame = (0.0, 0.0, float(src_w), float(src_h))
        seen = _cross(_view(t0, k, src_w, src_h), _view(t1, k, src_w, src_h)) \
            if (t0, t1) != ((1.0, 0.0, 0.0),) * 2 else frame   # сдвиг без приближения тоже открывает пустой край
        V, face_box = _cross(seen, A), _cross(seen, C)
        kind = "plain"
        if s["zoom"]:
            kind = "face" if _area(face_box) >= 0.8 * _area(C) else "game"
        ch = CAM_BIG if kind == "face" else cam_h
        gh = H - ch - STRIP
        if kind in ("plain", "face"):
            panels = [(0, ch, _fit(face_box, W / ch, (fx, fy + (C[3] - C[1]) * 0.08))),
                      (ch + STRIP, gh, _place(V, C, W / gh, at))]
        else:   # лица не видно: показываем то, что приблизил стример
            z = [(-t[1] / (t[0] - 1) * k, -t[2] / (t[0] - 1) * k) for t in (t0, t1) if t[0] > 1.02] or [at]
            foc = tuple(float(np.clip(np.mean([p[i] for p in z]), V[i], V[i + 2])) for i in (0, 1))
            if 0.25 < foc[0] / src_w < 0.8:   # то, ради чего приближали, — посередине видимого
                panels = [(0, H, _place(V, C, W / H, ((V[0] + V[2]) / 2, (V[1] + V[3]) / 2)))]
            else:   # приближен край — миникарта: она сверху, бой снизу
                wide = (V[2] - V[0]) * 0.52
                box = (V[0], V[1], V[0] + wide, V[3]) if foc[0] < src_w / 2 else (V[2] - wide, V[1], V[2], V[3])
                panels = [(0, ch, _fit(box, W / ch, foc)), (ch + STRIP, gh, _place(V, C, W / gh, at))]
        shots.append({"a": s["a"], "b": s["b"], "t0": t0, "t1": t1, "bar": ch, "panels": panels, "kind": kind})
    same = lambda a, b: a["kind"] == b["kind"] == "plain" and a["panels"] == b["panels"]
    merged = []
    for s in shots:
        if merged and same(merged[-1], s):
            merged[-1]["b"] = s["b"]
        else:
            merged.append(s)
    return {"layout": "editor", "shots": merged, "fps": fps, "frames": n, "cam_h": cam_h, "bar_h": STRIP, "k": k,
            "ai": False, "bars": [(round(s["a"] / fps, 3), round(s["b"] / fps, 3), s["bar"]) for s in merged]}


# ---------- сборка ----------

def _compose(f, i, s, k):
    import cv2

    out = np.zeros((H, W, 3), np.uint8)
    p = (i - s["a"]) / max(1, s["b"] - s["a"] - 1)
    sc, tx, ty = (a + (b - a) * p for a, b in zip(s["t0"], s["t1"]))
    for y, h, r in s["panels"]:
        z = (r[2] - r[0]) * sc / W   # пикселей исходника на пиксель клипа
        if s["t0"] == s["t1"] == (1.0, 0.0, 0.0):   # кадр стоит — обычное увеличение вчетверо быстрее
            x0, y0, x1, y1 = (int(round(v)) for v in r)
            cv2.resize(f[y0:y1, x0:x1], (W, h), dst=out[y:y + h], interpolation=cv2.INTER_CUBIC)
            continue
        M = np.float32([[z, 0, r[0] * sc + tx * k + z / 2 - 0.5], [0, z, r[1] * sc + ty * k + z / 2 - 0.5]])
        cv2.warpAffine(f, M, (W, h), dst=out[y:y + h], flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                       borderMode=cv2.BORDER_REPLICATE)
    out[s["bar"]:s["bar"] + STRIP] = (14, 10, 10)
    return out


def render(clip: Path, out: Path, ass_name: str, lay: dict, src_w: int, src_h: int):
    """Кадры клипа → раскладка → субтитры и ник поверх (ASS) → файл со звуком клипа."""
    size, cwd = src_w * src_h * 3, clip.parent
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-i", clip.name, "-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                           stdout=subprocess.PIPE, cwd=cwd, bufsize=size)
    with open(cwd / "editor.log", "wb") as err:
        en = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}",
                               "-r", f"{lay['fps']:.6f}", "-i", "-", "-i", clip.name, "-filter_complex",
                               f"[0:v]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{ass_filter(ass_name)},"
                               f"fps={_media.FPS}[v]", "-map", "[v]", "-map", "1:a:0?", *enc.MID, *enc.MID_A,
                               "-movflags", "+faststart", out.name], stdin=subprocess.PIPE, stderr=err, cwd=cwd)
        i = 0
        try:
            for s in lay["shots"]:
                while i < s["b"]:
                    buf = dec.stdout.read(size)
                    if len(buf) < size:
                        break
                    en.stdin.write(_compose(np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3), i, s, lay["k"]))
                    i += 1
        except OSError as e:   # кодировщик закрылся раньше — причина в его журнале
            log.warning("editor: %s", e)
        finally:
            dec.stdout.close()
            dec.kill()
            dec.wait()
            try:
                en.stdin.close()
            except OSError:
                pass
            code = en.wait()
    if code or i < lay["frames"] - 3:
        raise RuntimeError(f"сборка кадра: код {code}, кадров {i} из {lay['frames']}: "
                           + (cwd / "editor.log").read_text(encoding="utf-8", errors="replace")[-400:])
