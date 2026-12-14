"""Обложка к клипу: кадр с героем крупным планом + 2–4 слова крупно (текст придумывает ИИ, поле cover).

Формат 1080×1920 (обложка Shorts). Кадр берём из самой сцены, нижнюю полосу с вшитыми субтитрами
отрезаем, лицо — в верхней трети, текст — внизу на затемнении, белым с толстой обводкой,
одно слово выделено жёлтым.
"""
import logging
import re
from pathlib import Path

from . import media

log = logging.getLogger(__name__)
W, H = 1080, 1920


def _font() -> str:
    from .outro import _font as f
    return f()


def _lines(text: str, max_chars: int = 12) -> list[str]:
    words = re.sub(r"\s+", " ", text.replace("*", "")).strip().upper().split()
    lines, cur = [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > max_chars:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines[:3]


def cover_text(c: dict) -> str:
    t = (c.get("cover") or "").strip()
    if not t:   # запасной вариант — первые слова заголовка без эмодзи
        t = re.sub(r"[^\w\s!?,.-]", "", c.get("title", "") or "").strip()
        t = " ".join(t.split()[:4])
    return t


def make(src: Path, info: dict, t: float, x: float, y: float, text: str, out: Path,
         area=None, keep: float = 0.82, logos=None) -> Path | None:
    """t — секунда исходника с лучшим кадром героя, x/y — центр лица (доли кадра)."""
    try:
        aw, ah, ax, ay = area or (info["w"], info["h"], 0, 0)   # без чёрных полос
        ch = int(ah * keep) // 2 * 2                            # без полосы субтитров
        cw = min(aw, int(ch * W / H)) // 2 * 2
        cx = int(min(max(x * info["w"] - cw / 2, ax), ax + aw - cw))
        cy = int(min(max(y * info["h"] - ch * 0.30, ay), ay + max(0, int(ah * keep) - ch)))
        from . import delogo
        # чужой логотип замазываем до обрезки (рамки — в координатах исходника)
        vf = [*(delogo.vf(logos).split(",")[:-1]), f"crop={cw}:{ch}:{cx}:{cy}", f"scale={W}:{H}:flags=lanczos",
              "eq=contrast=1.12:saturation=1.15:gamma=1.03", "unsharp=5:5:0.8:5:5:0",
              # затемнение снизу под текст: две полупрозрачные полосы — мягкий переход
              f"drawbox=x=0:y={int(H * 0.55)}:w={W}:h={int(H * 0.45)}:color=black@0.25:t=fill",
              f"drawbox=x=0:y={int(H * 0.68)}:w={W}:h={int(H * 0.32)}:color=black@0.35:t=fill"]
        font = _font()
        lines = _lines(text)
        if font and lines:
            size = 150 if max(len(s) for s in lines) <= 9 else 120
            y0 = int(H * 0.70) - (len(lines) - 1) * int(size * 0.55)
            for i, ln in enumerate(lines):
                tf = out.parent / f"cover_l{i}.txt"   # путь относительный — без экранирования «C:»
                tf.write_text(ln, encoding="utf-8")
                col = "0xFFD400" if i == len(lines) - 1 and len(lines) > 1 else "white"   # последняя строка — жёлтая
                vf.append(f"drawtext=fontfile='{font}':textfile='{tf.name}':fontcolor={col}:"
                          f"fontsize={size}:x=(w-text_w)/2:y={y0 + i * int(size * 1.1)}:"
                          f"borderw={size // 12}:bordercolor=black:shadowx=0:shadowy=6:shadowcolor=black@0.6")
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(src), "-frames:v", "1",
                   "-vf", ",".join(vf), "-q:v", "2", out.name], cwd=out.parent)
        for f in out.parent.glob("cover_l*.txt"):
            f.unlink(missing_ok=True)
        return out if out.exists() else None
    except Exception as e:
        log.warning("cover failed: %s", e)
        return None
