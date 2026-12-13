"""🧪 Тест-нарезка: присланный файл или ссылка монтируется полностью, по текущим настройкам
(нарезка, субтитры, эффекты, музыка, эдит про героя у фильма), и готовый клип приходит в Telegram.
Но это проба: клип никуда не выкладывается и нигде не запоминается — без кампаний стримеров,
без очереди YouTube, без недельной подборки, без проверки дублей и без истории «уже резал».
К клипу — замеры по самому готовому файлу: длина, громкость речи и пауз между репликами
(там слышна фоновая музыка), громкость эдита в конце, какие куски оригинала взяты.

Здесь только логика без Telegram, чтобы её можно было проверить тестами (tests/test_testrun.py).
"""
import re
import subprocess
import time
from pathlib import Path

import numpy as np

TEST_RE = re.compile(r"(?<![\w/])(?:тест|test)(?![\w])", re.IGNORECASE)
PRESETS = {"auto": "🤖 Авто", "mlbb": "⚔️ MLBB", "pubg": "🔫 PUBG", "movie": "🎥 Фильм"}
PENDING_TTL = 30 * 60   # «/test» ждёт файл полчаса, дальше видео режется как обычно
DEFAULT_CLIPS = 1       # проба — один клип, если в подписи не указано число: на слабом ПК быстрее

PENDING: dict[int, dict] = {}   # uid → {"over": {...}, "t": время}


def wants_test(text: str) -> bool:
    """«тест», «test mlbb», «фильм тест» в подписи к файлу или в сообщении со ссылкой."""
    return bool(TEST_RE.search(text or ""))


def preset_over(content: str) -> dict:
    """Пресет пробы → настройки только для этого видео (как «mlbb»/«фильм» в подписи)."""
    if content in ("mlbb", "pubg", "movie"):
        return {"content": content, "content_lock": 1}
    return {}


def preset_from_args(args: str) -> str | None:
    """«/test mlbb» → mlbb; «/test фильм» → movie; «/test» → None (спросить кнопками)."""
    t = (args or "").lower()
    if re.search(r"mlbb|млбб|mobile ?legends", t):
        return "mlbb"
    if re.search(r"pubg|пабг|пубг", t):
        return "pubg"
    if re.search(r"фильм|кино|movie|film|сериал", t):
        return "movie"
    if re.search(r"авто|auto", t):
        return "auto"
    return None


def arm(uid: int, content: str = "auto", now: float | None = None):
    """Следующий файл или ссылка от этого человека — проба."""
    PENDING[uid] = {"over": preset_over(content), "content": content, "t": time.time() if now is None else now}


def take(uid: int, now: float | None = None) -> dict | None:
    """Забрать ожидание пробы (одно на одно видео). None — пробу не просили или она устарела."""
    p = PENDING.pop(uid, None)
    if not p or (time.time() if now is None else now) - p["t"] > PENDING_TTL:
        return None
    return {**p["over"], "test": 1}


def disarm(uid: int) -> bool:
    return PENDING.pop(uid, None) is not None


def sanitize(st: dict, clips_given: bool = False) -> dict:
    """Настройки пробы: всё, что меняет сам монтаж, — как у тебя; всё, что выкладывает или запоминает, — выключено."""
    st = {**st, "_camps": {}, "camp_id": "", "camp_label": "", "camp_tags": "", "camp_min": 0, "camp_req": {},
          "camp_max": 0, "_test": True,
          "confirm": "off"}            # кадры на выбор — это уже не проба «прислал — получил»
    if st.get("pick") == "top":        # «Топ-5» — отдельный режим с кнопками после; в пробе — лучшие моменты
        st["pick"] = "best"
    if not clips_given or not int(st.get("clips") or 0):   # «0 = все клипы» в пробе не нужно
        st["clips"] = DEFAULT_CLIPS
    return st


# ---------- замеры по готовому клипу ----------

def _decode(path: Path, sr: int = 16000) -> np.ndarray:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
                        "-ar", str(sr), "-f", "f32le", "-"], capture_output=True, timeout=300)
    return np.frombuffer(r.stdout, dtype=np.float32)


