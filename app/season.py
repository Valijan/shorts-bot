"""Нарезка целого сезона одним файлом: деление на части примерно по часу и выбор одного героя по фото.

Каждая часть режется как отдельное видео (pipeline.choose), поэтому правила выбора сцен здесь не повторяются.
Вопрос «про кого резать» задаётся до долгого разбора; отложенная задача лежит в data/heroes и переживает перезапуск."""
import json
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path

import numpy as np

from . import config as cfg

log = logging.getLogger(__name__)

PART = 3600.0            # часть — примерно час
PAD = 90.0               # перекрытие соседних частей: сцена на границе не пропадает
MIN_DUR = 90 * 60        # короче — это серия или фильм, режем как обычно
AUTO_DUR = 4 * 3600      # фильм длиннее — сезон и без подписи
PER_HOUR = 10
HERO_SHARE = 0.25        # герой должен быть хотя бы в четверти отрезков сцены
HERO_SIM = 0.5           # тот же порог, что и в outro (свой ≈ 0.75–0.85, чужой ≈ 0.3)
MAX_FACES = 5000         # больше лиц для поиска героев не нужно
HOLD_DAYS = 14
ROOT = cfg.DATA_DIR / "heroes"


# ---------- подпись ----------

def parse(t: str) -> int | None:
    """«сезон», «сезон 5», «2 сезон 10», «весь сезон» → сколько сцен брать с часа; None — подпись не про сезон.
    Кроме числа и служебных слов в подписи ничего быть не должно: «сезон охоты», «2 сезон 5 серия»,
    «новый сезон pubg» — не команда."""
    t = " ".join(re.sub(r"[.,!—–-]+(?=\s|$)", " ", t.lower()).split())
    m = re.fullmatch(r"(?:сериал |фильм )?(?:\d{1,2}(?:-?[а-я]{1,2})? |весь |целый )?сезон(?: (?:до |по )?(\d{1,2}))?"
                     r"(?: (?:сцен\w*|клип\w*|ролик\w*|(?:с|на|в) (?:каждого |1 )?час\w*))*", t)
    if not m:
        return None
    n = int(m.group(1) or 0)
    return n if 1 <= n <= 20 else PER_HOUR


# ---------- части по часу ----------

def parts(dur: float) -> list[tuple[float, float]]:
    """Равные части примерно по часу: 6:34 → 7 частей по 56 минут."""
    n = max(1, int(np.ceil(dur / PART - 0.25)))
    return [(dur * i / n, dur * (i + 1) / n) for i in range(n)]


def _shift_clip(c: dict, d: float) -> dict:
    c = {**c, "start": c["start"] + d, "end": c["end"] + d}
    if c.get("beats"):
        c["beats"] = [(s + d, e + d, r) for s, e, r in c["beats"]]
    if c.get("climax"):
        c["climax"] = (c["climax"][0] + d, c["climax"][1] + d)
    if c.get("cliff"):
        c["cliff"] = [t + d for t in c["cliff"]]
    return c


def slice_analysis(A: dict, a: float, b: float) -> dict:
    """Анализ куска [a, b] как отдельного видео: время с нуля."""
    a = float(int(a))   # посекундные ряды режем ровно по секунде
    i, j = int(a), int(np.ceil(b))
    out = {**A, "dur": b - a, "t0": a,
           "cuts": [t - a for t in A.get("cuts") or [] if a < t < b],
           "events": [{**e, "t": e["t"] - a} for e in A.get("events") or [] if a <= e["t"] < b],
           "segments": [{**s, "s": s["s"] - a, "e": s["e"] - a,
                         "words": [{**w, "s": w["s"] - a, "e": w["e"] - a} for w in s.get("words") or []]}
                        for s in A.get("segments") or [] if s["s"] >= a and s["e"] <= b]}
    for k in ("score", "loud", "motion"):
        v = np.asarray(A.get(k) if A.get(k) is not None else [])
        out[k] = v[i:j] if len(v) > i + 1 else np.zeros(1)
    if A.get("hero_t") is not None:
        out["hero_t"] = [t - a for t in A["hero_t"] if a <= t < b]
    return out


def _cut_spans(spans, a: float, b: float) -> list[tuple[float, float]]:
    return [(max(s, a) - a, min(e, b) - a) for s, e in spans if e > a and s < b]


