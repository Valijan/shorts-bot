"""Конвейер: анализ видео -> выбор моментов -> монтаж шортсов.

Этапы разделены, чтобы бот мог показать найденные моменты до монтажа,
дорезать «ещё 3» без повторного анализа и собрать «Топ-5».
"""
import logging
import os
import shutil
import subprocess
import json
import re
import time
from pathlib import Path

import numpy as np

from . import ai, cover, delogo, editor, enc, fx, gamecam, media, reframe, review, season, srccache, subs, outro
from . import config as cfg

log = logging.getLogger(__name__)

LENGTHS = {"short": (15, 30), "mid": (30, 45), "long": (45, 59), "scene": (60, 120), "story": (15, 45)}
# игры — история с завязкой и развязкой, 15–45 с; фильмы — одна законченная сцена 60–120 с и, если есть повод, эдит до 6 с.
# YouTube блокирует Shorts длиннее минуты с заявкой Content ID, поэтому без чистой пробы прав весь ролик —
# до 59 с вместе с эдитом (OpenSpec reference-editing).
MOVIE_MAX = 120
SAFE_MAX = 58            # запас на округление кадров
AUTO_LEN = {"mlbb": "story", "pubg": "story", "game": "story", "movie": "scene"}

# Нарезки фильмов: квадратный кадр 1:1 без размытого фона (как у кино-каналов-референсов), паузы не режем.
MOVIE_W, MOVIE_H = 1080, 1080
MOVIE_FORCE = {"jumpcut": "off", "fx": "off", "music": "off", "teaser": "off", "loop": "off",
               "pbar": "off", "title": "off", "review": "off", "mode": "movie"}
# «Кадр: весь экран» — фильм на весь вертикальный экран, крупно по лицам (как у кино-рефов владельца)
MOVIE_FULL_W, MOVIE_FULL_H = 1080, 1920


def movie_size(st: dict) -> tuple[int, int]:
    """Размер кадра нарезки фильма: квадрат 1:1 (по умолчанию) или весь экран 9:16."""
    return (MOVIE_FULL_W, MOVIE_FULL_H) if st.get("kino_frame") == "full" else (MOVIE_W, MOVIE_H)


def clip_len(c: dict) -> float:
    """Длина ролика: у сюжетного — сумма кусков, у обычного — конец минус начало."""
    if c.get("beats"):
        return sum(b[1] - b[0] for b in c["beats"])
    return c["end"] - c["start"]


# промежуточный кодек кино: почти без потерь; лимит Telegram 50 МБ соблюдает финальный проход (enc.finalize)
MOVIE_ENC = enc.MID
# цвет как у референса: контрастнее, холоднее (бирюзовые тени), чуть резче
MOVIE_POST = ("eq=contrast=1.08:saturation=1.08,"
              "colorbalance=rs=-0.03:bs=0.05:bm=0.03:rh=0.02,unsharp=5:5:0.6:5:5:0")

# Длинную сцену делим, только если ИИ назвал место, где повисает вопрос; части — от PART_MIN до MOVIE_MAX.
PART_MIN = 30.0


def _words_in(segments, a, b):
    return sorted((w["s"], w["e"], w["w"]) for s in segments for w in (s.get("words") or [])
                  if w["e"] > a and w["s"] < b)


def split_scene(c, segments) -> list[dict]:
    """Длинная сцена с открытыми вопросами (cliff) → части, каждая кроме последней обрывается на вопросе.
    Любая другая сцена остаётся целой."""
    a, b = c["start"], c["end"]
    ends = [s["e"] for s in segments if a < s["e"] < b]
    pts = [a]
    for t in c.get("cliff") or []:
        near = [e + 0.1 for e in ends if abs(e - t) <= 3]   # не посреди фразы
        pts.append(min(near, key=lambda x: abs(x - t)) if near else t)
    pts.append(b)
    if len(pts) == 2 or not all(PART_MIN - 5 <= y - x <= MOVIE_MAX for x, y in zip(pts, pts[1:])):
        c = {k: v for k, v in c.items() if k != "cliff"}
        if b - a > MOVIE_MAX:   # границы уехали, делить нельзя: оставляем развязку
            c["start"] = next((s["s"] for s in segments if b - MOVIE_MAX <= s["s"] < b), b - MOVIE_MAX)
        return [c]
    series = f"{int(a)}-{int(b)}-{abs(hash((a, b, c.get('title', '')))) % 10000:04d}"
    return [{**c, "start": s, "end": e, "part": k, "parts": len(pts) - 1, "series": series,
             "scene_title": c.get("title", ""), "scene_a": a, "scene_b": b}
            for k, (s, e) in enumerate(zip(pts, pts[1:]), 1)]


# Настроение музыки без ИИ (ИИ перегружен или ответил не то): по словам сцены и её «энергии».
MOOD_WORDS = {
    "action": re.compile(r"стреля|огонь|беги|бежим|взрыв|ложись|драк|гони|погон|быстрее|вали|автомат|"
                         r"shoot|fire|run|go go|move|get down", re.I),
    "tension": re.compile(r"убь|убью|убить|пистолет|ствол|деньг|долг|сделк|кто ты|не двигай|тихо|молчи|"
                          r"угрож|предат|мафи|бандит|полиц|фсб|провер|ловушк|опасн|миллион|доллар|выбор|"
                          r"авторитет|чужак|заложник|kill|gun|money|deal|police", re.I),
    "sad": re.compile(r"умер|умерл|смерт|похорон|прости|плач|сл[её]з|прощай|больниц|мама|одинок|"
                      r"потерял|скучаю|не уходи|sorry|goodbye|died|miss you", re.I),
    "calm": re.compile(r"спасибо|красив|отдых|улыб|смешн|доброе утро|thank|beautiful", re.I),
}


def _z(arr, a, b):
    """Насколько участок [a, b) громче/динамичнее всего видео (z-оценка среднего)."""
    x = np.asarray(arr, dtype=float)
    if x.size < 4:
        return 0.0
    seg = x[int(max(0, a)):int(max(a + 1, b))]
    sd = float(x.std()) or 1.0
    return float((seg.mean() - x.mean()) / sd) if seg.size else 0.0


def guess_mood(A, a, b) -> str:
    text = " ".join(w for _, _, w in _words_in(A["segments"], a, b))
    sc = {m: float(len(rx.findall(text))) for m, rx in MOOD_WORDS.items()}
    sc["calm"] *= 0.3   # «спасибо», «красиво» звучат в любом разговоре — спокойствие решает в основном тишина
    energy = (_z(A.get("loud", []), a, b) + _z(A.get("motion", []), a, b)) / 2
    if energy > 0.6:
        sc["action"] += 2.0
    elif energy > 0.2:
        sc["tension"] += 1.0
    words_per_min = len(text.split()) / max(1.0, (b - a) / 60)
    if energy < -0.4 and words_per_min < 60:
        sc["calm"] += 1.5
    order = ("tension", "action", "sad", "calm")   # при равенстве — более «киношное» настроение
    best = max(order, key=lambda m: (sc[m], -order.index(m)))
    return best if sc[best] >= 1.0 else "drama"


def movie_parts(clips, A, st):
    """Режет длинные сцены с интригой на части
    и подбирает к каждой части крючок (белая шапка), а к сцене — настроение музыки."""
    out, scenes = [], []
    for c in clips:
        if c.get("labels") or c.get("part"):
            out.append(c)
            continue
        ps = split_scene(c, A["segments"])
        scenes.append(ps)
        out += ps
    if not scenes:
        return out
    sub_lang, lang = st.get("subs", "orig"), A.get("lang")
    title_lang = sub_lang if sub_lang in ai.LANG_NAMES else (lang if lang in ai.LANG_NAMES else "ru")
    meta = []
    if _use_llm():
        try:
            items = [{"title": ps[0].get("scene_title") or ps[0].get("title", ""),
                      "parts": [" ".join(w for _, _, w in _words_in(A["segments"], p["start"], p["end"]))[:900]
                                for p in ps]} for ps in scenes]
            with ai.spare_sub(not st.get("_guest")):
                meta = ai.movie_parts_meta(items, title_lang)
        except Exception as e:
            log.warning("movie parts meta failed: %s", e)
    for i, ps in enumerate(scenes):
        m = meta[i] if i < len(meta) and isinstance(meta[i], dict) else {}
        hooks = m.get("hooks") or []
        mood = m.get("mood") if m.get("mood") in fx.MOODS else ""
        if not mood:   # ИИ не ответил — подбираем сами, а не случайный трек
            mood = guess_mood(A, ps[0]["start"], ps[-1]["end"])
        log.info("movie music mood: %s (%s)", mood, "ИИ" if m.get("mood") in fx.MOODS else "по словам и энергии")
        for k, p in enumerate(ps):
            hook = hooks[k] if k < len(hooks) and hooks[k] else ""
            if not hook:
                hook = (p.get("scene_title") or p.get("title", "")) if k == 0 else ai.PART_HOOKS[k % len(ai.PART_HOOKS)]
            p["hook"] = str(hook)[:60]
            p["music"] = mood
    return out


def cap_film(clips, st):
    """Защита от страйков: из одного фильма — не больше kino_cap минут (по умолчанию 5).
    Выкладывать фильм целиком «по частям» — самый частый повод для жалобы правообладателя.
    Сцены берём от самой сильной; не влезает целая сцена — пробуем следующую (короче). Порядок в выдаче —
    как в фильме. Части одной сцены идут подряд без дыр: не влезла часть — дальше этой сцены не берём
    (никаких «1 и 3»), а у оставшихся первых частей поправляем «parts», чтобы эдит про героя попал на последнюю."""
    cap = float(st.get("kino_cap", 5) or 0) * 60
    if not cap:
        return clips
    take, total, closed, kept = set(), 0.0, set(), {}
    # сортировка устойчивая: части одной сцены (оценка одна) остаются по порядку
    best = sorted(range(len(clips)), key=lambda i: -float(clips[i].get("score") or 0))
    for i in best:
        c = clips[i]
        d = clip_len(c)
        ser = c.get("series") if c.get("parts", 1) > 1 else None
        if ser and ser in closed:
            continue
        if total + d > cap and take:
            if ser:
                closed.add(ser)   # хвост этой сцены уже не берём
            continue
        take.add(i)
        total += d
        if ser:
            kept[ser] = kept.get(ser, 0) + 1
    out = [c for i, c in enumerate(clips) if i in take]
    out = [{**c, "parts": kept[c["series"]]} if c.get("parts", 1) > 1 and kept.get(c.get("series"), c["parts"]) < c["parts"]
           else c for c in out]
    if len(out) < len(clips):
        log.info("kino cap: оставил %d из %d клипов (%.0f с, лимит %.0f с)", len(out), len(clips), total, cap)
    return out


def lengths_for(st):
    key = st.get("length", "auto")
    if key == "auto":
        key = AUTO_LEN.get(st.get("content"), "mid")
    lmin, lmax = LENGTHS.get(key, LENGTHS["mid"])
    need = int(st.get("camp_min") or 0)  # условие кампании «от N секунд»
    if need > lmin:
        lmin, lmax = need, max(lmax, need + 10)
    cap = int(st.get("camp_max") or 0)   # условие кампании «не длиннее N секунд»
    if cap and lmax > cap:
        lmax, lmin = cap, min(lmin, max(5, cap - 10))
    if st.get("content") == "movie":
        lmin, lmax = LENGTHS["scene"]
        if st.get("_rights") != "clean":   # проба прав не дала «чисто»: весь ролик с эдитом — короче минуты
            lmin, lmax = 30, SAFE_MAX - (int(outro.EDIT_MAX) if st.get("kino_outro", "auto") != "off" else 0)
    return lmin, lmax