def lufs(path: Path) -> float | None:
    """Общая громкость клипа (как считает YouTube), LUFS."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True, errors="replace", timeout=300)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    return float(m[-1]) if m else None


def _db(power: np.ndarray) -> float | None:
    if not len(power):
        return None
    p = float(np.mean(power))
    return round(10 * np.log10(p), 1) if p > 1e-12 else -120.0


def measure(path: Path, speech: list, body_end: float | None = None, margin: float = 0.3,
            frame: float = 0.05, sr: int = 16000) -> dict:
    """Громкость (dBFS, средняя мощность) под речью, в паузах между репликами и в эдите после body_end.
    speech — куски с репликами во времени готового клипа. Паузы берутся с отступом margin от реплик,
    чтобы хвосты слов не попадали в «музыку»."""
    a = _decode(path, sr)
    n = int(sr * frame)
    if len(a) < n:
        return {"dur": round(len(a) / sr, 2), "speech_db": None, "pause_db": None, "edit_db": None,
                "speech_s": 0.0, "pause_s": 0.0, "audio": False}
    k = len(a) // n
    power = (a[:k * n].reshape(k, n).astype(np.float64) ** 2).mean(axis=1)
    t = (np.arange(k) + 0.5) * frame
    dur = len(a) / sr
    end = dur if body_end is None else min(dur, body_end)
    in_speech = np.zeros(k, bool)
    near = np.zeros(k, bool)
    for s, e in speech or []:
        in_speech |= (t >= s) & (t <= e)
        near |= (t >= s - margin) & (t <= e + margin)
    body = t < end
    sp, pa, ed = power[in_speech & body], power[~near & body], power[t >= end]
    return {"dur": round(dur, 2), "speech_db": _db(sp), "pause_db": _db(pa), "edit_db": _db(ed),
            "speech_s": round(len(sp) * frame, 1), "pause_s": round(len(pa) * frame, 1),
            "edit_s": round(len(ed) * frame, 1), "audio": True}


# ---------- отчёт ----------

def _mmss(x: float) -> str:
    x = max(0.0, float(x))
    h, rest = divmod(int(x), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _db_txt(v) -> str:
    return "—" if v is None else f"{v:.0f} dB"


def report_text(r: dict, m: dict | None, preset: str, elapsed: float | None = None, loud: float | None = None) -> str:
    """Короткий отчёт пробы. r — результат pipeline.render (с полем applied), m — measure()."""
    ap = r.get("applied") or {}
    lines = [f"🧪 <b>Тест {r.get('index', 1)}/{r.get('total', 1)}</b> · {PRESETS.get(preset, preset)}"]
    dur = r.get("dur") or (m or {}).get("dur")
    if dur:
        lines.append(f"⏱ Длина: {float(dur):.1f} с")
    spans = r.get("spans") or []
    if spans:
        lines.append("🎞 Сцены из оригинала: " + ", ".join(f"{_mmss(a)}–{_mmss(b)}" for a, b in spans))
    else:
        lines.append(f"🎞 Кусок оригинала: {_mmss(r.get('start', 0))}–{_mmss(r.get('end', 0))}")
    n = ap.get("subs", 0)
    lines.append(f"💬 Субтитры: {'да, ' + str(n) + ' строк' if n else 'нет'}"
                 + (f" ({ap['subs_lang']})" if n and ap.get("subs_lang") else ""))
    if ap.get("cut_pauses"):
        lines.append(f"✂️ Паузы вырезаны: −{ap['cut_pauses']:.1f} с")
    if ap.get("fx"):
        lines.append("💥 Эффекты на моментах: да")
    if ap.get("teaser"):
        lines.append("⏪ Тизер в начале: да")
    mus = ap.get("music")
    lines.append("🎵 Музыка: " + (mus if mus else "нет"))
    if "hero" in ap:
        lines.append("🦸 Эдит про героя в конце: " + (f"да, {ap['hero']:.1f} с" if ap["hero"] else "не вышел "
                                                      "(крупных планов не нашлось)"))
    if m and m.get("audio"):
        sp, pa = m.get("speech_db"), m.get("pause_db")
        what = "музыка" if mus else "фон"   # без музыки в паузах только фон сцены — так и пишем
        lines.append(f"🔊 Речь: {_db_txt(sp)} · паузы ({'там музыка' if mus else 'музыки нет, фон'}): {_db_txt(pa)}"
                     + (f" · {what} тише речи на {sp - pa:.0f} dB" if sp is not None and pa is not None and sp > pa
                        else (" · ⚠️ в паузах громче, чем под речью" if sp is not None and pa is not None else "")))
        if m.get("edit_db") is not None and m.get("edit_s"):
            lines.append(f"🔊 Эдит в конце: {_db_txt(m['edit_db'])}")
        if sp is None:
            lines.append("🔊 Речи в клипе не нашёл — замер только общей громкости")
    elif m is not None:
        lines.append("🔇 В клипе нет звука")
    if loud is not None:
        lines.append(f"📏 Общая громкость: {loud:.1f} LUFS (YouTube выравнивает к −14)")
    if elapsed:
        lines.append(f"⌛ Монтаж занял: {_mmss(elapsed)}")
    lines.append("Никуда не выложено и не сохранено.")
    return "\n".join(lines)
