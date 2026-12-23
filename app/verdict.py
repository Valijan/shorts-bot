"""Оценка клипа до решения владельца: можно, сомнительно, нельзя — и почему.
Здесь же проверка качества в фоне и память о том, что YouTube отвечал о правах на каждый фильм."""
import asyncio
import hashlib
import json
import logging
import re
import time

from . import config as cfg
from . import qa, store, ui

log = logging.getLogger(__name__)
FILMS = cfg.DATA_DIR / "film-rights.json"   # {фильм: {клип: [block|claim|clean, время]}}
BLOCK_DAYS = 180         # более старая блокировка — повод сомневаться, а не запрещать
TRIES, PAUSE = 3, 600    # ИИ не ответил — столько попыток с такой паузой
RED = {"label", "tag", "forbid", "file"}   # замечания проверки, с которыми клип не засчитают или не примут
NAMES = {"green": "🟢 Можно", "yellow": "🟡 Сомнительно", "red": "🔴 Нельзя", "wait": "⚪ Проверяю"}


# ---------- память о правах ----------

def _norm(film: str) -> str:
    return re.sub(r"[\W_]+", " ", (film or "").lower()).strip()


def _film(meta: dict) -> str:
    title = meta.get("title") or ""
    film = _norm(ui.clip_film(title)) if meta.get("content") == "movie" and "|" in title else ""
    return "" if film in ("фильм", "сериал") else film   # ИИ не узнал фильм: общей памяти у таких нет


def note_rights(cid: str, meta: dict, answer: str):
    """Запомнить настоящий ответ YouTube. Один клип — один ответ, сколько бы раз его ни загружали."""
    film = _film(meta)
    if not film or answer not in ("block", "claim", "clean"):
        return

    def add(d):
        d = d or {}
        got = {**d.get(film, {}), cid: [answer, time.time()]}
        d[film] = dict(sorted(got.items(), key=lambda x: x[1][1])[-100:])
        return d
    try:
        store.update_json(FILMS, add, {}, ensure_ascii=False)
    except OSError as e:
        log.warning("память о правах: %s", e)


def _history(cid: str, meta: dict) -> tuple[str, str] | None:
    got = {c: x for c, x in ((store.read_cached(FILMS) or {}).get(_film(meta)) or {}).items() if c != cid}
    if not got:
        return None
    blocks = [t for a, t in got.values() if a == "block"]
    claims = sum(a == "claim" for a, _ in got.values())
    if blocks:
        fresh = time.time() - max(blocks) < BLOCK_DAYS * 86400
        return ("red" if fresh else "yellow",
                f"YouTube блокировал {len(blocks)} из {len(got)} клипов этого фильма" + ("" if fresh else ", но давно"))
    if claims:
        return "yellow", f"на {claims} из {len(got)} клипов этого фильма была претензия: доход ушёл правообладателю"
    return None


# ---------- проверка качества заранее ----------

def _print(exp: dict) -> str:
    """Отпечаток требований: сменились надпись, теги или название — старый результат не годится."""
    return hashlib.sha1(json.dumps({k: v for k, v in exp.items() if k != "desc"}, sort_keys=True).encode()).hexdigest()[:12]


def pack(exp: dict, r: dict, n: int = 1) -> dict:
    codes = r.get("codes") or []
    probs = [[codes[i] if i < len(codes) else "", p] for i, p in enumerate(r.get("problems") or [])]
    return {"fp": _print(exp), "ok": bool(r.get("ok")), "problems": probs, "ai": bool(r.get("ai")), "n": n, "t": time.time()}


def _done(pre: dict) -> bool:
    """Больше проверять нечего: ИИ посмотрел, файл не читается или попытки кончились."""
    return pre["ai"] or pre["n"] >= TRIES or any(c == "file" for c, _ in pre["problems"])


def _current(meta: dict) -> tuple[dict | None, dict]:
    """(требования к клипу сейчас, готовый результат по ним или пусто)."""
    exp = ui.qa_need(meta)
    pre = meta.get("pre") or {}
    return exp, pre if exp and pre.get("fp") == _print(exp) else {}


def ready(meta: dict, exp: dict) -> dict | None:
    """Готовый результат для выкладки — если требования те же и ИИ видео посмотрел."""
    pre = meta.get("pre") or {}
    if not pre.get("ai") or pre.get("fp") != _print(exp):
        return None
    return {"ok": pre["ok"], "problems": [p for _, p in pre["problems"]], "codes": [c for c, _ in pre["problems"]], "ai": True}