def fit_minutes(clips: list[dict], cap: float, clip_len, one: bool = True) -> list[dict]:
    """Сильнейшие сцены, пока влезают в cap секунд (0 — без лимита). one — хотя бы одна остаётся всегда."""
    if not cap:
        return clips
    out, total = [], 0.0
    for c in sorted(clips, key=lambda c: -float(c.get("score") or 0)):
        d = clip_len(c)
        if (out or not one) and total + d > cap:
            continue
        out.append(c)
        total += d
    return out


def choose(A: dict, st: dict, per_hour: int, sent=(), prev=(), progress=lambda s: None, sent_len=()) -> list[dict]:
    """Лучшие сцены каждой части. sent — уже отправленные до перезапуска (sent_len — их полная длина: у сюжетного
    ролика sent хранит только главный кусок), prev — нарезанные из файла раньше."""
    from . import pipeline
    cap = float(st.get("kino_cap", 5) or 0) * 60
    out, used, ps = [], list(sent), parts(A["dur"])
    for k, (a, b) in enumerate(ps, 1):
        progress(f"🎯 Выбираю сцены: часть {k} из {len(ps)}…")
        done = [max(e - s, float(sent_len[i]) if i < len(sent_len) else pipeline.MOVIE_MAX)
                for i, (s, e) in enumerate(sent) if a <= s < b]
        n = per_hour - len(done)
        left = cap - sum(done) if cap else 0.0
        if n <= 0 or (cap and done and left < 60):
            continue
        lo, hi = float(int(max(0.0, a - PAD))), min(A["dur"], b + PAD)
        sub = slice_analysis(A, lo, hi)
        got = pipeline.choose(sub, st, n, _cut_spans(used, lo, hi), None, _cut_spans(prev, lo, hi))
        got = [_shift_clip(c, lo) for c in fit_minutes(got, left, pipeline.clip_len, not done)]
        out += got
        used += [s for c in got for s in pipeline._spans(c)]
    return sorted(out, key=lambda c: c["start"])


# ---------- герой ----------

def hero_text(hero_t, limit: int = 120) -> str:
    """Подсказка для ИИ: в какие секунды выбранный герой в кадре."""
    spans: list[list[float]] = []
    for t in sorted(hero_t):
        if spans and t - spans[-1][1] <= 20:
            spans[-1][1] = t
        else:
            spans.append([t, t])
    spans = sorted(sorted(spans, key=lambda s: s[0] - s[1])[:limit])
    return ("ГЛАВНОЕ УСЛОВИЕ: нарезка только про ОДНОГО персонажа. Его лицо в кадре в эти секунды: "
            + ", ".join(f"{a:.0f}-{b + 3:.0f}" for a, b in spans)
            + ". Бери только сцены, где он — главный участник: говорит, действует, решает. "
              "Сцены без него не предлагай; если сильных сцен с ним мало — верни меньше роликов.")


def hero_share(spans, hero_t, step: float) -> float:
    """Доля отрезков сцены (по step секунд), где герой был в кадре."""
    cells = hit = 0
    for a, b in spans:
        n = max(1, int(np.ceil((b - a) / step)))
        w = (b - a) / n
        have = {min(n - 1, int((t - a) / w)) for t in hero_t if a <= t < b}
        cells += n
        hit += len(have)
    return hit / cells if cells else 0.0


def with_hero(clips: list[dict], A: dict) -> list[dict]:
    from . import pipeline
    step = float(A.get("hero_step") or 10)
    return [c for c in clips if hero_share(pipeline._spans(c), A["hero_t"], step) >= HERO_SHARE]