GAMES = ("mlbb", "pubg", "game")   # game — другая известная игра (GTA, Free Fire…), имя в A["game"]
DETECTABLE = GAMES + ("movie",)   # что «auto» умеет узнать само
H_OUT = 1920


class Cancelled(Exception):
    pass


def _use_llm():
    return cfg.LLM_ON


def own_label(chan: str) -> str:
    """Надпись своего канала, если ник не задан: на видео всегда должен быть либо стример, либо твой канал."""
    from . import ytupload
    return "@" + re.sub(r"\s+", "", ytupload.CHANNELS.get(chan, ytupload.CHANNELS["game"])["name"])


def expected_label(st: dict) -> str:
    """Что должно быть написано на видео — то же правило, что в subs.build_ass."""
    if st.get("content") == "movie":   # как в _render: фильмом оформляется только movie, «авто» — как игра
        return st.get("mark_kino") or own_label("kino")
    if st.get("camp_label") and st.get("content") in GAMES:
        return st["camp_label"]
    m = st.get("mark") or ""
    kino = re.sub(r"[\s@_\-.]+", "", (st.get("mark_kino") or "").lower())
    if not m or re.match(r"^\s*(kino|кино)\b", m, re.I) or (kino and re.sub(r"[\s@_\-.]+", "", m.lower()) == kino):
        m = cfg.WATERMARK or own_label("game")
    return m


def style_of(st: dict, lay: dict | None = None) -> dict:
    words = st.get("sub_words", "auto")
    game = st.get("content") in GAMES
    one = words == "1"
    t = st.get("title", "hook")
    style = {"color": st.get("sub_color", "yellow"), "size": st.get("sub_size", "m"),
             "pos": st.get("sub_pos", "bottom"), "title": t if t in ("on", "off", "hook") else "hook",
             "mark": st.get("mark", ""), "mark_kino": st.get("mark_kino", ""), "_guest": st.get("_guest", False),
             "own_chan": own_label("game"),
             "words": 1 if one else 3,
             "censor": st.get("censor", "off") == "on", "anim": st.get("sub_anim", "pop"),
             "phrases": game, "camp": st.get("camp_label", "")}
    if lay and lay.get("layout") == "editor":
        first = max([y for a, _, y in lay["bars"] if a < subs.HOOK_BOX_S], default=lay["cam_h"])
        style.update(bar_spans=lay["bars"], hook_y=first + lay["bar_h"] + 100, sub_y=1520)
    elif lay and lay.get("game_y") is not None:   # раскладка как у стрим-нарезок: игра полосой, низ размыт
        top = lay.get("cam_h", 0) + lay.get("bar_h", 0)
        free_bottom = H_OUT - (top + lay["game_y"] + lay["out_h"])
        style["sub_y"] = H_OUT - free_bottom // 2 + 36          # субтитры по центру размытого низа
        if lay.get("layout") == "stream":
            style.update(banner_y=lay["cam_h"], hook_dark=True)  # заголовок — на чёрной плашке под камерой
            if lay["bar_h"]:
                style["bar_y"] = lay["cam_h"]
        else:
            style.update(banner_y=max(60, (top + lay["game_y"]) // 2 - 110), hook_dark=True)
    elif lay and lay.get("layout") == "stream":
        below_bar = lay["bar_h"] and st.get("camp_label")
        style.update(banner_y=lay["cam_h"] + (lay["bar_h"] if below_bar else 0), sub_y=1360)
        if lay["bar_h"]:
            style["bar_y"] = lay["cam_h"]
    elif lay:                                   # камера во весь экран
        style.update(banner_y=330 if st.get("camp_label") else 300, sub_y=1320)
    return style


# ---------- 1. Анализ ----------

FAST_MIN_DUR = 12 * 60     # короче 12 минут распознаём целиком — это и так быстро
WIN_PRE, WIN_POST = 50, 35  # окно вокруг яркого места, с (клип до минуты + запас на начало фразы)
WIN_MAX_TOTAL = 15 * 60     # больше 15 минут речи не распознаём


DRAFT_MODEL = os.getenv("ASR_DRAFT_MODEL", "base")


def _big_model() -> bool:
    """Черновой проход имеет смысл, только если основная модель тяжелее черновой."""
    if not (cfg.ASR_SUBPROCESS and cfg.WHISPER_DEVICE == "cpu"):
        return False   # другая модель задаётся только дочернему процессу распознавания
    name = os.getenv("ASR_MODEL") or cfg.WHISPER_MODEL
    return name not in ("tiny", "base", DRAFT_MODEL)


def _refine_subs(src: Path, c: dict, seg_src: list, content: str) -> list:
    """Точная расшифровка одного клипа (после чернового прохода по фильму). Ошибка — черновик."""
    try:
        tr = transcribe_windows(src, [(max(0.0, c["start"] - 0.5), c["end"] + 0.5)], lambda p: None, content)
        segs = [sg for sg in tr["segments"] if sg["e"] > c["start"] and sg["s"] < c["end"]]
        return segs or [s for s in seg_src if s["e"] > c["start"] and s["s"] < c["end"]]
    except Exception as e:
        log.warning("точные субтитры клипа не вышли (%s) — беру черновые", e)
        return [s for s in seg_src if s["e"] > c["start"] and s["s"] < c["end"]]


def speech_windows(st: dict, dur: float, loud, motion) -> list[tuple[float, float]]:
    """Где распознавать речь в режиме «быстро». Пустой список = распознать всё видео."""
    if st.get("asr", "fast") != "fast" or st.get("pick") == "seq":
        return []
    if st.get("content") == "movie" and not st.get("ranges"):
        return []   # сюжетные сцены ИИ ищет по всему фильму — нужна вся расшифровка
    if st.get("ranges"):   # ручные таймкоды — только они (с запасом)
        return _merge([(max(0.0, a - 5), min(dur, b + 5)) for a, b in st["ranges"]])
    want = int(st.get("clips", 5) or 0)
    if dur < FAST_MIN_DUR or want == 0:
        return []
    sc = ai.activity(dur, loud, motion, [])
    sm = np.convolve(sc, np.ones(20) / 20, mode="same")   # яркость за ~20 секунд, а не за одну
    k = max(6, want * 2 + 2)
    wins, total = [], 0.0
    sm = sm.copy()
    while len(wins) < k and total < WIN_MAX_TOTAL:
        t = int(np.argmax(sm))
        if sm[t] == -np.inf:
            break
        a, b = max(0.0, t - WIN_PRE), min(dur, t + WIN_POST)
        wins.append((a, b))
        total += b - a
        sm[max(0, int(a) - 30):int(b) + 30] = -np.inf   # соседние окна не берём
    return _merge(wins)


def _merge(wins):
    out = []
    for a, b in sorted(wins):
        if out and a <= out[-1][1] + 2:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


GAP = 1.5   # тишина между кусками, чтобы фразы из разных мест не слиплись


def transcribe_windows(src: Path, wins, progress, content) -> dict:
    """Склеиваем звук из окон в один файл (с паузами), распознаём одним проходом
    и возвращаем время каждого слова на шкалу исходного видео."""
    work = Path(str(src) + ".win")
    work.mkdir(exist_ok=True)
    try:
        parts, offs, t = [], [], 0.0
        for i, (a, b) in enumerate(wins):
            f = work / f"w{i:03d}.wav"
            media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src),
                       "-vn", "-ac", "1", "-ar", "16000", "-af", f"apad=pad_dur={GAP}", str(f)])
            parts.append(f)
            offs.append((t, a, b - a))
            t += (b - a) + GAP
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{f.name}'\n" for f in parts))
        joined = work / "speech.wav"
        media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst.name,
                   "-c", "copy", joined.name], cwd=work)
        tr = ai.transcribe(joined, progress, content)

        def real(x):
            for c0, a, ln in reversed(offs):
                if x >= c0:
                    return a + min(x - c0, ln)
            return x
        segs = []
        for sg in tr["segments"]:
            words = [{**w, "s": real(w["s"]), "e": real(w["e"])} for w in sg.get("words", [])]
            segs.append({**sg, "s": real(sg["s"]), "e": real(sg["e"]), "words": words})
        return {"lang": tr["lang"], "segments": segs}
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


LONG_AUDIO = 2.5 * 3600   # длиннее — звук целиком не помещается в память ПК с 8 ГБ


def transcribe_long(src: Path, dur: float, progress, content, draft: str = "") -> dict:
    """Речь длинного видео кусками по часу: в памяти только один кусок. Время слов — по исходнику."""
    work = Path(str(src) + ".long")
    work.mkdir(exist_ok=True)
    segs, langs, ps = [], {}, season.parts(dur)
    try:
        for i, (a, b) in enumerate(ps):
            f = work / "part.wav"
            media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src),
                       "-vn", "-ac", "1", "-ar", "16000", str(f)])
            tr = ai.transcribe(f, lambda p, i=i: progress((i + (p or 0)) / len(ps)), content, draft)
            langs[tr["lang"]] = langs.get(tr["lang"], 0) + len(tr["segments"])
            segs += [{**s, "s": s["s"] + a, "e": s["e"] + a,
                      "words": [{**w, "s": w["s"] + a, "e": w["e"] + a} for w in s.get("words", [])]}
                     for s in tr["segments"]]
        return {"lang": max(langs, key=langs.get), "segments": segs}
    finally:
        shutil.rmtree(work, ignore_errors=True)


AI_RETRY = 30 * 60   # разбор, сделанный при сбое ИИ, годится полчаса: перезапуск и «ещё клипы» сразу же
ANALYSIS_KEYS = ("content", "content_lock", "subs", "pick", "vision", "asr")


