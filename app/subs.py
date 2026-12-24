"""Генерация субтитров ASS в стиле Shorts: крупно, 2–3 слова, текущее слово подсвечено."""
import re
from pathlib import Path

from . import config as cfg

RESET = r"{\c&HFFFFFF&}"


def _ts(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


# libass не рисует цветные эмодзи: вместо них выходят чужие значки. Убираем их из текста на видео
# (в названии ролика на YouTube эмодзи остаются).
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍⃣\U000E0020-\U000E007F]")


def no_emoji(text: str) -> str:
    t = re.sub(r"\s{2,}", " ", _EMOJI.sub("", text))
    return re.sub(r"\s+([!?.,…])", r"\1", t).strip()


COLORS = {"yellow": "&H00E5FF&", "green": "&H66FF33&", "cyan": "&HFFE500&", "pink": "&HB04DFF&"}
SIZES = {"s": 64, "m": 76, "l": 90}  # 60–75 px — норма для 1080x1920
# позиция: (выравнивание ASS, отступ по вертикали)
POS = {"bottom": (2, 600), "center": (5, 0), "top": (8, 430)}  # низ — выше кнопок приложений


_FONT = None


def font() -> str:
    """Жирный шрифт как у топовых шортсов (Montserrat Black), если установлен."""
    global _FONT
    if _FONT is None:
        import subprocess
        try:
            out = subprocess.run(["fc-list", ":", "family"], capture_output=True, text=True, timeout=60).stdout
        except Exception:
            out = ""
        own = cfg.FONTS_DIR and (Path(cfg.FONTS_DIR) / "Montserrat-Black.ttf").exists()
        _FONT = "Montserrat Black" if ("Montserrat Black" in out or own) else cfg.SUB_FONT
    return _FONT


