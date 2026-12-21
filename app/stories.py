"""📜 Истории: запись прошедшего стрима → законченные сюжеты (начало, развитие, конец) → план с ✅/❌.

Звук качаем кусками (30 мин), расшифровываем, ИИ (Gemini, запасной — Claude-посредник) ищет истории,
фильтры (длина, повторы, стример в кадре) — в коде. Видео качаем только для одобренных историй.
openspec: stream-stories
"""
import logging
import re
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from . import ai, store
from . import config as cfg

log = logging.getLogger(__name__)

ROOT = cfg.DATA_DIR / "stories"
USED = ROOT / "used.json"          # {ключ записи: [[начало, конец], …]} — уже нарезанные отрезки
CHUNK = 30 * 60                    # кусок звука
OVERLAP = 30                       # нахлёст кусков: история на стыке не теряется
MIN_LEN, MAX_LEN = 15, 180

TW_VOD = re.compile(r"twitch\.tv/videos/(\d+)")


def is_vod(url: str) -> bool:
    """Запись прошедшего стрима: Twitch VOD (YouTube-записи — через /stories)."""
    return bool(TW_VOD.search(url or ""))


def vod_key(url: str) -> str:
    m = TW_VOD.search(url or "")
    if m:
        return f"tw:{m.group(1)}"
    m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", url or "")
    return f"yt:{m.group(1)}" if m else re.sub(r"\W+", "_", url or "")[-40:]


def chunks(dur: float, size: int = CHUNK, overlap: int = OVERLAP) -> list[tuple[float, float]]:
    out, a = [], 0.0
    while a < dur - 5:
        out.append((a, min(dur, a + size + overlap)))
        a += size
    return out


# ---------- получение записи ----------