def analyze(src: Path, st: dict, progress) -> dict:
    """Анализ исходника. Для исходника из кэша результат сохраняется рядом с ним: перенарезка и «ещё клипы»
    не распознают речь и не смотрят сцены заново."""
    extra = {k: st.get(k) for k in ANALYSIS_KEYS}
    extra["ranges"] = bool(st.get("ranges"))
    extra["asr_v"] = 2   # до 2 в речь подмешивался список героев — такой разбор не годится
    if st.get("ranges") and st.get("asr", "fast") == "fast" and st.get("pick") != "seq":
        # речь распознана только в этих кусках (speech_windows) — для других таймкодов анализ не годится
        extra["ranges"] = [[float(a), float(b)] for a, b in st["ranges"]]
    extra["camps"] = sorted(st.get("_camps") or {})
    A = srccache.load_analysis(src, extra)
    want, had = int(st.get("clips", 5) or 0), (A or {}).get("asr_clips")
    if had and (want == 0 or want > had):
        A = None   # речь распознана в ярких местах для меньшего числа клипов — на новое не хватит
    if A and time.time() - float(A.get("ai_failed") or time.time()) > AI_RETRY:
        A = None   # в тот раз ИИ не отвечал: тип видео и килы могли определиться неверно — разбираем заново
    if A is not None:
        progress("♻️ Это видео уже разбирал — беру готовый анализ")
        return A
    fails = ai.fails
    A = _analyze(src, st, progress)
    if ai.fails != fails:
        log.warning("ИИ не ответил во время разбора — через %d мин этот разбор устареет", AI_RETRY // 60)
        A["ai_failed"] = time.time()
    srccache.save_analysis(src, extra, A)
    return A


def _analyze(src: Path, st: dict, progress) -> dict:
    content = st.get("content", "auto")
    sub_lang = st.get("subs", "orig")
    seq = st.get("pick", "best") == "seq"
    progress("🔍 Анализирую видео…")
    info = media.probe(src)
    dur = info["duration"]
    segments, lang = [], None
    try:   # название видео (yt-dlp сохраняет его рядом) — по нему ИИ узнаёт фильм/игру
        src_title = (src.parent / "title.txt").read_text(encoding="utf-8").strip()
    except OSError:
        src_title = ""
    try:
        src_owner = (src.parent / "owner.txt").read_text(encoding="utf-8").strip()
    except OSError:
        src_owner = ""
    detected = {}
    saved = content   # тип из настроек — только подсказка: фильм с включённым MLBB резался как игра
    if (content == "auto" or (content in DETECTABLE and not st.get("content_lock"))) \
            and not seq and not st.get("ranges"):   # и вертикальные тоже: шортсы по GTA/MLBB с телефона
        # стрим по игре в режиме «auto» резался как разговор: кадр цеплялся за лицо стримера,
        # описание писалось по болтовне. Узнаём игру и дальше работаем как с игрой.
        progress("🎮 Определяю, что за видео…")
        # канал автора и имя присланного файла — подсказка для игры («Oneshot_MLBB», «mlbb_rank.mp4»)
        det = ai.detect(src, dur, src_title, f"{src_owner} {st.get('_src_file', '')}")
        found = det["content"]
        if found in DETECTABLE:
            detected = det
        if found in DETECTABLE and found != saved:
            log.info("auto → %s %s", found, det)
            content = found
            st = {**st, "content": found}   # дальше в анализе (окна речи и т.п.) — как для этого типа
            progress({"mlbb": "🎮 Это Mobile Legends — режу как игру", "pubg": "🎮 Это PUBG Mobile — режу как игру",
                      "game": f"🎮 Это {det.get('game') or 'игра'} — режу как игру",
                      "movie": "🎥 Это фильм/сериал — режу законченными сценами"}[found])
    progress("🎞 Просматриваю видео: сцены и экшен… 0%")
    mot, cuts = media.scan_video(src, dur, lambda f: progress(f"🎞 Просматриваю видео: сцены и экшен… {int(f * 100)}%"))
    progress("🔊 Ищу пики звука…")
    loud = media.loudness_per_sec(src) if info["audio"] else np.zeros(1)
    motion = mot if content != "auto" and not seq else np.zeros(1)
    asr_draft, asr_clips = False, None   # asr_clips — на сколько клипов хватит речи (None — от числа не зависит)
    if info["audio"] and (sub_lang != "none" or (_use_llm() and not seq) or content in GAMES):
        wins = speech_windows(st, dur, loud, motion)
        if wins:   # быстро: речь только в ярких местах, а не во всём видео
            asr_clips = None if st.get("ranges") else int(st.get("clips", 5) or 0)
            total = sum(b - a for a, b in wins)
            progress(f"📝 Распознаю речь в {len(wins)} ярких местах (~{total / 60:.0f} из {dur / 60:.0f} мин)… 0%")
            tr = transcribe_windows(src, wins, lambda p: progress(
                f"📝 Распознаю речь в {len(wins)} ярких местах… {int(p * 100)}%"), content)
        else:
            # фильм целиком: для выбора сцен хватает черновой модели (в 3–4 раза быстрее), а субтитры
            # выбранных клипов потом распознаются точной моделью заново (render → _refine_subs)
            draft = DRAFT_MODEL if (content == "movie" and st.get("asr", "fast") == "fast"
                                    and _big_model() and dur > 600) else ""
            progress("📝 Распознаю речь" + (" (быстрый проход по фильму)" if draft else "") + "… 0%")
            said = lambda p: progress(f"📝 Распознаю речь… {int(p * 100)}%")
            tr = (transcribe_long(src, dur, said, content, draft) if dur > LONG_AUDIO
                  else ai.transcribe(src, said, content, draft))
            asr_draft = bool(draft)
        segments, lang = tr["segments"], tr["lang"]
    events = ai.game_events(segments, content) if content != "auto" else []
    score = ai.activity(dur, loud, motion, events)
    if content in GAMES and _use_llm() and st.get("vision", "on") == "on":
        progress("👁 ИИ ищет килы на экране…")
        try:
            vis = ai.vision_events(src, score, content)
            if vis:
                events = events + vis
                score = ai.activity(dur, loud, motion, events)
        except Exception as e:
            log.warning("vision events failed: %s", e)
            ai._failed()
    letterbox = None
    if content == "movie":
        progress("🎞 Проверяю чёрные полосы фильма…")
        try:
            letterbox = media.detect_letterbox(src, dur)
        except Exception as e:
            log.warning("letterbox detect failed: %s", e)
    screen_nick = ""
    camps = st.get("_camps") or {}
    if content in GAMES and camps:   # и в другой игре: стример мог зайти в Dota 2 посреди эфира
        # по названию/каналу/файлу не понять, чей стрим, — смотрим ник на экране (оверлей, плашка у веб-камеры).
        # Иначе стрим Smetanduck выходил без его ника и тегов, а на плашке стоял чужой знак
        who, name = f"{src_owner} {st.get('_src_name', '')}", f"{src_title} {st.get('_src_file', '')}"
        nicks = [_camp_nick(c) for c in camps.values() if _camp_nick(c)]
        if not any(_nick_in(n, who) or _nick_in(n, name, content not in ("mlbb", "pubg")) for n in nicks) \
                and not any(_by_tag(c, src_owner, st.get("_src_name", "")) for c in camps.values()):
            progress("👀 Смотрю, чей это стрим…")
            screen_nick = ai.streamer_on_screen(src, dur, nicks)
            log.info("стример по картинке: %s", screen_nick or "не видно")
    return {"info": info, "dur": dur, "segments": segments, "lang": lang, "cuts": cuts,
            "loud": loud, "motion": motion, "events": events, "score": score,
            "letterbox": letterbox, "src_title": src_title, "src_owner": src_owner, "content": content,
            "asr_draft": asr_draft, "asr_clips": asr_clips, "screen_nick": screen_nick,
            "game": detected.get("game", ""), "film_guess": detected.get("film", ""),
            "film_year": detected.get("year", 0), "film_conf": detected.get("conf", 0.0)}


# ---------- 2. Выбор моментов ----------

def _overlaps(c, used):
    spans = [(b[0], b[1]) for b in c["beats"] if b[2] != "hook"] if c.get("beats") else [(c["start"], c["end"])]
    return any(not (e <= a or s >= b) for s, e in spans for a, b in used)


AD_WORDS = re.compile(
    r"промокод|по ссылке|ссылк\w* в описании|в описании|ссылк\w* в профиле|спонсор|реклам|скидк\w*|"
    r"ggsel|маркетплейс|переходи\w* по|выгодн\w* цен|закупа\w* алмаз|алмаз\w* дешев|донат\w* дешев|"
    r"купи\w* алмаз|пополн\w* (алмаз|ue|юси)|по моей ссылке|телеграм[- ]?бот|бот в телеграм|кэшбэк|"
    r"partner|sponsor|promo ?code|link in (the )?description", re.I)


def ad_spans(segments, dur) -> list[tuple[float, float]]:
    """Рекламные вставки стримера (магазины, промокоды): кластеры фраз с рекламными словами."""
    hits = [(s["s"], s["e"]) for s in segments if AD_WORDS.search(s.get("t", ""))]
    spans = []
    for a, b in hits:
        if spans and a - spans[-1][1] < 25:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    return [(max(0.0, a - 6), min(dur, b + 6)) for a, b in spans]


# Оформление под тип видео. Если в настройках стоит MLBB, а пришёл фильм, — мало сменить тип: пресет MLBB
# оставлял игровой макет (mode=game, 60 к/с), субтитры по слову, хук-заголовок, «режиссёра». Фильм выходил
# «под MLBB». При смене типа накладываем оформление нового типа (те же значения, что в пресетах бота).
# Пресеты по требованиям владельца: конкурс Moonton (от 15 с, MLBB ≥ 50 %, без кликбейта в названии
# и обложке, без чужой музыки — п.3, 7, 19) и условия стримеров (ник крупно, теги первыми, от 15 с).
GAME_MIN = 15.0   # ролик игры не короче 15 с даже после вырезания пауз
TYPE_STYLE = {
    "mlbb": {"content": "mlbb", "pick": "best", "length": "auto", "mode": "game", "title": "hook",
             "sub_words": "auto", "sub_pos": "bottom", "fx": "auto", "jumpcut": "auto", "teaser": "on",
             "director": "on", "music": "off"},
    "pubg": {"content": "pubg", "pick": "best", "length": "auto", "mode": "game", "title": "hook",
             "sub_words": "auto", "sub_pos": "bottom", "fx": "auto", "jumpcut": "auto", "teaser": "on",
             "director": "on", "music": "off"},
    "game": {"content": "game", "pick": "best", "length": "auto", "mode": "game", "title": "hook",
             "sub_words": "auto", "sub_pos": "bottom", "fx": "auto", "jumpcut": "auto", "teaser": "on",
             "director": "on", "music": "off"},
    "movie": {"content": "movie", "pick": "best", "length": "auto", "mode": "auto", "title": "off",
              "sub_words": "3", "fx": "off", "jumpcut": "off", "teaser": "off", "music": "off", "subs": "orig",
              "director": "off"},
}


def _camp_nick(c: dict) -> str:
    return ((c.get("req") or {}).get("nick") or (c.get("label") or "").split(":")[-1]).strip().lower()


def _nick_in(nick: str, hay: str, full: bool = False) -> bool:
    """Ник стримера в названии/канале видео: «oneshotmlbb» ↔ «ONESHOT», «@oneshot_mlbb».
    full — только ник целиком: в названии шутера «one shot» — обычные слова, а не Oneshot."""
    norm = lambda x: re.sub(r"[\W_]+", "", (x or "").lower())
    n, h = norm(nick), norm(hay)
    if not n:
        return False
    core = re.sub(r"(mlbb|pubgm|pubg|tv|live|stream|official|yt|ttv|\d+)", "", n) or n
    return n in h or (not full and len(core) >= 4 and core in h)


TAG_COMMON = {"mobile", "legends", "mobilelegends", "gaming", "shorts", "games", "stream", "twitch", "youtube",
              "стрим", "нарезка", "нарезки", "игры", "мобайл", "легенд"}


_LAT = str.maketrans({**dict(zip("абвгдезиклмнопрстуфхцы", "abvgdeziklmnoprstufhcy")), "й": "y", "ё": "e", "ж": "zh",
                      "ч": "ch", "ш": "sh", "щ": "sh", "ь": "", "ъ": "", "э": "e", "ю": "yu", "я": "ya"})


def _by_tag(c: dict, *names) -> bool:
    """Канал назван как тег кампании: «SMETANA» ↔ #SmetanaMlbb, хотя ник — Smetanduck. Тег должен начинаться
    как ник (иначе это общее слово вроде #highlights). Только целым словом и только с названием канала или
    эфира: в названии видео такое слово может значить что угодно."""
    nick = re.sub(r"[\W_]+", "", _camp_nick(c)).translate(_LAT)
    words = {w for n in names for w in re.findall(r"[^\W_]+", (n or "").lower())}
    for t in re.findall(r"#(\w+)", c.get("tags") or ""):
        core = re.sub(r"(mlbb|pubgm|pubg|млбб|пабг|_|\d+)", "", t.lower())
        if len(core) >= 5 and core not in TAG_COMMON and core in words and core.translate(_LAT)[:5] == nick[:5]:
            return True
    return False


def needs_camp(st: dict, A: dict) -> bool:
    """Игра, кампании есть, а чей это стрим — бот не понял: спросить владельца до нарезки."""
    e = _with_detected(st, A)
    return bool(st.get("_camps") and e.get("content") in GAMES and not st.get("camp_force") and not e.get("camp_id"))


FILM_CONF = 0.8   # название фильма по кадрам берём в описание только при такой уверенности


def film_name(A: dict) -> str:
    return A.get("film_guess", "") if float(A.get("film_conf") or 0) >= FILM_CONF else ""


def _with_detected(st: dict, A: dict) -> dict:
    """Если в «auto» распознали игру — дальше (выбор, монтаж) работаем как с игрой."""
    if A.get("content") in DETECTABLE and (st.get("content", "auto") == "auto" or not st.get("content_lock")):
        if st.get("content") != A["content"]:
            keep_subs = {"subs": st["subs"]} if st.get("subs") in ("none",) else {}   # «без субтитров» — уважаем
            st = {**st, **TYPE_STYLE.get(A["content"], {}), **keep_subs, "_switched": st.get("content", "auto")}
        st = {**st, "content": A["content"]}
    vertical = (A.get("info") or {}).get("h", 0) > (A.get("info") or {}).get("w", 1)
    if st.get("mode") == "game" and (st.get("content") not in GAMES or vertical):   # вертикальное — уже 9:16   # игровой макет фильму не нужен ни при каком раскладе
        st = {**st, "mode": "auto"}
    if st.get("censor") == "games":   # мат запикиваем в играх и стримах (FRAGMENT), в фильмах — нет
        st = {**st, "censor": "off" if st.get("content") == "movie" else "on"}
    off = {"camp_label": "", "camp_tags": "", "camp_min": 0, "camp_id": "", "camp_req": {}}
    camps = st.get("_camps") or {}
    forced = st.get("camp_force")   # перерезка: владелец сам сказал, чей стрим («-» — ничей)
    if st.get("content") not in GAMES:   # на фильмах ника, тегов и мин. длины стримера не бывает
        return {**st, **off}
    who = " ".join((A.get("src_title", ""), A.get("src_owner", ""), st.get("_src_name", ""),
                    st.get("_src_file", ""), A.get("screen_nick", "")))
    if st["content"] not in ("mlbb", "pubg") and not forced and not who.strip():
        # другая игра, автор неизвестен: включённая кампания не доказывает, что стрим её. А когда автор
        # известен, решает он, а не игра: клип Oneshot из Dota 2 выходил со знаком своего канала
        return {**st, **off}
    if forced and st.get("content") in GAMES:
        c = camps.get(forced)
        st = {**st, **off} if not c else {**st, "camp_id": forced, "camp_label": c.get("label", ""),
                                          "camp_tags": c.get("tags", ""), "camp_min": int(c.get("min_len") or 0),
                                          "camp_req": c.get("req") or {}}
    elif camps and st.get("content") in GAMES:
        # несколько стримеров: кампанию выбираем по тому, чей это стрим, а не «включённую» —
        # иначе стрим Oneshot выходил бы с ником и тегами Smetanduck
        hay = " ".join((A.get("src_title", ""), A.get("src_owner", ""), st.get("_src_name", ""),
                        st.get("_src_file", ""), A.get("screen_nick", ""))).lower()   # имя файла и ник с экрана
        if hay.strip():
            # сначала то, что точно про автора: канал, эфир, ник на экране; потом название и имя файла.
            # Два стримера в одном месте («Smetanduck vs Oneshot») — не угадываем, без кампании
            hit = ""
            for full, *part in ((False, A.get("src_owner", ""), st.get("_src_name", "")),
                                (False, A.get("screen_nick", "")),
                                (st["content"] not in ("mlbb", "pubg"), A.get("src_title", ""), st.get("_src_file", ""))):
                h = " ".join(part).lower()
                found = [cid for cid, c in camps.items() if h.strip() and _nick_in(_camp_nick(c), h, full)]
                if part[0] is A.get("src_owner", ""):
                    found += [cid for cid, c in camps.items() if cid not in found and _by_tag(c, *part)]
                if found:
                    hit = found[0] if len(found) == 1 else ""
                    break
            c = camps.get(hit)
            st = {**st, **off} if not c else {**st, "camp_id": hit, "camp_label": c.get("label", ""),
                                              "camp_tags": c.get("tags", ""), "camp_min": int(c.get("min_len") or 0),
                                              "camp_req": c.get("req") or {}}
        elif len(camps) > 1 and (st.get("camp_id") or st.get("camp_label")):
            # чей стрим — неизвестно (файл без названия), а стримеров несколько: включённая кампания может быть
            # чужой — тогда на клипе ник не того стримера. Без ника стримера честнее; на клипе — твой ник.
            log.info("стример не определён (стримеров %d) — клип без ника и тегов кампании", len(camps))
            st = {**st, **off}
    if camps and st.get("content") in GAMES and st.get("camp_label") and not st.get("camp_id"):
        # ник на видео есть (старая /campaign или ручная надпись), а кампании нет — клип выходил с ником
        # стримера, но без его тегов. Ищем кампанию с этим ником, чтобы теги и учёт тоже были.
        lab = (st.get("camp_label") or "").split(":")[-1].strip().lower()
        hit = next((cid for cid, c in camps.items() if lab and _nick_in(_camp_nick(c), lab)), "")
        if hit:
            c = camps[hit]
            st = {**st, "camp_id": hit, "camp_tags": st.get("camp_tags") or c.get("tags", ""),
                  "camp_min": int(c.get("min_len") or 0), "camp_req": c.get("req") or {}}
    if st.get("camp_id") or st.get("camp_label"):
        req = st.get("camp_req") or {}
        nick = (req.get("nick") or (st.get("camp_label") or "").split(":")[-1]).strip().lower()
        hay = " ".join((A.get("src_title", ""), A.get("src_owner", ""), st.get("_src_name", ""),
                        st.get("_src_file", ""), A.get("screen_nick", ""))).lower()   # имя файла и ник с экрана
        by_tag = _by_tag(camps.get(st.get("camp_id")) or {}, A.get("src_owner", ""), st.get("_src_name", ""))
        if nick and hay.strip() and not _nick_in(nick, hay) and not forced and not by_tag:
            # чужой стрим/ролик: ник и теги этого стримера на нём — нарушение условий, а не заработок
            log.info("кампания «%s» не к этому видео (%s) — без неё", nick, hay[:60])
            return {**st, **off}
        if req.get("no_swear"):
            st = {**st, "censor": "on"}
        if req.get("max_len"):
            st = {**st, "camp_max": int(req["max_len"])}
    return st


def _spans(c):
    return [(b[0], b[1]) for b in c["beats"] if b[2] != "hook"] if c.get("beats") else [(c["start"], c["end"])]


def _can_part(st: dict) -> bool:
    return st.get("_rights") == "clean" and st.get("movie_parts", "on") == "on"


def _whole_scene(c: dict, segments, lmax: float, parts: bool, low: float = ai.SCENE_LOW) -> dict:
    """Сцена длиннее предела: с верными местами обрыва пойдёт частями, иначе убираем лишнее в начале — развязка
    должна остаться. Начало двигаем к началу реплики."""
    c = dict(c)
    a, b = c["start"], c["end"]
    cliff = c.pop("cliff", None)
    if c.get("beats") or b - a <= lmax:
        return c
    if parts and cliff and b - a <= ai.SCENE_LONG:
        pts = [a, *cliff, b]
        if all(PART_MIN <= y - x <= MOVIE_MAX - 5 for x, y in zip(pts, pts[1:])):
            return {**c, "cliff": cliff}
    c["start"] = next((s["s"] for s in segments if b - lmax <= s["s"] <= b - low), b - lmax)
    return c


def fresh(clips, prev, limit: float = 0.5):
    """Без моментов, уже нарезанных из этого исходника раньше: перекрытие больше limit — мимо."""
    if not prev:
        return clips
    return [c for c in clips if max((srccache.overlap_share(a, b, prev) for a, b in _spans(c)), default=0) <= limit]


def choose(A: dict, st: dict, n: int, used=(), lengths=None, prev=()) -> list[dict]:
    st = _with_detected(st, A)
    dur, segments, cuts = A["dur"], A["segments"], A["cuts"]
    content = st.get("content", "auto")
    lmin, lmax = lengths or lengths_for(st)
    used = list(used)
    if content != "movie" and not st.get("ranges"):
        ads = ad_spans(segments, dur)
        if ads:
            log.info("реклама в видео, пропускаю: %s", [(round(a), round(b)) for a, b in ads])
        used += ads

    if st.get("ranges"):  # ручные таймкоды
        clips = [{"start": max(0.0, a), "end": min(dur, b), "title": "", "score": 0, "type": ""}
                 for a, b in st["ranges"] if b - a >= 3 and a < dur]
        if len(clips) == 1 and st.get("beats"):   # перерезка клипа из повторных попыток
            clips[0]["beats"] = [(float(a), float(b), "setup") for a, b in st["beats"]]
        clips = [c for c in clips if not _overlaps(c, used)]   # после перезапуска — без уже отправленных
        return _attach(clips, A)
    if st.get("pick") == "seq":
        clips = ai.split_sequential(dur, segments, cuts, lmin, lmax)
        clips = [c for c in clips if not _overlaps(c, used)]
        return _attach(clips[:n] if n else clips, A)

    n = n or 5
    want = n + len(used) + 2 + (len(prev) if prev else 0)
    hero = content == "movie" and A.get("hero_t") is not None
    if hero and not A["hero_t"]:
        return []   # выбранного героя в этой части нет
    sub_lang, lang = st.get("subs", "orig"), A["lang"]
    title_lang = sub_lang if sub_lang in ai.LANG_NAMES else (lang if lang in ai.LANG_NAMES else "ru")
    game = content in GAMES
    clips, answered = [], False
    if _use_llm() and (segments or game) and not lengths:
        try:
            signals = ai.signals_text(A["score"], A["events"]) if content != "auto" else ""
            extra = season.hero_text(A["hero_t"]) if hero else ""
            about = A.get("src_title") or film_name(A) or st.get("film") or st.get("_src_file") or ""
            if tip := ai.ask_text(st.get("ask", ""), about if content == "movie" or st.get("ask") else ""):
                extra = f"{extra}\n{tip}".strip()
            parts = content == "movie" and _can_part(st)
            clips = ai.pick_llm(segments, want, lmin, lmax, title_lang, content, signals, extra,
                                **({"parts": True} if parts else {}), **({} if st.get("_guest") else {"sub": True}))
            if content == "movie":
                clips = [_whole_scene(c, segments, lmax, parts, min(lmin, ai.SCENE_LOW)) for c in clips]
            if game:
                clips = ai.snap_game(clips, segments, dur, lmin, lmax, used)
            answered = True
        except Exception as e:  # не падаем — уходим на алгоритм
            log.warning("LLM pick failed: %s", e)
    if not clips and not (hero and answered):   # ИИ не нашёл сцен с героем — случайными не добиваем
        if game or lengths:
            # без ИИ историю не увидеть — длинный клип был бы просто длинным
            clips = ai.pick_game(dur, A["score"], A["events"], want, lmin, lmax if lengths else max(lmin, min(lmax, 30)))
            if game:
                clips = ai.snap_game(clips, segments, dur, lmin, lmax, used)
        elif content == "movie":
            clips = ai.pick_heuristic(dur, A["score"], cuts, segments, want, lmin, lmax)
        else:
            clips = ai.pick_heuristic(dur, A["loud"], cuts, segments, want, lmin, lmax)
    if not game and not lengths:
        if content == "movie":   # сюжетные ролики из нескольких кусков фильма
            clips = ai.snap_story(clips, segments, cuts, dur, min(lmin, ai.SCENE_LOW), lmax, used + list(prev or ()))
        else:
            clips = ai.snap(clips, segments, cuts, dur, lmin, lmax)
    if hero:
        clips = season.with_hero(clips, A)
    clips = fresh([c for c in clips if not _overlaps(c, used)], prev)[:n]
    clips.sort(key=lambda c: c["start"])
    return _attach(clips, A)


def _attach(clips, A):
    """Добавляет к клипу моменты для эффектов (килы, а если их нет — пик экшена)."""
    sc = A["score"]
    for c in clips:
        if c.get("beats") and A.get("content") != "movie":
            at, ev = 0.0, []   # повторные попытки: время килов — на шкале готового клипа
            for a, b, _ in c["beats"]:
                ev += [(at + e["t"] - a, e["w"]) for e in A["events"]
                       if e["kind"] == "kill" and e["w"] >= 3 and a <= e["t"] <= b - 0.3]
                at += b - a
            c["fx_t"], c["fx_big"] = sorted(t for t, _ in ev), max((w for _, w in ev), default=0)
            continue
        ev = [e["t"] - c["start"] for e in A["events"]
              if e["kind"] == "kill" and e["w"] >= 3 and c["start"] <= e["t"] <= c["end"] - 0.3]
        if not ev and len(sc) > 1:
            a, b = int(c["start"]), max(int(c["start"]) + 1, int(c["end"]))
            seg = sc[a:b]
            if len(seg) and seg.max() > 1.5:
                ev = [float(np.argmax(seg)) + 0.3]
        c["fx_t"] = sorted(ev)
        c["fx_big"] = max((e["w"] for e in A["events"] if c["start"] <= e["t"] <= c["end"]
                           and e["kind"] == "kill"), default=0)
    return clips


# ---------- 3. Монтаж ----------

def _quality(st: dict, A: dict) -> str:
    """Профиль качества задачи и частота кадров монтажа (игры из 60-кадровых исходников — 60)."""
    prof = enc.profile(st)
    content = st.get("content", "auto")
    kind = "game" if content in GAMES or st.get("mode") == "game" else content
    media.set_fps(enc.pick_fps(A["info"].get("fps", 30.0), kind, prof))
    return prof


OOM_MARKS = ("Cannot allocate memory", "malloc of size", "MemoryError", "Out of memory", "bad_alloc")


def render(src: Path, workdir: Path, st: dict, A: dict, clips: list[dict], progress,
           on_clip=None, cancel=lambda: False) -> list[dict]:
    """Монтаж; если ПК упёрся в память (60 к/с в максимальном качестве на слабой машине) —
    оставшиеся клипы доделываются в быстром качестве, а не роняют всю задачу."""
    done: list[dict] = []

    def deliver(r):
        done.append(r)
        if on_clip:
            on_clip(r)

    cb = deliver if on_clip else None   # без on_clip файлы клипов должны остаться на диске
    plan: dict = {}
    try:
        res = _render(src, workdir, st, A, clips, progress, cb, cancel, plan)
        return done if on_clip else res
    except Exception as e:
        if not any(m in str(e) or m in type(e).__name__ for m in OOM_MARKS) or st.get("quality") == "fast":
            raise
        # фильм уже разбит на части и урезан по лимиту — продолжаем ровно с той части, где упали
        rest = plan.get("clips", clips)[len(done):]
        st = {**st, "_presplit": bool(plan.get("clips"))}
        log.warning("мало памяти — доделываю %d клип(ов) в быстром качестве", len(rest))
        progress("⚠️ Компьютеру не хватило памяти — доделываю в быстром качестве…")
        res = _render(src, workdir, {**st, "quality": "fast"}, A, rest, progress, cb, cancel)
        return done if on_clip else res


def _render(src: Path, workdir: Path, st: dict, A: dict, clips: list[dict], progress,
            on_clip=None, cancel=lambda: False, plan: dict | None = None) -> list[dict]:
    st = _with_detected(st, A)
    content = st.get("content", "auto")
    movie = content == "movie"
    prof = _quality(st, A)
    log.info("quality: %s, %d fps", prof, media.FPS)
    if content in GAMES and st.get("mode", "auto") == "auto":
        st = {**st, "mode": "game"}  # игровой макет: весь кадр сверху + крупно герой снизу
    if movie:
        # озвучка ИИ только если включена в обоих местах (раньше включалась, даже когда «Обзор» выключен)
        voice = st.get("kino_review") == "on" and st.get("review", "off") == "on"
        st = {**st, **MOVIE_FORCE, "review": "on" if voice else "off"}
        if not st.get("_presplit"):
            clips = movie_parts(clips, A, st)
            if not st.get("_season"):   # в сезоне лимит уже применён к каждому часу
                clips = cap_film(clips, st)
    if plan is not None:
        plan["clips"] = clips
    info, segments, cuts, lang = A["info"], A["segments"], A["cuts"], A["lang"]
    lb = A.get("letterbox") if movie else None
    if lb:   # дальше работаем с картинкой без чёрных полос
        info = {**info, "w": lb[0], "h": lb[1]}
    if movie and "logos" not in A:   # чужой логотип (ТВ, сайт, другой паблик) — один раз на фильм, замажем при вырезке
        progress("🔎 Ищу чужой логотип на фильме…")
        A["logos"] = delogo.detect(src, A["dur"], A["info"]["w"], A["info"]["h"], lb)
    logos = A.get("logos") if movie else None
    sub_lang = st.get("subs", "orig")
    use_llm = _use_llm()
    results = []
    for i, c in enumerate(clips, 1):
        if cancel():
            raise Cancelled()
        progress(f"🎬 Монтирую клип {i}/{len(clips)}…")
        d = workdir / f"clip_{int(c['start'])}_{int(c['end'])}"
        d.mkdir(exist_ok=True)
        raw = d / "raw.mp4"
        seg_src, c = segments, dict(c)
        applied = c["_applied"] = {}   # что реально легло в клип — для отчёта 🧪 тест-нарезки
        test = bool(st.get("_test"))
        story = bool((movie or content in GAMES) and c.get("beats"))
        if story:   # сюжетный ролик: куски из разных мест фильма склеиваем в один
            progress(f"🧩 Собираю историю из {len(c['beats'])} кусков {i}/{len(clips)}…")
            if A.get("asr_draft") and sub_lang != "none":
                progress(f"📝 Точные субтитры {i}/{len(clips)}…")
                try:
                    seg_src = transcribe_windows(src, _merge([(max(0.0, a - 0.5), b + 0.5)
                                                              for a, b, _ in c["beats"]]),   # крючок не дважды
                                                 lambda p: None, st.get("content", "auto"))["segments"] or segments
                except Exception as e:
                    log.warning("точные субтитры истории не вышли (%s) — беру черновые", e)
            _story_raw(src, d, c["beats"], raw, lb, info["audio"], logos)
            tries = None if movie else [b - a for a, b, _ in c["beats"]]
            seg_src, c = _remap_story(c, seg_src, cuts)
            if tries:
                word = {"en": "Try", "uz": "Urinish"}.get(sub_lang if sub_lang in ai.LANG_NAMES else lang, "Попытка")
                c["tags"] = [(sum(tries[:k]), sum(tries[:k]) + (6.2 if k == 0 else 3.4), f"{word} №{k + 1}")
                             for k in range(len(tries))]
        else:
            media.extract(src, c["start"], c["end"], raw, crop=lb, logos=logos)
        refined = False
        if movie and not story:
            # точные субтитры фильма — до вырезания пауз: после него время клипа уже не совпадает с фильмом
            if A.get("asr_draft") and sub_lang != "none":
                progress(f"📝 Точные субтитры {i}/{len(clips)}…")
                seg_src, refined = _refine_subs(src, c, segments, st.get("content", "auto")), True
            c["cuts"] = [round(x - c["start"], 3) for x in cuts if c["start"] < x < c["end"]]
            if c.get("climax"):   # кульминация цельного фрагмента — во времени клипа
                a0, b0 = c.pop("climax")
                if c["start"] <= a0 < c["end"]:
                    c["_swell"] = [(a0 - c["start"], min(b0, c["end"]) - c["start"])]
        keep = _movie_keep(c, seg_src, info) if movie else _keep_intervals(c, seg_src, st, info)
        keep = media.snap_keep(keep) if keep else keep
        if keep:
            progress(f"✂️ Убираю паузы {i}/{len(clips)}…")
            try:
                cut = d / "cut.mp4"
                media.jumpcut(raw, keep, cut)
                cut.replace(raw)
                was = c["end"] - c["start"]
                seg_src, c = _remap(c, seg_src, keep)
                c["_applied"] = applied
                applied["cut_pauses"] = round(was - (c["end"] - c["start"]), 1)
            except Exception as e:
                log.warning("jumpcut failed: %s", e)
        if movie:   # старт с крупного плана, плавный наезд на крючке и кульминации
            try:
                spans = _push_spans(c, seg_src)
                pushed = d / "push.mp4"
                if fx.push_in(raw, pushed, spans, start_zoom=PUSH_START, amt=PUSH_AMT):
                    pushed.replace(raw)
                    applied["push_in"] = len(spans)
            except Exception as e:
                log.warning("push-in failed: %s", e)

        seg_in = [s for s in seg_src if s["e"] > c["start"] and s["s"] < c["end"]]
        if A.get("asr_draft") and sub_lang != "none" and seg_in and not story and not refined:
            progress(f"📝 Точные субтитры {i}/{len(clips)}…")
            seg_in = _refine_subs(src, c, seg_src, st.get("content", "auto"))
        # где в клипе звучат реплики (время клипа; и при выключенных субтитрах): под ними музыка к фильму
        # уходит вниз. Тайминг — до правок ИИ и перевода, они время слов не улучшают
        c["_speech"] = [(max(0.0, x["s"] - c["start"]), x["e"] - c["start"])
                        for sg in seg_in for x in (sg.get("words") or [sg])
                        if x["e"] > c["start"] and x["s"] < c["end"]]
        # для запикивания — слова как сказаны: субтитры могут быть выключены, переведены или исправлены ИИ
        spoken = [w for sg in seg_in for w in (sg.get("words") or [])]
        word_level = True
        if sub_lang == "none":
            seg_in = []
        elif seg_in and use_llm and st.get("subfix", "on") == "on" and (sub_lang == "orig" or sub_lang == lang):
            progress(f"✍️ ИИ правит субтитры {i}/{len(clips)}…")
            kind = {"mlbb": "стрим Mobile Legends", "pubg": "стрим PUBG Mobile", "movie": "сцена из фильма",
                    "game": f"стрим {A.get('game') or 'игры'}"}
            with ai.spare_sub(not st.get("_guest")):
                seg_in = ai.fix_subs(seg_in, lang or "ru", kind.get(st.get("content"), "") +
                                     (f", видео: {A['src_title'][:80]}" if A.get("src_title") else ""))
        elif sub_lang != "orig" and sub_lang != lang and seg_in and use_llm:
            try:
                with ai.spare_sub(not st.get("_guest")):
                    seg_in = ai.translate(seg_in, sub_lang)
                word_level = False
            except Exception as e:
                log.warning("translate failed: %s", e)
        applied["subs"] = len(seg_in)
        applied["subs_lang"] = (lang if sub_lang == "orig" else sub_lang) or ""
        inserts = []
        if st.get("review") == "on" and use_llm:
            progress(f"🎙 Пишу и озвучиваю комментарий {i}/{len(clips)}…")
            vlang = sub_lang if sub_lang in ai.LANG_NAMES else (lang if lang in ai.LANG_NAMES else "ru")
            try:
                inserts = review.prepare(seg_src, c["start"], c["end"], vlang, d)
            except Exception as e:
                log.warning("review failed: %s", e)
        lay = None if movie else _game_layout(raw, c, info, st)

        def write_subs(lay, c=c, d=d, seg_in=seg_in, word_level=word_level, inserts=inserts):
            style = style_of(st, lay)
            if movie:
                # ник стримера/кампании (/watermark для игр) на фильм не ставим: только свой знак кино-канала
                style.update(movie=True, res_h=movie_size(st)[1], movie_hook=c.get("hook", ""),
                             part_label=f"Часть {c['part']}" if c.get("parts", 1) > 1 else "",
                             mark=st.get("mark_kino") or ("" if st.get("_guest") else own_label("kino")), camp="")
            if c.get("tags"):
                style["tags"] = c["tags"]
            c["_style"] = style
            subs.build_ass(d / "subs.ass", seg_in, c["start"], c["end"],
                           plate_text(c) if content in GAMES else c.get("title", ""), word_level,
                           overlay=review.overlay_words(inserts), mute=review.windows(inserts),
                           style=style, labels=c.get("labels"))

        def plain_layout(c=c, raw=raw, write_subs=write_subs):
            old = _game_layout(raw, c, info, st, edit=False)
            write_subs(old)
            return old

        write_subs(lay)
        local_cuts = c.get("cuts") or ([] if "orig_start" in c else
                                       [x - c["start"] for x in cuts if c["start"] < x < c["end"]])
        if movie:
            out = _frame_movie(raw, d, local_cuts, c["end"] - c["start"], info, *movie_size(st))
        else:
            out = _frame(raw, d, local_cuts, c["end"] - c["start"], info, st, lay, plain_layout)
        if inserts:
            mixed = d / "mixed.mp4"
            review.mix(out, inserts, mixed)
            out = mixed
        # запикивание — до эффектов: замедление на киле сдвигает время, и писк ушёл бы мимо слова
        if st.get("censor") == "on" and info["audio"]:
            shown = [w for sg in seg_in for w in (sg.get("words") or [])] if word_level else []
            bad = sorted({(round(w["s"] - c["start"], 2), round(w["e"] - c["start"], 2)) for w in spoken + shown
                          if subs.SWEAR.search(w["w"])})
            if bad:
                try:
                    bp = d / "beep.mp4"
                    media.beep(out, bp, bad)
                    out = bp
                except Exception as e:
                    log.warning("beep failed: %s", e)
        out = _finish(out, d, c, st, info, progress, i, len(clips))
        pre = out
        out = _teaser(out, d, c, st, info)
        shift = 0.0
        if out is not pre:
            applied["teaser"] = True
            if test:   # тизер сдвигает реплики — для замера громкости речи
                try:
                    shift = max(0.0, media.probe(out)["duration"] - media.probe(pre)["duration"])
                except Exception:
                    pass
        before_music = out
        out = _music(out, pre, d, c, st, info)
        if out is not before_music:
            applied["music"] = "фоновая из /music"
        body_end = None
        if st.get("loop", "auto") == "on" or (st.get("loop", "auto") == "auto" and st.get("content") in GAMES):
            try:
                lp = d / "loop.mp4"
                media.loopify(out, lp)
                out = lp
            except Exception as e:
                log.warning("loop failed: %s", e)
        if st.get("pbar", "auto") == "on" or (st.get("pbar", "auto") == "auto" and st.get("content") in GAMES):
            try:
                pb = d / "pbar.mp4"
                media.progress_bar(out, pb, media.probe(out)["duration"])
                out = pb
            except Exception as e:
                log.warning("progress bar failed: %s", e)
        if movie and wants_edit(st, c) and c.get("part", 1) == c.get("parts", 1):
            before_hero = out
            out = _hero_outro(src, out, d, c, A, info, progress, i, len(clips), st)
            applied["hero"] = 0.0
            if out is not before_hero:
                applied["hero"] = 1.0
                applied.update(c.pop("_hero_track", {}))
                if test:   # где кончается сама сцена и начинается эдит — для замера громкости
                    try:
                        body_end = media.probe(before_hero)["duration"]
                        applied["hero"] = round(media.probe(out)["duration"] - body_end, 1)
                    except Exception:
                        pass
        progress(f"💎 Финальное качество {i}/{len(clips)}…")
        pi = media.probe(out)
        rw, rh = pi["w"], pi["h"]
        try:   # единственный «выдающий» проход: кодек по профилю, громкость, цвет, 1440p
            fin = d / "fin.mp4"
            rw, rh = enc.finalize(out, fin, prof, media.FPS, pi["w"], pi["h"], pi["audio"],
                                  enc.tg_cap_kbps(pi["duration"]), af=_loud_filter(out) if pi["audio"] else "")
            out = fin
        except Exception as e:
            log.warning("finalize failed: %s — retry simple (fast, one-pass loudnorm)", e)
            try:   # промежуточный файл почти без потерь — отдавать его нельзя: кино > 50 МБ не уйдёт в Telegram
                fin = d / "fin.mp4"
                rw, rh = enc.finalize(out, fin, "fast", media.FPS, pi["w"], pi["h"], pi["audio"],
                                      enc.tg_cap_kbps(pi["duration"]))
                out = fin
            except Exception as e2:
                log.warning("simple finalize failed too: %s", e2)
                out = _loudnorm(out, d)   # хотя бы громкость −14 LUFS
        final = d / f"short_{i}.mp4"
        out.replace(final)
        cov = _cover(src, d, c, A, info, movie, i) if st.get("cover", "on") == "on" else None
        raw.unlink(missing_ok=True)
        title = c.get("title", "")
        if c.get("parts", 1) > 1:
            title = f"{title} | Часть {c['part']}" if title else f"Часть {c['part']}"
        r = {"path": final, "title": title, "start": c.get("orig_start", c["start"]),
             "part": c.get("part", 0), "parts": c.get("parts", 1), "series": c.get("series", ""),
             "end": c.get("orig_end", c["end"]),
             "type": c.get("type", ""), "content": content, "index": i, "total": len(clips),
             "text": c.get("text", ""), "mood": c.get("mood"), "music": c.get("music", ""),
             "w": rw, "h": rh,
             "film": st.get("film") or film_name(A) or A.get("src_title", ""), "cover": cov,
             "cover_text": cover.cover_text(c) if cov else "",
             "game_name": A.get("game", ""), "pattern": c.get("pattern", ""),
             "dur": round(pi["duration"], 2),
             "spans": [(b[0], b[1]) for b in c.get("beats") or [] if b[2] != "hook"],
             "applied": applied, "body_end": body_end,
             "speech": [(a + shift, b + shift) for a, b in c.get("_speech") or []]}
        if on_clip:
            on_clip(r)  # отправляем сразу и удаляем, чтобы не копить на диске
            final.unlink(missing_ok=True)
            if cov:
                cov.unlink(missing_ok=True)
            shutil.rmtree(d, ignore_errors=True)   # промежуточные файлы клипа (framed, music, hero…) больше не нужны
        results.append(r)
    return results


def _keep_intervals(c, segments, st, info):
    """Куски клипа без пауз (время от начала клипа). None — резать нечего."""
    mode = st.get("jumpcut", "auto")
    if mode == "off" or not info["audio"] or c.get("labels") or st.get("review") == "on":
        return None
    if mode == "auto" and st.get("content") in GAMES:
        return None   # в игре тишина — это часто сам бой: вместе с «паузой» уходило событие, о котором клип
    L = c["end"] - c["start"]
    words = sorted((max(0.0, w["s"] - c["start"]), min(L, w["e"] - c["start"]))
                   for s in segments for w in (s.get("words") or [])
                   if w["e"] > c["start"] and w["s"] < c["end"])
    speech = sum(b - a for a, b in words)
    if not words or (mode == "auto" and speech < L * 0.35):
        return None  # почти без речи — это экшен, не трогаем
    protect = [(t - 2.0, t + 2.0) for t in c.get("fx_t", [])]  # вокруг килов ничего не режем
    pad, gap_min = 0.15, 0.6
    keep, cur = [], [0.0, min(L, words[0][1] + pad)]
    for a, b in words[1:]:
        gap = (cur[1], a - pad)
        in_fx = any(not (gap[1] <= p or gap[0] >= q) for p, q in protect)
        if gap[1] - gap[0] >= gap_min and not in_fx:
            keep.append(tuple(cur))
            cur = [max(0.0, a - pad), min(L, b + pad)]
        else:
            cur[1] = min(L, max(cur[1], b + pad))
    cur[1] = L if L - cur[1] < 1.0 else cur[1] + 0.3
    keep.append(tuple(cur))
    removed = L - sum(b - a for a, b in keep)
    floor = max(float(st.get("camp_min") or 0), GAME_MIN if st.get("content") in GAMES else 0.0)
    if floor and L - removed < floor + 0.5:   # после вырезания пауз ролик стал бы короче 15 с — не режем
        return None
    return keep if removed >= 1.0 else None


def _remap(c, segments, keep):
    """Пересчёт времени после вырезания пауз: клип начинается с 0."""
    def m(t):
        acc = 0.0
        for a, b in keep:
            if t <= a:
                return acc
            if t <= b:
                return acc + t - a
            acc += b - a
        return acc
    L = sum(b - a for a, b in keep)
    st0 = c["start"]
    segs = []
    for s in segments:
        if s["e"] <= c["start"] or s["s"] >= c["end"]:
            continue
        ws = [{**w, "s": m(w["s"] - st0), "e": m(w["e"] - st0)} for w in s.get("words") or []]
        ws = [w for w in ws if w["e"] > w["s"]]
        segs.append({**s, "s": m(s["s"] - st0), "e": m(s["e"] - st0), "words": ws})
    c2 = {**c, "orig_start": c.get("orig_start", c["start"]), "orig_end": c.get("orig_end", c["end"]),
          "start": 0.0, "end": L, "fx_t": [m(t) for t in c.get("fx_t", [])]}
    if c.get("tags"):
        c2["tags"] = [(m(a), m(a) + b - a, t) for a, b, t in c["tags"]]
    if c.get("_swell"):   # кульминация и склейки фильма — уже во времени клипа, переносим на новую шкалу
        c2["_swell"] = [(m(a), m(b)) for a, b in c["_swell"] if m(b) > m(a)]
    if c.get("cuts"):
        c2["cuts"] = sorted({round(m(x), 3) for x in c["cuts"] if 0.3 < m(x) < L - 0.3})
    return segs, c2


MOVIE_GAP = (0.7, 3.0)   # фильм: «пустые» паузы между репликами, которые сокращаем (длиннее — экшен, не трогаем)
MOVIE_PAD = 0.15         # сколько тишины оставляем у реплики с каждой стороны
LEAD_MAX = 0.5           # ролик фильма начинается с реплики: первое слово не позже этого


def _movie_keep(c, segments, info):
    """Фильм: куски без пустых пауз 0,7–3 с между репликами (время клипа). Длинная тишина (драка, взгляд),
    кульминация и почти бессловесные ролики не режутся. Тишину перед первой репликой (до 3 с) убираем —
    ролик начинается с реплики. None — резать нечего."""
    if not info.get("audio"):
        return None
    L = c["end"] - c["start"]
    words = sorted((max(0.0, w["s"] - c["start"]), min(L, w["e"] - c["start"]))
                   for s in segments for w in (s.get("words") or [])
                   if w["e"] > c["start"] and w["s"] < c["end"])
    words = [(a, b) for a, b in words if b > a]
    if not words or sum(b - a for a, b in words) < L * 0.35:
        return None
    lo, hi = MOVIE_GAP
    pad = MOVIE_PAD
    protect = list(c.get("_swell") or [])
    first = words[0][0]
    start = max(0.0, first - pad) if LEAD_MAX < first <= hi else 0.0
    keep, cur, prev_end = [], [start, min(L, words[0][1] + pad)], words[0][1]
    for a, b in words[1:]:
        silence = a - prev_end
        g0, g1 = prev_end + pad, a - pad
        in_cl = any(not (g1 <= p or g0 >= q) for p, q in protect)
        if lo <= silence <= hi and not in_cl:
            keep.append(tuple(cur))
            cur = [max(0.0, a - pad), min(L, b + pad)]
        else:
            cur[1] = min(L, max(cur[1], b + pad))
        prev_end = max(prev_end, b)
    cur[1] = L   # хвост после последней реплики — реакция героя, оставляем
    keep.append(tuple(cur))
    removed = L - sum(b - a for a, b in keep)
    return keep if removed >= 1.0 else None


PUSH_AMT = 0.08     # наезд на ключевой фразе: +8 % масштаба
PUSH_START = 0.15   # первые ~1,8 с — крупный план (+15 %), потом плавно к обычному


def _push_spans(c, segments) -> list[tuple[float, float]]:
    """Где делать наезд (время клипа): первая реплика (крючок, до 4 с) и кульминация."""
    out = []
    segs = sorted((s for s in segments if s["e"] > c["start"] and s["s"] < c["end"]), key=lambda s: s["s"])
    if segs:
        a = max(0.0, segs[0]["s"] - c["start"])
        out.append((a, min(a + 4.0, segs[0]["e"] - c["start"])))
    out += [(a, b) for a, b in (c.get("_swell") or []) if b - a >= 0.5]
    return [(round(a, 2), round(b, 2)) for a, b in out if b > a]


def _music(out, pre, d, c, st, info):
    """Фоновая музыка (/music) — после тизера, чтобы она не обрывалась и не начиналась заново после него.
    На килах почти молчит (их звук — главное), под голосом уходит вниз."""
    if st.get("music") != "on":
        return out
    try:
        shift = 0.0
        if out is not pre:   # тизер добавил кусок в начало — музыка входит после него, килы сдвигаются
            shift = max(0.0, media.probe(out)["duration"] - media.probe(pre)["duration"])
        quiet = [(t + shift - 0.3, t + shift + 1.5) for t in (c.get("fx_t") or [])]
        dst = d / "music.mp4"
        if fx.add_music(out, dst, has_audio=info["audio"], quiet=quiet, start=shift):
            return dst
    except Exception as e:
        log.warning("music failed: %s", e)
    return out


def plate_text(c: dict) -> str:
    """Что написано на плашке в начале: честный вопрос, на который клип отвечает, иначе суть момента."""
    return c.get("question") or c.get("title", "")


def _teaser(out, d, c, st, info):
    mode = st.get("teaser", "auto")
    if mode == "off" or not info["audio"] or c.get("labels"):
        return out
    if mode == "auto" and st.get("content") not in GAMES:
        return out
    t = max(c.get("fx_t") or [0.0], default=0.0)
    if c.get("fx_t"):
        t = c["fx_t"][-1] if c.get("fx_big", 0) < 6 else c["fx_t"][0]
    if t < 4.0:  # яркий момент и так в начале
        return out
    try:
        dst = d / "teaser.mp4"
        plate = ""
        if t - 0.53 >= 4.5 and (what := plate_text(c)) and c.get("_style", {}).get("title") == "hook":
            subs.build_ass(d / "plate.ass", [], 0.0, 1.5, what, style={**c["_style"], "tags": None, "mark": "", "camp": "", "own_chan": "",
                                                                        "_guest": True, "bar_y": 0})
            plate = "plate.ass"
        media.teaser(out, t + 0.3, dst, plate=plate)
        return dst
    except Exception as e:
        log.warning("teaser failed: %s", e)
        return out


def _game_layout(raw, c, info, st, edit=True):
    if st.get("mode") != "game" or info["w"] <= info["h"]:
        return None
    if edit and st.get("content") in GAMES and not c.get("labels"):
        try:
            lay = editor.plan(raw, info["w"], info["h"], st["content"])
            if lay:
                log.info("editor: %s", [s["kind"] for s in lay["shots"]])
                return lay
        except Exception as e:   # не разобрались — обычная раскладка, нарезка идёт дальше
            log.warning("editor plan failed: %s", e)
    try:
        lay = gamecam.plan(raw, c["end"] - c["start"], info["w"], info["h"], st.get("content", "mlbb"),
                           use_ai=st.get("director", "on") == "on", events=c.get("fx_t", []),
                           bar=True)
        log.info("gamecam: %s, ai=%s, shots=%d", lay["layout"], lay["ai"], len(lay["shots"]))
        return lay
    except Exception as e:
        log.warning("gamecam plan failed: %s", e)
        return None


def _frame(raw, d, local_cuts, dur, info, st, lay=None, redo=None):
    out = d / "framed.mp4"
    if lay:
        try:
            if lay["layout"] == "editor":
                editor.render(raw, out, "subs.ass", lay, info["w"], info["h"])
            else:
                gamecam.render(raw, out, "subs.ass", lay, info["w"], info["h"])
            return out
        except Exception as e:
            log.warning("%s failed: %s", lay["layout"], e)
            if redo and lay["layout"] == "editor":   # субтитры стояли под эту раскладку — собираем их заново
                return _frame(raw, d, local_cuts, dur, info, st, redo())
    try:
        shots = reframe.plan(raw, local_cuts, dur, info["w"], info["h"], st.get("mode", "auto"))
        reframe.render(raw, out, "subs.ass", shots, info["w"], info["h"])
    except Exception as e:  # запасной простой режим, чтобы клип всё равно получился
        log.warning("smart reframe failed: %s", e)
        media.render(raw, out, "subs.ass", "blur", info["w"], info["h"])
    return out


def _frame_movie(raw, d, local_cuts, dur, info, out_w=MOVIE_W, out_h=MOVIE_H):
    """Кадр кино (1:1 или весь экран 9:16): в каждом плане камера держит лицо (плавно, без дёрганий),
    без размытого фона."""
    out = d / "framed.mp4"
    try:   # склейки — по кадрам самого куска: в тёмных сценах разбор фильма их почти не видит
        exact = media.cut_points(raw)
        half = 0.5 / media.FPS   # стык — между кадрами, иначе первый кадр куска получит чужое кадрирование
        local_cuts = sorted(exact + [x - half for x in local_cuts if all(abs(x - y) > 0.2 for y in exact)])   # стыки кусков — тоже
    except Exception as e:
        log.warning("точные склейки: %s", e)
    try:
        shots = reframe.plan(raw, local_cuts, dur, info["w"], info["h"], "crop", aspect=out_w / out_h, film=True)
    except Exception as e:
        log.warning("movie reframe plan failed: %s", e)
        cw = int(info["h"] * out_w / out_h) // 2 * 2
        shots = [{"s": 0.0, "e": dur, "kind": "track", "keys": [(0.0, max(0, (info["w"] - cw) // 2))]}]
    reframe.render(raw, out, "subs.ass", shots, info["w"], info["h"], aspect=out_w / out_h,
                   out_w=out_w, out_h=out_h, enc=MOVIE_ENC, post=MOVIE_POST)
    return out


STORY_XF = 0.12      # склейка сцен: звук двух сцен перетекает 0.12 с (центр — ровно на стыке картинки)
STORY_LEVEL_MAX = 6.0   # выравнивание громкости сцен: не больше ±6 дБ


def _piece_lufs(p: Path) -> float | None:
    """Громкость куска (LUFS, по речи — ebur128 отбрасывает тишину). None — не измерить/тишина."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(p), "-vn", "-af", "ebur128", "-f", "null",
                            "-"], capture_output=True, text=True, timeout=media.FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    m = re.findall(r"I:\s*(-?[\d.]+) LUFS", r.stderr)
    try:
        v = float(m[-1]) if m else None
    except ValueError:
        return None
    return v if v is not None and v > -60 else None


def _story_raw(src, d, beats, raw, crop, has_audio, logos=None):
    """Куски фильма (в порядке показа) → один файл.
    Картинка склеивается встык. Звук — с перекрытием STORY_XF: у каждого куска берём чуть звука
    до и после него из фильма, и соседние куски плавно перетекают, без щелчка и без провала тишины;
    длина звука при этом совпадает с картинкой. Громкость реплик разных сцен выравниваем (±6 дБ),
    чтобы одна сцена не была тише другой."""
    parts = []
    for k, (a, b, _) in enumerate(beats):
        p = d / f"beat_{k}.mp4"
        media.extract(src, a, b, p, crop=crop, logos=logos)
        parts.append(p)
    if len(parts) == 1:
        parts[0].replace(raw)
        return
    n, h = len(parts), STORY_XF / 2
    ins, chain = [], ""
    for p in parts:
        ins += ["-i", p.name]
    if has_audio:
        auds = []
        for k, (a, b, _) in enumerate(beats):
            ln = media.probe(parts[k])["duration"]   # картинка куска — по кадрам
            pre = h if k > 0 and a >= h else 0.0
            post = h if k < n - 1 else 0.0
            w = d / f"beat_{k}.wav"
            media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a - pre:.3f}", "-i", str(src), "-t",
                       f"{ln + pre + post:.3f}", "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "48000", str(w)])
            auds.append((w, pre, post))
        levels = [_piece_lufs(w) for w, _, _ in auds]
        known = sorted(v for v in levels if v is not None)
        target = known[len(known) // 2] if known else None
        for k, (w, pre, post) in enumerate(auds):
            ins += ["-i", w.name]
            gain = 0.0
            if target is not None and levels[k] is not None:
                gain = max(-STORY_LEVEL_MAX, min(STORY_LEVEL_MAX, target - levels[k]))
            chain += f"[{n + k}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume={gain:.2f}dB[a{k}];"
        log.info("история: громкость кусков %s LUFS → к %s", [round(v, 1) if v else None for v in levels], target)
        cur = "a0"
        for k in range(1, n):
            nxt = f"x{k}" if k < n - 1 else "a"
            d_x = min(STORY_XF, auds[k - 1][2] + auds[k][1])
            if d_x > 0:
                chain += f"[{cur}][a{k}]acrossfade=d={d_x:.3f}:c1=tri:c2=tri[{nxt}];"
            else:   # кусок с самого начала фильма — без запаса, просто встык
                chain += f"[{cur}][a{k}]concat=n=2:v=0:a=1[{nxt}];"
            cur = nxt
    vids = "".join(f"[{k}:v]" for k in range(n))
    g = chain + f"{vids}concat=n={n}:v=1:a=0[v]"
    (d / "story.txt").write_text(g)
    maps = ["-map", "[v]"] + (["-map", "[a]"] if has_audio else [])
    media.run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex_script", "story.txt", *maps,
               "-r", str(media.FPS), *enc.MID, *(enc.MID_A if has_audio else []), raw.name], cwd=d)
    for p in parts:
        p.unlink(missing_ok=True)
    for p in d.glob("beat_*.wav"):
        p.unlink(missing_ok=True)


def _remap_story(c, segments, cuts):
    """Время сюжетного ролика: куски идут подряд с 0. Слова, склейки фильма внутри кусков, стыки кусков
    и кульминация (для подъёма музыки) переводятся на шкалу ролика."""
    fps = media.FPS
    out_t, spans = 0.0, []
    for a, b, role in c["beats"]:
        ln = round((b - a) * fps) / fps   # extract режет по кадрам — время ролика тоже по кадрам
        spans.append((out_t, out_t + ln, a, b, role))
        out_t += ln
    L = out_t
    segs = []
    for o0, o1, a, b, _ in spans:
        for sg in segments:
            if sg["e"] <= a or sg["s"] >= b:
                continue
            ws = [{**w, "s": o0 + max(0.0, w["s"] - a), "e": o0 + min(b, w["e"]) - a}
                  for w in sg.get("words") or [] if w["e"] > a and w["s"] < b]
            ws = [w for w in ws if w["e"] > w["s"]]
            if sg.get("words") and not ws:
                continue
            text = " ".join(w["w"].strip() for w in ws) if ws else sg.get("t", "")
            segs.append({**sg, "s": o0 + max(0.0, sg["s"] - a), "e": o0 + min(b, sg["e"]) - a,
                         "t": text, "words": ws})
    segs.sort(key=lambda x: x["s"])
    local = [o0 for o0, *_ in spans[1:]]
    for o0, o1, a, b, _ in spans:
        local += [o0 + x - a for x in cuts if a + 0.3 < x < b - 0.3]
    swell = []
    if c.get("climax"):
        ca, cb = c["climax"]
        for o0, o1, a, b, role in spans:
            if role != "hook" and a <= ca < b:
                swell.append((o0 + ca - a, o0 + min(cb, b) - a))
                break
    if not swell:
        swell = [(o0, o1) for o0, o1, a, b, role in spans if role == "climax"][:1]
    mb = ai.main_beat(c["beats"])
    c2 = {**c, "orig_start": c["start"], "orig_end": c["end"], "start": 0.0, "end": L,
          "cuts": sorted(set(round(x, 3) for x in local)), "_swell": swell,
          "scene_a": mb[0], "scene_b": mb[1]}
    log.info("история: %d кусков, %.1f с, кульминация %s", len(spans), L, swell)
    return segs, c2


def _loud_filter(out) -> str:
    """Замер громкости (1-й проход loudnorm) → точный фильтр для финального прохода enc.finalize.
    Громкость выравнивается там же, где кодируется картинка, — звук пережимается один раз."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(out), "-vn", "-af",
                            f"loudnorm=I={enc.LOUDNESS}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=media.FFMPEG_TIMEOUT)
        m = json.loads(r.stderr[r.stderr.rfind("{"):r.stderr.rfind("}") + 1])
        return (f"loudnorm=I={enc.LOUDNESS}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
                f"offset={m['target_offset']}:linear=true")
    except Exception as e:
        log.warning("loudness measure failed: %s", e)
        return ""   # finalize сделает однопроходное выравнивание


def _loudnorm(out, d):
    """Выравнивание громкости до −14 LUFS (норма YouTube/TikTok), пик не выше −1.5 dBTP.
    Два прохода loudnorm: сначала замер, потом точная подгонка. Видео не перекодируем."""
    try:
        if not media.probe(out).get("audio"):
            return out
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(out), "-vn", "-af",
                            f"loudnorm=I={enc.LOUDNESS}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=media.FFMPEG_TIMEOUT)
        m = json.loads(r.stderr[r.stderr.rfind("{"):r.stderr.rfind("}") + 1])
        if abs(float(m["input_i"]) - float(enc.LOUDNESS)) < 1.0:   # и так в норме
            return out
        af = (f"loudnorm=I={enc.LOUDNESS}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
              f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}"
              ":linear=true")
        dst = d / "loud.mp4"
        media.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-c:v", "copy", "-af", af, "-ar", "48000",
                   "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)])
        return dst
    except Exception as e:
        log.warning("loudnorm failed: %s", e)
        return out


def _cover(src, d, c, A, info, movie, i):
    """Обложка: кадр героя из сцены (если нашли лицо) + текст от ИИ."""
    try:
        a = c.get("scene_a", c.get("orig_start", c["start"]))
        b = c.get("scene_b", c.get("orig_end", c["end"]))
        pick = A.get("cover", {}).get((round(a, 2), round(b, 2)))
        if not pick and movie:
            faces = outro._scene_faces(src, a, b, A["info"])
            if faces:
                f = max(faces, key=lambda f: f["w"])
                pick = (f["t"], f["x"], f["y"])
        if not pick:
            pick = ((a + b) / 2, 0.5, 0.45)
        area = outro.picture_area(A["info"], A.get("letterbox") if movie else None)
        keep = outro.subtitle_keep(src, A["info"], area, A) if movie else 0.95
        return cover.make(src, A["info"], pick[0], pick[1], pick[2], cover.cover_text(c), d / f"cover_{i}.jpg",
                          area, keep, delogo.to_src(A.get("logos"), A.get("letterbox")) if movie else None)
    except Exception as e:
        log.warning("cover: %s", e)
        return None


def wants_edit(st: dict, c: dict) -> bool:
    """Нужен ли эдит про героя. «Авто» — только после сильного момента, который назвал ИИ."""
    mode = st.get("kino_outro", "auto")
    return mode == "on" or mode == "auto" and c.get("strong") in ai.STRONG


def _hero_outro(src, out, d, c, A, info, progress, i, total, st=None):
    """Последняя часть сцены: в конце — короткий эдит про героя (крупные планы, slow-mo, бас)."""
    a, b = c.get("scene_a", c.get("orig_start", c["start"])), c.get("scene_b", c.get("orig_end", c["end"]))
    st = st or {}
    try:
        progress(f"🎬 Эдит про героя {i}/{total}…")
        track, first, piece = outro.plan_music(c.get("music", ""), c.get("_track"))   # склейки в долю бита
        style = outro.pick_style(st.get("edit_style", "whip"))
        picks = []
        if style == "whip":   # как в рефе «Ярость»: 5 быстрых планов в долю, смаз между ними, долгий финал
            picks = outro.whip_sequence(src, a, b, A.get("cuts") or [], d, outro.track_beat(track, first),
                                        A["info"], A)
            if not picks:
                style = "teal"
        if not picks:
            picks = outro.find_hero_shots(src, a, b, A.get("cuts") or [], d, piece, A["info"], A)
        if not picks:
            log.info("hero outro: крупных планов лица не нашёл — без эдита")
            return out
        log.info("hero outro: стиль %s, планы %s", style, [round(p[0], 1) for p in picks])
        area = outro.picture_area(A["info"], A.get("letterbox"))
        keep = outro.subtitle_keep(src, A["info"], area, A)
        mw, mh = movie_size(st)
        edit = outro.build(src, A["info"], picks, mw, mh, d, MOVIE_ENC, piece, style, area, keep,
                           delogo.to_src(A.get("logos"), A.get("letterbox")))
        dst = d / "hero.mp4"
        outro.attach(out, edit, dst, MOVIE_ENC, track, first)
        if track:   # какой трек звучит — чтобы снять его, если YouTube потом предъявит права
            c["_hero_track"] = {"track": track.stem, "track_id": outro.track_id(track), "track_free": outro.is_free(track)}
        edit.unlink(missing_ok=True)
        return dst
    except Exception as e:
        log.warning("hero outro failed: %s", e)
        return out


def _finish(out, d, c, st, info, progress, i, total):
    """Эффекты на килах и тихая музыка к фильму (фоновая музыка к клипу — в _music, после тизера)."""
    fx_mode = st.get("fx", "auto")
    want_fx = fx_mode == "on" or (fx_mode == "auto" and st.get("content") in GAMES)
    if want_fx and c.get("fx_t"):
        progress(f"💥 Эффекты {i}/{total}…")
        try:
            dst = d / "fx.mp4"
            big = c["fx_t"][0] if c.get("fx_big", 0) >= 6 else None
            fx.punch(out, dst, c["fx_t"], slowmo_at=big, has_audio=info["audio"])
            out = dst
            c.setdefault("_applied", {})["fx"] = True
        except Exception as e:
            log.warning("fx failed: %s", e)
    if st.get("music") != "on" and st.get("content") == "movie" and st.get("movie_music", "off") == "on":
        # кино: тихая музыка по настроению сцены (data/music/drama, tension…), под речью приглушается
        try:
            dst = d / "music.mp4"
            c["_track"] = outro.edit_track(c.get("music", ""))   # один трек на ролик, как у референса
            if c["_track"] and fx.add_mood_music(out, dst, c.get("music", ""), has_audio=info["audio"], track=c["_track"],
                                 swell=c.get("_swell") or (), speech=c.get("_speech") or ()):
                out = dst
                tr = c["_track"]
                c.setdefault("_applied", {}).update(track_id=outro.track_id(tr), track_free=outro.is_free(tr))
                c.setdefault("_applied", {})["music"] = "к фильму" + (
                    f", настроение «{c['music']}»" if c.get("music") else "") + (
                    f", трек {Path(str(tr)).name}" if tr else "")
        except Exception as e:
            log.warning("movie music failed: %s", e)
    return out


# ---------- Топ-5 ----------

def compile_top(src: Path, workdir: Path, st: dict, A: dict, progress, k=5, piece=(6, 22)):
    """Один шортс из k лучших моментов: #5 … #1 (лучший в конце)."""
    if _with_detected(st, A).get("content") == "movie" and st.get("_rights") != "clean":
        piece = (piece[0], SAFE_MAX // k)   # права не подтверждены: вся подборка короче минуты
    parts = choose(A, {**st, "ranges": None, "pick": "best"}, k, lengths=piece)
    if not parts:
        raise RuntimeError("Не нашёл ярких моментов для подборки")
    parts.sort(key=lambda c: c.get("score", 0))  # слабый первым, лучший — последним
    d = workdir / "top"
    d.mkdir(exist_ok=True)
    _quality(_with_detected(st, A), A)   # кусочки и итог — с одной частотой кадров
    listing, t, segs, labels, cuts_all, fx_t = [], 0.0, [], [], [], []
    for j, c in enumerate(parts):
        p = d / f"p{j}.mp4"
        media.extract(src, c["start"], c["end"], p)
        listing.append(f"file '{p.name}'")
        L = c["end"] - c["start"]
        num = len(parts) - j
        labels.append((t, t + L, f"#{num} {c.get('title') or ''}".strip()))
        for s in A["segments"]:
            if s["e"] > c["start"] and s["s"] < c["end"]:
                sh = t - c["start"]
                segs.append({**s, "s": s["s"] + sh, "e": s["e"] + sh,
                             "words": [{**w, "s": w["s"] + sh, "e": w["e"] + sh}
                                       for w in s.get("words", [])
                                       if c["start"] <= w["s"] < c["end"]]})
        fx_t += [t + x for x in c.get("fx_t", [])]
        if j:
            cuts_all.append(t)
        t += L
    (d / "list.txt").write_text("\n".join(listing))
    joined = workdir / "top_src.mp4"
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", "list.txt",
               "-c", "copy", str(joined)], cwd=d)
    A2 = {**A, "segments": segs, "events": [], "cuts": cuts_all, "score": np.zeros(int(t) + 1)}
    clip = {"start": 0.0, "end": t, "title": "", "labels": labels, "cuts": cuts_all,
            "fx_t": fx_t, "fx_big": 0, "type": "kill", "text": "Топ-5 моментов"}
    res = render(joined, workdir, {**st, "fx": "on" if st.get("fx") != "off" else "off"}, A2,
                 [clip], progress)
    res[0]["title"] = "🏆 Топ-5 моментов"
    return res[0]