def find_heroes(faces: list[dict], n: int = 4) -> tuple[list[dict], float]:
    """Кто чаще всех в кадре: [{"feat", "t": [секунды], "best": лицо покрупнее}], шаг по времени."""
    from .outro import _cluster
    faces = [f for f in faces if f.get("feat") is not None]
    if not faces:
        return [], 10.0
    times = np.array(sorted({f["t"] for f in faces}))
    gap = float(np.median(np.diff(times))) if len(times) > 1 else 5.0
    step = float(np.clip(gap * 2, 10, 30))
    pool = faces
    if len(pool) > MAX_FACES:   # равномерно по сезону, а не только крупные планы первых серий
        pool = pool[::int(np.ceil(len(pool) / MAX_FACES))]
    groups = sorted(_cluster(pool), key=lambda c: -len(c[1]))[:40]
    merged: list[list] = []
    for feat, dets in groups:   # один актёр в разном свете — две группы, сводим вместе
        for g in merged:
            if float(np.dot(g[0], feat)) > HERO_SIM:
                m = g[0] * len(g[1]) + feat * len(dets)
                g[0], g[1] = m / (np.linalg.norm(m) + 1e-9), g[1] + dets
                break
        else:
            merged.append([feat, dets])
    feats = np.array([f["feat"] for f in faces])
    out = []
    for feat, dets in merged:
        t = sorted({round(faces[i]["t"], 1) for i in np.where(feats @ feat > HERO_SIM)[0]})
        if len({int(x // 60) for x in t}) >= 3:   # мелькнул на минуту — не герой
            # фото для кнопки: самое типичное лицо, а не самое крупное — крупные часто тёмные и в пол-лица
            clear = [d for d in dets if 0.08 <= d["w"] <= 0.25] or dets
            out.append({"feat": feat, "t": t, "best": max(clear, key=lambda d: float(np.dot(d["feat"], feat)))})
    out.sort(key=lambda h: -len(h["t"]))
    return out[:n], step


def photo(src: Path, info: dict, heroes: list[dict], dst: Path) -> Path | None:
    """Одна картинка с лицами героев и номерами."""
    import cv2
    size, tiles = 360, []
    W, H = int(info["w"]), int(info["h"])
    for k, h in enumerate(heroes, 1):
        f = h["best"]
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{f['t']:.3f}", "-i", str(src), "-frames:v", "1",
                            "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                           capture_output=True, timeout=120)
        tile = np.zeros((size, size, 3), np.uint8)
        if len(r.stdout) >= W * H * 3:
            fr = np.frombuffer(r.stdout[:W * H * 3], np.uint8).reshape(H, W, 3)
            side = int(min(W, H, max(f["w"] * W, f["h"] * H) * 1.8))
            x = int(np.clip(f["x"] * W - side / 2, 0, W - side))
            y = int(np.clip(f["y"] * H - side / 2, 0, H - side))
            tile = cv2.resize(fr[y:y + side, x:x + side], (size, size), interpolation=cv2.INTER_AREA)
        cv2.rectangle(tile, (0, 0), (70, 70), (0, 0, 0), -1)
        cv2.putText(tile, str(k), (16, 54), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (255, 255, 255), 4, cv2.LINE_AA)
        tiles.append(tile)
    ok, buf = cv2.imencode(".jpg", np.hstack(tiles)) if tiles else (False, None)
    if not ok:
        return None
    dst.write_bytes(buf.tobytes())
    return dst


# ---------- отложенная задача ----------

def hold(job: dict, heroes: list[dict], step: float) -> str:
    ROOT.mkdir(parents=True, exist_ok=True)
    for f in ROOT.glob("*.json"):
        if time.time() - f.stat().st_mtime > HOLD_DAYS * 86400:
            f.unlink(missing_ok=True)
    key = uuid.uuid4().hex[:8]
    (ROOT / f"{key}.json").write_text(json.dumps(
        {"job": job, "step": step, "asked": True,
         "heroes": [{"feat": [round(float(x), 5) for x in h["feat"]], "t": h["t"]} for h in heroes]},
        ensure_ascii=False), encoding="utf-8")
    return key


def load(key: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{8}", key or ""):
        return None
    try:
        return json.loads((ROOT / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def take(key: str) -> dict | None:
    """Задача после нажатия кнопки. Второе нажатие её не вернёт: сезон не режется дважды."""
    d = load(key)
    if not d or not d.get("asked"):
        return None
    (ROOT / f"{key}.json").write_text(json.dumps({**d, "asked": False}, ensure_ascii=False), encoding="utf-8")
    return d["job"]


def apply_hero(A: dict, ref) -> bool:
    """Выбранный герой → в анализ. ref — [ключ, номер] из задачи."""
    d = load(ref[0]) if ref else None
    if not d or not 0 <= int(ref[1]) < len(d["heroes"]):
        return False
    h = d["heroes"][int(ref[1])]
    A.update(hero_t=h["t"], hero_step=d["step"], hero_feat=h["feat"])
    return True