def vod_info(url: str) -> dict:
    """Длительность и автор записи (yt-dlp, без скачивания)."""
    import yt_dlp
    from . import ytvod
    opts = ytvod._opts() if "youtu" in url else {"quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL({**opts, "skip_download": True}) as y:
        info = y.extract_info(url, download=False)
    return {"dur": float(info.get("duration") or 0), "title": info.get("title") or "",
            "uploader": (info.get("uploader_id") or info.get("uploader") or info.get("channel") or "").lower(),
            "is_live": bool(info.get("is_live"))}


def audio_chunk(url: str, a: float, b: float, out: Path) -> Path | None:
    """Звук записи куском [a, b] — десятки МБ вместо гигабайт видео."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmpl = str(out.with_suffix("")) + ".%(ext)s"
    cmd = ["yt-dlp", "-q", "--no-warnings", "-f", "bestaudio/Audio_Only/worst",
           "--download-sections", f"*{a:.0f}-{b:.0f}", "-o", tmpl, url]
    if "youtu" in url:
        from . import ytvod
        ck = ytvod._cookies()
        if ck:
            cmd[1:1] = ["--cookies", ck]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return None
    got = sorted(out.parent.glob(out.stem + ".*"), key=lambda p: p.stat().st_size, reverse=True)
    got = [p for p in got if p.suffix not in (".part", ".ytdl") and p.stat().st_size > 0]
    return got[0] if got else None


def loud_peaks(path: Path, offset: float, top: int = 25) -> list[tuple[float, float]]:
    """Самые громкие секунды куска (крики стримера, взрывы): [(секунда записи, во сколько раз громче нормы)]."""
    try:
        audio = ai._load_audio(path)
    except Exception as e:
        log.warning("громкость: %s", e)
        return []
    sr = 16000
    n = len(audio) // sr
    if n < 5:
        return []
    rms = np.sqrt(np.mean(audio[: n * sr].reshape(n, sr) ** 2, axis=1)) + 1e-6
    norm = float(np.median(rms))
    idx = np.argsort(rms)[::-1][:top]
    return sorted((offset + float(i), round(float(rms[i] / norm), 1)) for i in idx if rms[i] > norm * 2)


def chat_spikes(msgs: list[tuple], a: float, b: float) -> list[tuple[float, int]]:
    """Всплески чата Twitch в куске: [(секунда, сообщений за 10 с)], только заметно выше нормы."""
    ts = [t for t, *_ in msgs if a <= t < b]
    if not ts:
        return []
    bins = np.bincount(((np.array(ts) - a) // 10).astype(int))
    norm = max(1.0, float(np.median(bins)))
    return [(a + i * 10, int(c)) for i, c in enumerate(bins) if c >= norm * 3]


# ---------- поиск историй ----------

PROMPT = """Ты — монтажёр Shorts по стримам {game}. Ниже расшифровка речи стримера {nick} (секунды записи),
громкие моменты и всплески чата. Найди ЗАКОНЧЕННЫЕ ИСТОРИИ: у каждой есть завязка, развитие и развязка
(пример: пикнул героя → сказал, что он сильнейший → слил катку → горит). Не режь историю на куски и не
бери обрывки без конца. Длина — по сюжету, от {lmin} до {lmax} секунд. Стример должен быть главным героем
(его речь и реакция), а не просто игра на фоне. Лучше меньше, но сильных: до {n} историй.

Ответ — только JSON-список:
[{{"start": сек, "end": сек, "title": "крючок для плашки, до 40 символов, по-русски, без хэштегов",
   "summary": "сюжет одной фразой", "streamer_focus": true/false}}]
Пусто — [].

РАСШИФРОВКА:
{transcript}

ГРОМКИЕ МОМЕНТЫ (секунда: во сколько раз громче обычного):
{loud}

ВСПЛЕСКИ ЧАТА (секунда: сообщений за 10 с):
{chat}
"""


def build_prompt(segments, loud, chat, nick="", game="MLBB", lmin=MIN_LEN, lmax=MAX_LEN, n=8) -> str:
    tr = "\n".join(f"[{s['s']:.0f}-{s['e']:.0f}] {s['t']}" for s in segments if s.get("t")) or "(речи нет)"
    return PROMPT.format(game=game, nick=nick or "", lmin=lmin, lmax=lmax, n=n, transcript=tr[:300_000],
                         loud=", ".join(f"{t:.0f}: x{r}" for t, r in loud) or "—",
                         chat=", ".join(f"{t:.0f}: {c}" for t, c in chat) or "—")


def parse_stories(text: str) -> list[dict]:
    try:
        data = ai._json(text or "")
    except ValueError:
        return []
    if isinstance(data, dict):
        data = data.get("stories") or []
    out = []
    for x in data or []:
        try:
            out.append({"start": float(x["start"]), "end": float(x["end"]),
                        "title": str(x.get("title") or "").strip()[:60],
                        "summary": str(x.get("summary") or "").strip()[:200],
                        "streamer_focus": x.get("streamer_focus") is not False})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _overlap(a, b, spans, share=0.5) -> bool:
    """Отрезок [a, b] уже был: пересечение с использованным больше половины отрезка."""
    for x, y in spans:
        if min(b, y) - max(a, x) > share * (b - a):
            return True
    return False


def filter_stories(items: list[dict], used, lmin: int = MIN_LEN, lmax: int = MAX_LEN,
                   need_focus: bool = True, lo: float = 0, hi: float = 1e12) -> list[dict]:
    """Фильтры — в коде, не на доверии к ИИ: длина, повторы, стример в кадре, границы куска, без дублей."""
    out = []
    for s in sorted(items, key=lambda x: x["start"]):
        a, b = max(lo, s["start"]), min(hi, s["end"])
        if not (lmin <= b - a <= lmax) or (need_focus and not s["streamer_focus"]):
            continue
        if _overlap(a, b, used) or _overlap(a, b, [(x["start"], x["end"]) for x in out]):
            continue
        out.append({**s, "start": a, "end": b, "on": True})
    return out


def find_stories(segments, loud, chat, *, nick="", game="MLBB", lmin=MIN_LEN, lmax=MAX_LEN,
                 used=(), lo=0, hi=1e12, need_focus=True) -> list[dict]:
    text = ai.llm(build_prompt(segments, loud, chat, nick, game, lmin, lmax), 4000, prefer="gemini")
    return filter_stories(parse_stories(text), list(used), lmin, lmax, need_focus, lo, hi)


# ---------- кампании и повторы ----------

def camp_for(camps: dict, uploader: str) -> dict:
    """Кампания стримера по автору записи (ник из условий кампании)."""
    up = (uploader or "").lower()
    for c in (camps or {}).values():
        nick = ((c.get("req") or {}).get("nick") or "").lower()
        if nick and (nick in up or up in nick):
            return c
    return {}


def used_spans(key: str) -> list[tuple[float, float]]:
    return [tuple(x) for x in (store.read_json(USED, {}) or {}).get(key, [])]


def add_used(key: str, a: float, b: float):
    d = store.read_json(USED, {}) or {}
    d.setdefault(key, []).append([round(a, 1), round(b, 1)])
    store.write_json(USED, d)


# ---------- состояние разбора ----------

def state_path(run_id: str) -> Path:
    return ROOT / f"{run_id}.json"


def load(run_id: str) -> dict:
    return store.read_json(state_path(run_id), {}) or {}


def save(run_id: str, st: dict):
    ROOT.mkdir(parents=True, exist_ok=True)
    store.write_json(state_path(run_id), st)


def plan_text(st: dict, k: int) -> str:
    ch = st["chunks"][k]
    a, b = ch["range"]
    head = (f"📜 <b>{st.get('nick') or 'Стрим'}</b> · часть {k + 1}/{len(st['chunks'])} "
            f"({_hms(a)}–{_hms(b)})")
    if not ch.get("stories"):
        return head + "\nЗаконченных историй здесь не нашёл."
    lines = [head]
    for i, s in enumerate(ch["stories"], 1):
        mark = "✅" if s.get("on") else "❌"
        lines.append(f"{mark} {i}. <b>{_esc(s['title'] or 'История')}</b> · {int(s['end'] - s['start'])} с "
                     f"(с {_hms(s['start'])})\n   {_esc(s['summary'])}")
    if ch.get("sent"):
        lines.append("\n🎬 Отправил на монтаж.")
    return "\n".join(lines)


def _hms(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class StoryRun(threading.Thread):
    """Разбор записи кусками: звук → расшифровка → истории → on_plan(k). Пауза и отмена — с табло."""

    def __init__(self, run_id: str, st: dict, on_plan, on_event):
        super().__init__(daemon=True)
        self.run_id, self.st, self.on_plan, self.on_event = run_id, st, on_plan, on_event
        self.stop_ev, self.pause_ev = threading.Event(), threading.Event()
        self.state = "начинаю"
        self.ai_down = False

    def stop(self):
        self.stop_ev.set()
        self.pause_ev.clear()

    def toggle_pause(self) -> bool:
        if self.pause_ev.is_set():
            self.pause_ev.clear()
            return False
        self.pause_ev.set()
        return True

    def status(self) -> str:
        done = sum(1 for c in self.st["chunks"] if c.get("done"))
        found = sum(len(c.get("stories") or []) for c in self.st["chunks"])
        p = "\n⏸ <b>на паузе</b>" if self.pause_ev.is_set() else ""
        return (f"📜 <b>Истории · {_esc(self.st.get('nick') or 'стрим')}</b> ({_hms(self.st['dur'])})\n"
                f"Частей разобрано: {done}/{len(self.st['chunks'])} · историй найдено: {found}{p}\n"
                f"▶️ {self.state}")

    def run(self):
        st = self.st
        work = ROOT / self.run_id
        msgs = []
        if st["key"].startswith("tw:"):
            self.state = "читаю чат записи"
            try:
                from .backfill import vod_chat
                msgs = vod_chat(st["key"][3:], st["dur"], self.stop_ev)
            except Exception as e:
                log.warning("истории: чат не прочитан: %s", e)
        try:
            for k, ch in enumerate(st["chunks"]):
                if ch.get("done"):
                    continue
                while self.pause_ev.is_set() and not self.stop_ev.wait(2):
                    pass
                if self.stop_ev.is_set():
                    return
                a, b = ch["range"]
                self.state = f"часть {k + 1}: качаю звук"
                cache = work / f"chunk_{k}.json"
                tr = store.read_json(cache, None)
                path = None
                if tr is None:
                    path = audio_chunk(st["url"], a, b, work / f"chunk_{k}")
                    if not path:
                        self.on_event(f"⚠️ Часть {k + 1}: звук не скачался, пропускаю.")
                        ch.update(done=True, stories=[])
                        save(self.run_id, st)
                        continue
                    self.state = f"часть {k + 1}: расшифровываю речь"
                    res = ai.transcribe(path, content="game")
                    tr = {"segments": [{"s": s["s"] + a, "e": s["e"] + a, "t": s["t"]} for s in res["segments"]],
                          "loud": loud_peaks(path, a)}
                    store.write_json(cache, tr)
                    path.unlink(missing_ok=True)
                if self.stop_ev.is_set():
                    return
                self.state = f"часть {k + 1}: ищу истории"
                try:
                    stories = find_stories(tr["segments"], [tuple(x) for x in tr.get("loud", [])],
                                           chat_spikes(msgs, a, b), nick=st.get("nick", ""),
                                           lmin=st.get("lmin", MIN_LEN), lmax=MAX_LEN,
                                           used=used_spans(st["key"]), lo=a, hi=b,
                                           need_focus=True)
                except Exception as e:
                    log.warning("истории: ИИ: %s", e)
                    if not self.ai_down:
                        self.ai_down = True
                        self.on_event("⚠️ ИИ сейчас недоступен (Gemini и запасной ключ). Расшифровку сохранил — "
                                      "когда ИИ оживёт, запусти /stories с той же ссылкой: начну с этого места. "
                                      "Или нарежь стрим по всплескам чата: /night.")
                    return
                ch.update(done=True, stories=stories)
                save(self.run_id, st)
                self.on_plan(k)
            self.state = "готово"
        except Exception as e:
            log.exception("истории")
            self.on_event(f"⚠️ Разбор историй остановился: {str(e)[:150]}")


def new_state(url: str, info: dict, camp: dict) -> dict:
    return {"url": url, "key": vod_key(url), "dur": info["dur"], "nick": info.get("uploader", ""),
            "title": info.get("title", ""), "lmin": max(MIN_LEN, int(camp.get("min_len") or 0)),
            "camp": camp.get("name", ""), "t": time.time(),
            "chunks": [{"range": [a, b]} for a, b in chunks(info["dur"])]}


def run_id_for(url: str) -> str:
    return re.sub(r"\W+", "_", vod_key(url))


