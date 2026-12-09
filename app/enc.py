"""Качество видео: единые настройки кодека.

Раньше каждый шаг (вырезка → паузы → кадр → эффекты → тизер → петля → полоска) пережимал
клип заново с CRF 20–21, и к концу картинка «мылилась». Теперь:
  • промежуточные шаги пишут почти без потерь (MID — CRF 12, звук 320k);
  • в самом конце ОДИН качественный проход finalize(): кодек по профилю, громкость −14 LUFS,
    цвет BT.709, для «Максимум» — 1440×2560 (YouTube чаще жмёт такие ролики кодеком VP9).

Профили:
  fast — живой режим: важна скорость (встроенная графика Intel, если есть, иначе x264 veryfast);
  max  — ночной режим, обычные задачи, дайджест: x264 medium, CRF 18, игры в 60 кадр/с.
"""
import logging
import os
import subprocess
from pathlib import Path

from . import config as cfg

log = logging.getLogger(__name__)

# промежуточные файлы: почти без потерь, быстро
MID = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-pix_fmt", "yuv420p"]
MID_A = ["-c:a", "aac", "-b:a", "320k", "-ar", "48000"]


def _env(name: str, default: str) -> str:
    return os.getenv(name, default).strip() or default


MAX_PRESET = _env("ENC_MAX_PRESET", "medium")   # slow — ещё чище, но в 2 раза дольше на i5
MAX_CRF = _env("ENC_MAX_CRF", "18")
FAST_CRF = _env("ENC_FAST_CRF", "20")
HW = _env("ENC_HW", "auto").lower()             # auto / qsv / off — видеокарта Intel для быстрого профиля
UPSCALE = _env("ENC_UPSCALE", "1") == "1"       # «Максимум»: 9:16 выдаём в 1440×2560
LOUDNESS = _env("ENC_LUFS", "-14")              # громкость как у YouTube/TikTok

_QSV = None


def qsv_ok() -> bool:
    """Есть ли рабочий h264_qsv (встроенная графика Intel). Проверяем один раз реальным запуском."""
    global _QSV
    if _QSV is None:
        _QSV = False
        if HW in ("auto", "qsv"):
            try:
                r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                                    "color=c=black:s=256x256:d=0.2", "-c:v", "h264_qsv", "-f", "null", "-"],
                                   capture_output=True, timeout=30)
                _QSV = r.returncode == 0
            except Exception:
                _QSV = False
            log.info("Intel QuickSync: %s", "есть" if _QSV else "нет — кодирую процессором")
    return _QSV


def profile(st: dict) -> str:
    """Какой профиль у задачи: настройка «Качество» или авто (эфир — быстро, остальное — максимум)."""
    q = st.get("quality", "auto")
    if q in ("fast", "max"):
        return q
    return "fast" if st.get("_live") else "max"


def pick_fps(src_fps: float, content: str, prof: str) -> int:
    """60 кадр/с оставляем играм из 50–60-кадровых исходников (в профиле «Максимум»), остальным 30."""
    if prof == "max" and content in ("mlbb", "pubg", "game") and src_fps >= 49:
        return 60
    return 30


def video_args(prof: str, fps: int, cap_kbps: int = 0) -> list[str]:
    g = str(fps * 2)   # ключевой кадр раз в 2 с — так советует YouTube
    if prof == "fast" and qsv_ok():
        a = ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", FAST_CRF, "-g", g]
    elif prof == "fast":
        a = ["-c:v", "libx264", "-preset", "veryfast", "-crf", FAST_CRF, "-g", g]
    else:
        a = ["-c:v", "libx264", "-preset", MAX_PRESET, "-crf", MAX_CRF, "-profile:v", "high", "-g", g]
    if cap_kbps:   # ограничение размера (обычный Telegram API — до 50 МБ)
        a += ["-maxrate", f"{cap_kbps}k", "-bufsize", f"{cap_kbps * 2}k"]
    return a + ["-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
                "-color_trc", "bt709", "-color_range", "tv"]


def finalize(src: Path, dst: Path, prof: str, fps: int, w: int, h: int, has_audio: bool = True,
             cap_kbps: int = 0, af: str = ""):
    """af — готовый фильтр громкости (двухпроходный замер из pipeline._loud_filter); пусто — однопроходный."""
    """Финальный и единственный «выдающий» проход: размер, резкость, цвет, громкость, кодек."""
    from .media import run   # без цикла импортов

    vf = []
    ow, oh = w, h
    if prof == "max" and UPSCALE and (w, h) == (1080, 1920) and not cap_kbps:
        ow, oh = 1440, 2560
        vf.append(f"scale={ow}:{oh}:flags=lanczos")
        vf.append("unsharp=5:5:0.35:5:5:0")   # чуть резче после увеличения, без «звона»
    vf += [f"fps={fps}", "setsar=1", "scale=out_color_matrix=bt709:out_range=tv", "format=yuv420p"]
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-vf", ",".join(vf),
           *video_args(prof, fps, cap_kbps)]
    if has_audio:
        cmd += ["-map", "0:a:0?", "-af", f"{af or f'loudnorm=I={LOUDNESS}:TP=-1.5:LRA=11'},aresample=48000",
                "-c:a", "aac", "-b:a", "256k" if prof == "max" else "192k", "-ar", "48000"]
    cmd += ["-movflags", "+faststart", str(dst)]
    try:
        run(cmd)
    except RuntimeError:
        if "h264_qsv" not in cmd:
            raise
        global _QSV   # видеокарта отказала посреди работы — дальше только процессор
        _QSV = False
        log.warning("QuickSync failed, falling back to x264")
        finalize(src, dst, prof, fps, w, h, has_audio, cap_kbps, af)
    return ow, oh


def tg_cap_kbps(duration: float) -> int:
    """Без своего Bot API сервера Telegram берёт файлы до 50 МБ — подбираем потолок битрейта."""
    if cfg.BOT_API_URL:
        return 0
    budget = 46 * 8 * 1024   # килобит, с запасом
    return max(1200, min(8000, int(budget / max(duration, 1.0)) - 256))