def _next() -> tuple[str, dict, dict] | None:
    from . import cards
    for cid, meta in cards.pending():
        if meta.get("qa_ok"):
            continue
        exp, pre = _current(meta)
        if exp and (not pre or not _done(pre) and time.time() - pre["t"] > PAUSE):
            return cid, exp, pre
    return None


async def scan_once() -> bool:
    """Проверить один клип, ждущий решения. Во время нарезки не мешаем ей; карточки выключены — оценку не видно."""
    from . import cards
    if not cards.on() or ui.B.STATE.get("job") or not (x := await asyncio.to_thread(_next)):
        return False
    cid, exp, pre = x
    try:
        r = await asyncio.to_thread(qa.check, ui.B.OUTBOX / f"{cid}.mp4", exp)
    except Exception as e:
        log.warning("проверка заранее, %s: %s", cid, e)
        r = {"ok": False}
    mf = ui.B.OUTBOX / f"{cid}.json"
    meta = store.read_json(mf, None) if mf.exists() else None   # за это время клип могли удалить или изменить
    if meta:
        n = pre.get("n", 0) + 1 if cfg.LLM_ON else TRIES   # ИИ выключен — ждать его незачем
        mf.write_text(json.dumps({**meta, "pre": pack(exp, r, n)}, ensure_ascii=False))
    return True


async def loop():
    while True:
        try:
            busy = await scan_once()
        except Exception:
            log.exception("проверка заранее")
            busy = False
        await asyncio.sleep(1 if busy else 15)


# ---------- оценка ----------

def of(cid: str, meta: dict) -> dict:
    """{"level", "why": [тексты, худшие первыми], "key", "qa"}. key — что именно видел владелец; qa — есть ли
    замечания, которые проверка перед выкладкой иначе остановит."""
    from . import cards
    why, held, wait = [], False, False
    if stop := cards.why_not(meta):
        why.append(("red", stop))
    elif meta.get("rights") == "claim":
        held = True
        why.append(("yellow", "YouTube нашёл чужой контент: ролик выйдет, но доход уйдёт правообладателю"))
    if h := _history(cid, meta):
        why.append(h)
    if meta.get("adult"):
        why.append(("yellow", "похоже на 18+" + (f": {', '.join(meta['reasons'])}" if meta.get("reasons") else "")))
    if meta.get("swear") and not any("мат" in x for x in meta.get("reasons") or []):
        why.append(("yellow", "в речи мат, и он не запикан"))
    if meta.get("music"):
        why.append(("yellow", "бот наложил музыку"))
    if (p := meta.get("probe")) == "block":
        why.append(("red", "проба прав: YouTube заблокировал кусок этого фильма"))
    elif p == "claim":
        why.append(("yellow", "проба прав: на фильм есть претензия, доход может уйти правообладателю"))
    elif p == "":
        why.append(("yellow", "права на фильм не проверены"))
    if risk := meta.get("risk"):
        why.append(("yellow", "студия фильма часто блокирует клипы" if risk == "high" else "студия фильма иногда блокирует клипы"))
    exp, pre = _current(meta)
    old = [] if meta.get("rights") else [str(x) for x in meta.get("qa") or [] if not str(x).endswith("в списке /banfilm")]
    if pre and (pre["ok"] or pre["problems"]) and (pre["ai"] or not old):
        held |= bool(pre["problems"])
        why += [("red" if c in RED else "yellow", p) for c, p in pre["problems"]]
    elif old:
        held = True
        why += [("yellow", p) for p in old]
    if not meta.get("qa_ok"):
        if not exp or pre and _done(pre) and not pre["ai"] and not any(c == "file" for c, _ in pre["problems"]):
            held = True
            why.append(("yellow", "надписи на видео проверить не удалось"))
        elif not pre or not _done(pre):
            wait = True
    why.sort(key=lambda x: x[0] != "red")
    level = "red" if any(x[0] == "red" for x in why) else "wait" if wait else "yellow" if why else "green"
    texts = list(dict.fromkeys(t for _, t in why))
    if level == "red" and wait:
        texts.append("проверка видео ещё идёт: если найдёт что-то ещё, клип вернётся к тебе")
    key = hashlib.sha1(json.dumps([level, wait, texts], ensure_ascii=False).encode()).hexdigest()[:8]
    return {"level": level, "why": texts, "key": key, "qa": held and not wait}


def counts() -> str:
    """Строка для сообщения «Ждут решения»."""
    from . import cards
    n = dict.fromkeys(NAMES, 0)
    for cid, meta in cards.pending():
        n[of(cid, meta)["level"]] += 1
    return " · ".join(f"{NAMES[k].split()[0]} {v}" for k, v in n.items() if v)