def _header(style=None) -> str:
    st = style or {}
    f = font()
    size = SIZES.get(st.get("size", "m"), 84)
    if st.get("words") == 1:
        size = int(size * 1.15)
    al, mv = POS.get(st.get("pos", "bottom"), (2, 560))
    if st.get("sub_y") and st.get("pos", "bottom") == "bottom":
        mv = 1920 - st["sub_y"]
    hook_v = st.get("banner_y", 300) + 34
    big_bar = st.get("hook_dark")   # плашка 120 px как в стрим-нарезках — ник крупно
    bar_v = st.get("bar_y", 0) + (22 if big_bar else 6 if st.get("camp") else 14)
    bar_size = 76 if big_bar else 68 if st.get("camp") else 56
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{f},{size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,3,{al},110,170,{mv},1
Style: Title,{f},66,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,3,8,80,80,230,1
Style: Mark,{f},40,&H60FFFFFF,&H000000FF,&H80000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,8,60,60,170,1
Style: Hook,{f},90,&H00000000,&H000000FF,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,1,0,0,8,50,50,{hook_v},1
Style: Camp,{f},66,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,6,2,8,40,40,150,1
Style: Box,{f},20,&H00FFFFFF,&H000000FF,&H00FFFFFF,&H00FFFFFF,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: HookBox,{f},62,&H00141414,&H00141414,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,16,0,5,20,20,0,1
Style: Tag,{f},60,&H00FFFFFF,&H00FFFFFF,&H00D8306B,&H00D8306B,-1,0,0,0,100,100,0,0,3,16,0,5,20,20,0,1
Style: Bar,{f},{bar_size},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,1,0,1,0,0,8,40,40,{bar_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


# ключевые слова — подсвечиваются цветом (числа, килы, герои MLBB, PUBG)
KEYWORDS = re.compile(
    r"^\d+[%x]?$|^(килл?|кил[лыа]?|убил\w*|сэвидж|savage|маньяк|maniac|трипл|triple|дабл|double|"
    r"kill\w*|хэдшот\w*|хедшот\w*|headshot|клатч|clutch|вайп|ace|эйс|топ|победа|victory|лорд|"
    r"черепах\w*|фанни|fanny|лин|ling|госу|gusion|ланс\w*|lancelot|хаябуса|hayabusa|чоу|chou|"
    r"лейла|layla|мия|miya|алукард|alucard|кагура|kagura|бенедетта|benedetta|джулиан|julian|"
    r"чикен|chicken|awm|м416|m416|авм|ульт\w*)$", re.I)
# Мат — по корням, но не внутри обычных слов: «еб» есть в «тебе/себе/хлеба/небо», «бля» — в «употребляет»,
# «хую» — в «страхую». Поэтому «еб/ёб» — только в начале слова или после приставки (заеб, наеб, съеб…).
_EB_PREFIX = (r"(?:за|на|по|у|от|отъ|вы|до|раз|рас|разъ|при|пере|про|об|объ|изъ|подъ|надъ|взъ|съ|въ|недо|"
              r"долбо|долба|осто|зло)?")
SWEAR = re.compile(
    r"(?<!стра)(?<!пло)(?<!ти)(?<!су)(?<!глу)(?<!ли)х[уy][йяеёию]|п[иеё]зд|"   # не «плохую/тихую/сухую»
    r"\b" + _EB_PREFIX + r"[её]б(?:[аеёиоуыюяклнтшщ]|\b)|"
    r"\bбля(?![хшм])|\bсу(?:к[аиеуо]?\b|кин|ч(?:к[аиеуо]\b|ар|онок))|\bмуд(?:а|и[лк]|озвон)|\bпид[оа]?р|"
    r"\bзалуп|\bшлюх|f+u+c+k|\b(?:bull)?shit(?!ake)|\bbitch", re.I)


def censor_word(w: str) -> str:
    core = w.strip(".,!?…")
    if SWEAR.search(core):
        return w.replace(core, core[0] + "*" * (len(core) - 1))
    return w


# Whisper на тишине и музыке «слышит» титры из обучающих видео — на экране их быть не должно.
HALLUCINATION = re.compile(
    r"субтитр\w*\s+(сделал|создавал|делал|подготовил)|редактор субтитров|корректор|"
    r"продолжение следует|спасибо за просмотр|подписывайтесь на (наш )?канал|ставьте лайк|"
    r"dimatorzok|amara\.org|thanks? for watching|subscribe to|"
    r"^\W*(музыка|music|аплодисменты|смех)\W*$", re.I)


# Пометки распознавания о звуках и действиях: «(смеётся)», «[выстрел]». В фильмах они идут подписью «*смеётся*».
_ACT = re.compile(r"^\s*[\(\[]\s*([^\(\)\[\]]{1,30}?)\s*[\)\]]\s*$")
ACTION_SKIP = re.compile(r"^(музык\w*|music|аплодисмент\w*|applause|титр\w*|субтитр\w*|\.*|…)$", re.I)


def _action_text(raw: str) -> str:
    m = _ACT.match(raw or "")
    if not m:
        return ""
    t = " ".join(m.group(1).split()).strip(" .,!?…").lower()
    return "" if not t or len(t.split()) > 3 or ACTION_SKIP.match(t) else t


def split_actions(segments, start: float, end: float):
    """Фильм: вынимает из распознавания пометки в скобках. → (сегменты без них, [(нач, кон, текст)] во времени клипа).
    Служебные «(музыка)», «[аплодисменты]» просто выкидываются, как раньше. Ничего не выдумываем."""
    acts, out = [], []
    dur = end - start

    def add(a, b, raw):
        t = _action_text(raw)
        if t and b > start and a < end:
            a, b = max(0.0, a - start), min(dur, b - start)
            acts.append((a, max(b, min(dur, a + 0.8)), t))
    for sg in segments:
        ws = sg.get("words") or []
        if not ws:
            if _ACT.match(sg.get("t") or ""):
                add(sg["s"], sg["e"], sg["t"])
                continue
            out.append(sg)
            continue
        keep, run = [], []
        for w in ws:
            tok = w["w"].strip()
            if run or tok.startswith(("(", "[")):
                run.append(w)
                if tok.endswith((")", "]")) or len(run) > 4:
                    raw = " ".join(x["w"].strip() for x in run)
                    if _ACT.match(raw):
                        add(run[0]["s"], run[-1]["e"], raw)
                    else:
                        keep += run
                    run = []
                continue
            keep.append(w)
        keep += run
        if keep:
            out.append({**sg, "words": keep, "t": " ".join(x["w"].strip() for x in keep)})
    return out, sorted(acts)


def _action_lines(acts, h: int = 1080) -> list[str]:
    y = int(h * 0.68) + (80 if h < 1500 else 110)   # под основной строкой субтитров
    return [f"Dialogue: 2,{_ts(a)},{_ts(b)},Action,,0,0,0,,{{\\an5\\pos(540,{y})\\fad(80,120)}}*{_esc(t)}*"
            for a, b, t in acts]


def drop_hallucinations(segments):
    return [s for s in segments if not HALLUCINATION.search(s.get("t") or
            " ".join(w["w"] for w in s.get("words", [])))]


# Короткие служебные слова не оставляем в конце строки — они читаются со следующим словом:
# «ПОШЁЛ В» / «ЛЕС» → «ПОШЁЛ» / «В ЛЕС».
GLUE = {"в", "во", "на", "и", "а", "но", "с", "со", "к", "ко", "у", "о", "об", "от", "до", "по", "за",
        "из", "не", "ни", "же", "что", "как", "для", "без", "под", "над", "при", "the", "a", "an", "to",
        "of", "in", "on", "and", "va", "bu", "u"}


def _chunks_from_words(words, max_words=3, max_chars=16, pause=0.6):
    chunks, cur = [], []
    for w in words:
        gap = cur and w["s"] - cur[-1]["e"] > pause
        long = cur and (len(cur) >= max_words or sum(len(x["w"]) + 1 for x in cur) + len(w["w"]) > max_chars)
        if gap or long:
            carry = []
            if long and not gap and len(cur) > 1 and cur[-1]["w"].lower().strip(".,!?…") in GLUE:
                carry = [cur.pop()]   # предлог/союз переносим в следующую строку
            chunks.append(cur)
            cur = carry
        cur.append(w)
        if w["w"][-1:] in ".!?,…":
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def _clean_word(w: str) -> str:
    """Слово на экране: без эмодзи, хвостовых запятых и точек; ?! и многоточие оставляем."""
    w = no_emoji(w)
    return w if w.endswith("...") else w.rstrip(",.;:")


def _words_from_segments(segments):
    """Для переведённого текста таймингов слов нет — распределяем по длине."""
    out = []
    for seg in segments:
        tokens = seg["t"].split()
        if not tokens:
            continue
        total = sum(len(t) + 1 for t in tokens)
        t = seg["s"]
        dur = seg["e"] - seg["s"]
        for tok in tokens:
            d = dur * (len(tok) + 1) / total
            out.append({"s": t, "e": t + d, "w": tok})
            t += d
    return out


def one_line(words):
    """Слова строго по очереди: повтор одного и того же слова (его распознали дважды на стыке кусков) убираем,
    а слово гаснет не позже, чем начинается следующее, — две строки не ложатся друг на друга."""
    out = []
    for w in sorted(words, key=lambda w: w["s"]):
        norm = _clean_word(w["w"]).lower()
        if any(_clean_word(p["w"]).lower() == norm and w["s"] < p["e"] - 0.02 for p in out[-6:]):
            continue
        out.append(dict(w))
    for a, b in zip(out, out[1:]):
        if b["s"] - a["s"] < 0.06:   # начались одновременно — второе чуть позже, иначе первое не показать
            b["s"] = a["s"] + 0.06
            b["e"] = max(b["e"], b["s"] + 0.06)
        a["e"] = min(a["e"], b["s"])
    return out


HOOK_BOX_S = 3.0


def _shrink(text: str, size: int, fits: int) -> str:
    """Строка длиннее, чем влезает, — мельче, а не на две строки."""
    return rf"\fs{max(30, int(size * fits / len(text)))}" if len(text) > fits else ""


def _joined(spans, dur) -> list[tuple]:
    out = []
    for a, b, y in spans:
        if out and out[-1][2] == y and a - out[-1][1] < 0.05:
            out[-1][1] = b
        elif a < dur:
            out.append([a, b, y])
    if out:
        out[-1][1] = dur
    return [tuple(x) for x in out]


def build_ass(path, segments, start: float, end: float, title: str = "",
              word_level: bool = True, upper: bool = True, overlay=None, mute=None,
              style=None, labels=None):
    """style: {color,size,pos,title(bool),mark}; labels: [(s,e,text)] — надписи-заголовки по времени."""
    st = style or {}
    hl = r"{\c" + COLORS.get(st.get("color", "yellow"), COLORS["yellow"]) + "}"
    """segments — сегменты с абсолютным временем; start/end — границы клипа."""
    dur = end - start
    acts = []
    if st.get("movie"):   # подписи действий «*смеётся*» — только в фильмах
        segments, acts = split_actions(segments, start, end)
    segments = drop_hallucinations(segments)
    if word_level:
        words = [w for s in segments for w in s.get("words", [])]
    else:
        words = _words_from_segments(segments)
    words = [
        {"s": max(0.0, w["s"] - start), "e": min(dur, w["e"] - start), "w": w["w"].strip()}
        for w in words if w["e"] > start and w["s"] < end and w["w"].strip()
    ]
    words = [w for w in words if _clean_word(w["w"])]
    if mute:  # во время озвучки показываем её текст вместо оригинальных реплик
        words = [w for w in words if not any(a < (w["s"] + w["e"]) / 2 < b for a, b in mute)]
    if overlay:
        words = words + [dict(w, voice=True) for w in overlay]
    words = one_line(words)
    lines = []
    show_title = st.get("title", "hook")
    if show_title in (True, "on") and title and not labels:
        lines.append(f"Dialogue: 1,{_ts(0)},{_ts(dur)},Title,,0,0,0,,{_esc(title)}")
    hook_end = 0.0
    elif_hook = show_title == "hook" and title and not labels
    if elif_hook and not show_title in (True, "on"):
        hook_end = min(dur, HOOK_BOX_S if st.get("hook_y") else 4.5)
        y = st.get("banner_y", 300)
        txt = hook_text(title)
        h = 280 if "\\N" in txt else 170
        box = ""
        if st.get("hook_dark"):  # как в стрим-нарезках: белый текст на чёрной плашке, 2-я строка жёлтая
            h = 270 if "\\N" in txt else 150
            box = "\\c&H000000&"
            txt = txt.replace("{\\c&H2020E8&}", "").replace("{\\c&H000000&}", "")
            txt = ("{\\c&HFFFFFF&\\3c&H000000&\\bord3}" +
                   txt.replace("\\N", "\\N{\\c&H00D7FF&\\3c&H6B2A00&\\bord6\\fscx112\\fscy112}", 1))
        if st.get("hook_y"):   # белые плашки поверх игры: полоса с ником остаётся видна
            for i, row in enumerate(_wrap2(no_emoji(title.replace("*", "")).upper(), 20)):
                lines.append(f"Dialogue: 3,{_ts(0)},{_ts(hook_end)},HookBox,,0,0,0,,"
                             f"{{\\pos(540,{st['hook_y'] + i * 104})\\fad(0,200){_shrink(row, 62, 22)}}}{_esc(row)}")
        else:
            lines.append(f"Dialogue: 2,{_ts(0)},{_ts(hook_end)},Box,,0,0,0,,"
                         f"{{\\pos(0,{y}){box}\\p1}}m 0 0 l 1080 0 l 1080 {h} l 0 {h}{{\\p0}}")
            lines.append(f"Dialogue: 3,{_ts(0)},{_ts(hook_end)},Hook,,0,0,0,,{txt}")
    for a, b, text in st.get("tags") or []:   # «Попытка №2» — где начинается следующий кусок
        a = max(a, hook_end + 0.2) if hook_end else a
        if b - a > 0.8:
            lines.append(f"Dialogue: 3,{_ts(a)},{_ts(min(b, dur))},Tag,,0,0,0,,"
                         f"{{\\pos(540,{st.get('hook_y') or 800})\\fad(120,200)}}{_esc(text.upper())}")
    for a, b, text in labels or []:
        lines.append(f"Dialogue: 1,{_ts(a)},{_ts(b)},Title,,0,0,0,,{_esc(text)}")
    camp = st.get("camp")
    norm = lambda x: re.sub(r"[\s@_\-.]+", "", (x or "").lower())
    kino = norm(st.get("mark_kino"))

    def game_mark(x):   # знак кино-канала на стриме не ставим — ни с приставкой kino, ни совпадающий с ним
        return "" if not x or re.match(r"^\s*(kino|кино)\b", x, re.I) or (kino and norm(x) == kino) else x
    # на видео всегда либо стример, либо твой канал: без ника — название игрового канала
    mark = camp or game_mark(st.get("mark")) or ("" if st.get("_guest") else
                                                  game_mark(cfg.WATERMARK) or st.get("own_chan", ""))
    if st.get("movie"):   # фильм: только знак кино-канала (/watermark kino), без ника стримера и WATERMARK из .env
        camp, mark = "", st.get("mark") or ""
    if mark and st.get("bar_spans"):   # полоса переезжает вместе с окном лица
        nick = _esc(mark.lstrip("@").upper())
        for a, b, y in _joined(st["bar_spans"], dur):
            lines.append(f"Dialogue: 1,{_ts(a)},{_ts(b)},Bar,,0,0,0,,{{\\an5\\pos(540,{y + 46}){_shrink(nick, 56, 24)}}}"
                         f"{{\\c&HFF4D9F&}}▶ {{\\c&HFFFFFF&}}{nick}")
    elif mark and st.get("bar_y"):  # полоса с ником/каналом под веб-камерой
        nick = _esc(mark.lstrip("@").upper())
        start = 0.0 if camp else hook_end  # надпись кампании видна всё видео
        lines.append(f"Dialogue: 1,{_ts(start)},{_ts(dur)},Bar,,0,0,0,,{{\\c&HFF4D9F&}}▶ {{\\c&HFFFFFF&}}{nick}")
    elif camp:  # без веб-камеры — крупно сверху
        lines.append(f"Dialogue: 1,{_ts(0)},{_ts(dur)},Camp,,0,0,0,,{_esc(camp.upper())}")
    elif mark:
        lines.append(f"Dialogue: 1,{_ts(0)},{_ts(dur)},Mark,,0,0,0,,{_esc(mark)}")

    if st.get("censor"):
        words = [{**w, "w": censor_word(w["w"])} for w in words]
    if st.get("movie"):
        h = st.get("res_h", 1080)
        # знак кино-канала — как надпись стримеров («▶ КАНАЛ», треугольник их цвета), полупрозрачный, внизу:
        # под субтитрами (они на 68 % высоты) и выше подписи и кнопок Shorts. Весь ролик, шапка не закрывает
        ky = h - 64 if h < 1500 else 1480
        lines = [f"Dialogue: 2,{_ts(0)},{_ts(dur)},KinoMark,,0,0,0,,{{\\an2\\pos(540,{ky})}}"
                 f"{{\\c&HFF4D9F&}}▶ {{\\c&HFFFFFF&}}{_esc(mark.lstrip('@').upper())}"] if mark else []
        bar_h = 0
        if st.get("movie_hook"):   # белая шапка с заголовком сцены сверху — первые ~11 с, как у референса
            txt = no_emoji(st["movie_hook"].replace("*", ""))
            rows = _wrap2(txt, 30)
            bar_h = 48 + 66 * len(rows)
            end = _ts(min(dur, HEAD_SECONDS))
            fade = r"{\fad(250,300)}"
            lines.append(f"Dialogue: 5,{_ts(0)},{end},Head,,0,0,0,,{fade}"
                         rf"{{\an7\pos(0,0)\p1}}m 0 0 l 1080 0 l 1080 {bar_h} l 0 {bar_h}{{\p0}}")
            lines.append(f"Dialogue: 6,{_ts(0)},{end},HeadText,,0,0,0,,{fade}"
                         rf"{{\an8\pos(540,22)}}" + r"\N".join(_esc(r) for r in rows))
        if st.get("part_label"):   # маленькая плашка «Часть 2»: под шапкой, а когда шапка ушла — в углу
            lab = _esc(st["part_label"].upper())
            cut = min(dur, HEAD_SECONDS) if bar_h else 0.0
            if cut:
                lines.append(f"Dialogue: 4,{_ts(0)},{_ts(cut)},Part,,0,0,0,,{{\\an7\\pos(36,{bar_h + 24})}}{lab}")
            if cut < dur:
                lines.append(f"Dialogue: 4,{_ts(cut)},{_ts(dur)},Part,,0,0,0,,{{\\an7\\pos(36,36)}}{lab}")
        path.write_text(_movie_header(st) + "\n".join(lines + _movie_lines(words, dur, h) + _action_lines(acts, h)) + "\n",
                        encoding="utf-8")
        return
    one = st.get("words") == 1
    pop = r"{\fscx72\fscy72\t(0,90,\fscx100\fscy100)}" if st.get("anim", "pop") == "pop" else ""
    kw_col = r"{\c" + COLORS.get(st.get("color", "yellow"), COLORS["yellow"]) + "}"
    phrase = bool(st.get("phrases"))
    chunks = [[w] for w in words] if one else (_chunks_from_words(words, 3, 18, 0.35) if phrase
                                               else _chunks_from_words(words))
    for ci, ch in enumerate(chunks):
        nxt = chunks[ci + 1][0]["s"] if ci + 1 < len(chunks) else dur
        ch_end = min(nxt, ch[-1]["e"] + 0.35)
        texts = [_esc(_clean_word(w["w"]).upper() if upper else _clean_word(w["w"])) for w in ch]
        # ключевые слова — цветом всегда (в режиме «по слову» и вне подсветки)
        texts = [f"{kw_col}{t}{RESET}" if KEYWORDS.match(ch[i]["w"].strip(".,!?…")) else t
                 for i, t in enumerate(texts)]
        for wi, w in enumerate(ch):
            w_end = ch[wi + 1]["s"] if wi + 1 < len(ch) else ch_end
            if w_end <= w["s"]:
                continue
            parts = texts if one else [f"{hl}{t}{RESET}" if i == wi else t for i, t in enumerate(texts)]
            anim = pop if (one or wi == 0) else ""
            if phrase and not one:   # фраза — всегда одной строкой
                size = SIZES.get(st.get("size", "m"), 76)
                if fit := _shrink(" ".join(_clean_word(x["w"]) for x in ch), size, int(14 * 76 / size)):
                    anim = "{" + fit + "}" + anim
            lines.append(f"Dialogue: 0,{_ts(w['s'])},{_ts(w_end)},Sub,,0,0,0,,{anim}{' '.join(parts)}")
    path.write_text(_header(st) + "\n".join(lines) + "\n", encoding="utf-8")


# ---------- Нарезки фильмов: стиль кино-каналов-референсов ----------
# Кадр 1:1 (1080x1080). Сверху белая шапка с чёрным заголовком первые ~11 с. Субтитры по 1–2 слова
# заглавными чуть ниже центра, со свечением (чаще «огонь», иногда неон), следующее слово — полупрозрачное.
HEAD_SECONDS = 11.0
# (заливка, свечение) в формате ASS &HBBGGRR&
GLOW_FIRE = ("&H004AD8FF&", "&H00006AFF&")   # жёлтый текст, оранжевое свечение
GLOW_BLUE = ("&H00FFF4E0&", "&H00FF8B2E&")   # почти белый, синее свечение
GLOW_PINK = ("&H00F5E6FF&", "&H00A43FFF&")   # почти белый, розовое свечение
MOVIE_GLOWS = [GLOW_FIRE, GLOW_FIRE, GLOW_FIRE, GLOW_BLUE, GLOW_FIRE, GLOW_FIRE, GLOW_FIRE, GLOW_PINK]


def _wrap2(text: str, width: int) -> list[str]:
    """Заголовок шапки: 1 строка, если короткий, иначе 2 строки примерно поровну."""
    text = " ".join(text.split())
    if len(text) <= width:
        return [text]
    words, best, best_d = text.split(), None, 1e9
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        d = max(len(a), len(b))
        if d < best_d:
            best, best_d = [a, b], d
    return best or [text]


def movie_font() -> str:
    fd = Path(cfg.FONTS_DIR) if cfg.FONTS_DIR else None
    if fd and (fd / "impact.ttf").exists() or Path("C:/Windows/Fonts/impact.ttf").exists():
        return "Impact"
    return font()


def _movie_header(st) -> str:
    f = movie_font()
    h = st.get("res_h", 1080)
    size = {"s": 76, "m": 88, "l": 102}.get(st.get("size", "m"), 88)
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Movie,{f},{size},&H00FFFFFF,&H000000FF,&H00141414,&H96000000,0,0,0,0,100,100,1,0,1,3,4,5,70,70,0,1
Style: Action,{f},{max(48, size - 30)},&H00F0F0F0,&H000000FF,&H00141414,&H96000000,0,-1,0,0,100,100,1,0,1,3,2,5,70,70,0,1
Style: KinoMark,{f},52,&H80FFFFFF,&H000000FF,&H90000000,&HFF000000,-1,0,0,0,100,100,2,0,1,2,0,5,40,40,0,1
Style: Part,{f},40,&H00FFFFFF,&H000000FF,&H50000000,&H50000000,0,0,0,0,100,100,1,0,3,10,0,7,36,36,36,1
Style: Head,Arial,20,&H00FFFFFF,&H000000FF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: HeadText,Arial,56,&H00000000,&H000000FF,&H00FFFFFF,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,8,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _movie_lines(words, dur, h: int = 1080) -> list[str]:
    y = int(h * 0.68)   # ниже центра, на уровне подбородка/груди — как у референса
    out = []
    chunks = _chunks_from_words(words, max_words=2, max_chars=15)
    for ci, ch in enumerate(chunks):
        fill, glow = MOVIE_GLOWS[ci % len(MOVIE_GLOWS)]
        nxt = chunks[ci + 1][0]["s"] if ci + 1 < len(chunks) else dur
        ch_end = min(nxt, ch[-1]["e"] + 0.3)
        texts = [_esc(_clean_word(w["w"]).upper()) for w in ch]
        for wi, w in enumerate(ch):
            w_end = ch[wi + 1]["s"] if wi + 1 < len(ch) else ch_end
            if w_end <= w["s"]:
                continue
            # сказанные слова — ярко, следующее — полупрозрачное (зритель видит, что будет дальше)
            # следующее (ещё не сказанное) слово — полупрозрачное; у слоя свечения меняем только обводку,
            # чтобы его заливка оставалась прозрачной
            glow_parts = [t if i <= wi else r"{\3a&HD8&}" + t + r"{\3a&H00&}" for i, t in enumerate(texts)]
            text_parts = [t if i <= wi else r"{\alpha&HC0&}" + t + r"{\alpha&H00&}" for i, t in enumerate(texts)]
            pop = r"{\fscx85\fscy85\t(0,90,\fscx100\fscy100)}" if wi == 0 else ""
            t0, t1 = _ts(w["s"]), _ts(w_end)
            # 1) мягкое свечение: размытая толстая обводка цвета свечения, заливка прозрачная
            out.append(f"Dialogue: 0,{t0},{t1},Movie,,0,0,0,,"
                       f"{{\\an5\\pos(540,{y})\\1a&HFF&\\3c{glow}\\bord14\\blur12\\shad0}}{pop}"
                       + " ".join(glow_parts))
            # 2) сам текст: яркая заливка и тонкая обводка того же цвета
            out.append(f"Dialogue: 1,{t0},{t1},Movie,,0,0,0,,"
                       f"{{\\an5\\pos(540,{y})\\c{fill}\\3c{glow}\\bord2.5\\blur1.5\\shad0}}{pop}"
                       + " ".join(text_parts))
    return out


def hook_text(title: str) -> str:
    """Плашка-крючок: 2 строки, главное слово красным (*слово* или самое длинное)."""
    t = _esc(title.strip()).upper()
    marked = None
    if "*" in t:
        parts = t.split("*")
        if len(parts) >= 3:
            marked = parts[1].strip()
        t = t.replace("*", "")
    words = t.split()
    if not words:
        return ""
    if not marked:
        marked = max(words, key=lambda w: len(w.strip("?!.,")))
    # перенос на 2 строки по середине длины
    half, acc, cut = len(t) / 2, 0, len(words)
    for i, w in enumerate(words):
        acc += len(w) + 1
        if acc >= half:
            cut = i + 1
            break
    out = []
    for i, w in enumerate(words):
        word = f"{{\\c&H2020E8&}}{w}{{\\c&H000000&}}" if w.strip("?!.,") == marked.strip("?!.,") else w
        out.append(word + ("\\N" if i + 1 == cut and cut < len(words) else " "))
    return "".join(out).strip()
