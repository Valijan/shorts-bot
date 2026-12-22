"""Проверка прав на фильм перед нарезкой (канал кино).

Шаги: название видео → какой это фильм (ИИ, без ключа — по словам) → Wikidata: студии-производители
и прокатчики, год, статус «общественное достояние» → оценка риска по списку студий.

Уровни:
  pd      — общественное достояние (Wikidata или фильм до 1931 г.) — резать можно
  high    — студия, у которой клипы блокируют во всём мире (по заявкам канала или общей практике)
  medium  — студия, которая блокирует в части стран или часто ставит заявки
  ok      — студий из списка нет (это НЕ гарантия: заявку может поставить любой правообладатель)
  unknown — фильм не нашёлся в базе

Полностью безопасного списка не бывает. Свой опыт канала добавляется командой /banstudio.
"""
import json
import logging
import re
import time
import urllib.parse
import urllib.request

from . import config as cfg

log = logging.getLogger(__name__)

API = "https://www.wikidata.org/w/api.php"
UA = "shorts-bot/1.0 (film rights check)"
CACHE_F = cfg.DATA_DIR / "rights_cache.json"
STUDIO_F = cfg.DATA_DIR / "studio_risk.json"   # свой список: {"имя студии": "high"|"medium"|"ok"}
PD_YEAR = 1930   # в США всё, что вышло до 1931 г. включительно по 1930-й, — общественное достояние (на 2026 г.)
PD_QID = "Q19652"   # Wikidata: public domain

# По заявкам канала Хроногейт Кино (письма YouTube, декабрь 2026) и общей практике крупных студий.
# «channel» — блокировка уже была на канале; остальное — известные владельцы Content ID, без проверки на канале.
DEFAULT_STUDIOS = {
    "lionsgate": ("high", "блокировала клип «Сибирь» во всём мире"),
    "sony pictures": ("high", "блокировала клип Klara and the Sun во всём мире"),
    "columbia pictures": ("high", "студия Sony"),
    "tristar": ("high", "студия Sony"),
    "screen gems": ("high", "студия Sony"),
    "walt disney": ("high", "крупный владелец Content ID"),
    "disney": ("high", "крупный владелец Content ID"),
    "pixar": ("high", "студия Disney"),
    "marvel studios": ("high", "студия Disney"),
    "lucasfilm": ("high", "студия Disney"),
    "20th century": ("high", "студия Disney"),
    "searchlight": ("high", "студия Disney"),
    "warner bros": ("high", "крупный владелец Content ID"),
    "new line cinema": ("high", "студия Warner Bros."),
    "universal pictures": ("high", "крупный владелец Content ID"),
    "focus features": ("high", "студия Universal"),
    "dreamworks": ("high", "студия Universal"),
    "paramount": ("high", "крупный владелец Content ID"),
    "cj enm": ("medium", "закрыла клипы Dirty Money в 8 странах"),
    "cj entertainment": ("medium", "закрыла клипы Dirty Money в 8 странах"),
    "rajshri": ("medium", "закрыла клипы Dirty Money в 8 странах"),
    "metro-goldwyn-mayer": ("medium", "владелец Content ID (Amazon MGM)"),
    "amazon mgm": ("medium", "владелец Content ID"),
    "netflix": ("high", "заблокировал клип «Очень странные дела» во всём мире"),
    "mosfilm": ("medium", "выкладывает фильмы на YouTube и ставит заявки"),
    "мосфильм": ("medium", "выкладывает фильмы на YouTube и ставит заявки"),
    "central partnership": ("medium", "владелец Content ID"),
    "централ партнершип": ("medium", "владелец Content ID"),
}
RANK = {"high": 3, "medium": 2, "ok": 1}


def _load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        log.warning("rights: не сохранил %s: %s", path.name, e)


def own_studios() -> dict:
    return _load(STUDIO_F, {})


def set_studio(name: str, level: str):
    """level: high / medium / ok, или "" — убрать из своего списка."""
    d = own_studios()
    key = name.strip().lower()[:60]
    if level:
        d[key] = level
    else:
        d.pop(key, None)
    _save(STUDIO_F, d)


def studio_risk(name: str) -> tuple[str, str]:
    """(уровень, почему) для одной студии; свой список важнее встроенного."""
    n = (name or "").lower()
    for k, lvl in own_studios().items():
        if k and k in n:
            return lvl, "из твоего списка /banstudio"
    for k, (lvl, why) in DEFAULT_STUDIOS.items():
        if k in n:
            return lvl, why
    return "", ""


# ---------- какой это фильм ----------

_JUNK = re.compile(r"(?i)\b(1080p|720p|2160p|4k|hd|full ?hd|bdrip|webrip|web-dl|hdrip|x26[45]|hevc|"
                   r"фильм|кино|смотреть|онлайн|в хорошем качестве|полный фильм|full movie|movie|official|"
                   r"трейлер|trailer|русская озвучка|дубляж|rus|eng|sub)\b")


def guess_plain(title: str) -> dict:
    """Без ИИ: убираем мусор и вытаскиваем год."""
    t = re.sub(r"[\[\(\{].*?[\]\)\}]", " ", title or "")
    y = re.search(r"\b(19[0-9]{2}|20[0-4][0-9])\b", title or "")
    t = _JUNK.sub(" ", t)
    t = re.sub(r"\b(19[0-9]{2}|20[0-4][0-9])\b", " ", t)
    t = re.sub(r"[_|•#@]+|\s[-–—]\s.*$", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" .-–—")
    return {"is_film": True, "title": t[:80], "alt": "", "year": int(y.group(1)) if y else 0}


def guess(title: str) -> dict:
    """{"is_film", "title" (оригинальное/английское), "alt" (русское), "year"} по названию видео."""
    if not cfg.LLM_ON:
        return guess_plain(title)
    try:
        from . import ai
        txt = ai.llm("По названию видео определи фильм или сериал. Ответь только JSON: "
                     '{"is_film":true|false,"title":"оригинальное или английское название","alt":"название на русском",'
                     '"year":год выхода или 0}. Если это не фильм и не сериал (игра, стрим, блог) — is_film false.\n'
                     f"Название видео: {title[:200]}", 200)
        d = ai._json(txt) or {}
        return {"is_film": bool(d.get("is_film", True)), "title": str(d.get("title") or "")[:80],
                "alt": str(d.get("alt") or "")[:80], "year": int(d.get("year") or 0)}
    except Exception as e:
        log.warning("rights guess: %s", e)
        return guess_plain(title)


# ---------- Wikidata ----------

def _get(params: dict) -> dict:
    q = urllib.parse.urlencode({**params, "format": "json"})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


_FILMISH = re.compile(r"(?i)film|movie|series|фильм|сериал|мультфильм|кинофильм|animated")


def _search(name: str, lang: str) -> list[dict]:
    if not name:
        return []
    res = _get({"action": "wbsearchentities", "search": name, "language": lang, "uselang": lang,
                "type": "item", "limit": 10}).get("search") or []
    return [r for r in res if _FILMISH.search(r.get("description") or "")]


def _claim_ids(ent: dict, prop: str) -> list[str]:
    out = []
    for c in (ent.get("claims") or {}).get(prop) or []:
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("id"):
            out.append(v["id"])
    return out


def _year(ent: dict) -> int:
    ys = []
    for c in (ent.get("claims") or {}).get("P577") or []:
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}
        m = re.match(r"[+-]?(\d{4})", str(v.get("time") or ""))
        if m:
            ys.append(int(m.group(1)))
    return min(ys) if ys else 0


def lookup(g: dict) -> dict | None:
    """Фильм в Wikidata: {"qid","label","year","studios":[...],"pd":bool} или None."""
    cands = []
    for name, lang in ((g.get("title"), "en"), (g.get("alt"), "ru"), (g.get("title"), "ru")):
        for r in _search(name, lang):
            if r["id"] not in [c["id"] for c in cands]:
                cands.append(r)
        if cands:
            break
    if not cands:
        return None
    ids = [c["id"] for c in cands[:6]]
    ents = _get({"action": "wbgetentities", "ids": "|".join(ids), "props": "claims|labels",
                 "languages": "en|ru"}).get("entities") or {}
    want = int(g.get("year") or 0)
    best = None
    for qid in ids:   # порядок поиска = релевантность; год сверяем, если он известен
        e = ents.get(qid) or {}
        y = _year(e)
        if want and y and abs(y - want) > 1:
            continue
        best = (qid, e, y)
        break
    if not best:
        qid = ids[0]
        best = (qid, ents.get(qid) or {}, _year(ents.get(qid) or {}))
    qid, e, y = best
    comp = list(dict.fromkeys(_claim_ids(e, "P272") + _claim_ids(e, "P750")))[:12]
    names = []
    if comp:
        ce = _get({"action": "wbgetentities", "ids": "|".join(comp), "props": "labels",
                   "languages": "en|ru"}).get("entities") or {}
        for c in comp:
            lb = (ce.get(c) or {}).get("labels") or {}
            n = (lb.get("en") or lb.get("ru") or {}).get("value")
            if n:
                names.append(n)
    lb = e.get("labels") or {}
    return {"qid": qid, "label": (lb.get("ru") or lb.get("en") or {}).get("value") or g.get("title", ""),
            "year": y, "studios": names, "pd": PD_QID in _claim_ids(e, "P6216")}


# ---------- итог ----------

def verdict(film: dict | None, g: dict) -> dict:
    if not film:
        return {"level": "unknown", "film": g.get("alt") or g.get("title") or "", "year": g.get("year") or 0,
                "studios": [], "why": "фильм не нашёлся в базе Wikidata"}
    base = {"film": film["label"], "year": film["year"], "studios": film["studios"], "qid": film["qid"]}
    if film["pd"] or (film["year"] and film["year"] <= PD_YEAR):
        return {**base, "level": "pd", "why": "общественное достояние" if film["pd"]
                else f"вышел в {film['year']} г., в США это уже общественное достояние"}
    worst, why, who = "ok", "студий из списка риска нет", ""
    for s in film["studios"]:
        lvl, w = studio_risk(s)
        if lvl and RANK.get(lvl, 0) > RANK.get(worst, 0):
            worst, why, who = lvl, w, s
    if who:
        why = f"{who}: {why}"
    return {**base, "level": worst, "why": why}


def check(title: str) -> dict:
    """Главная функция. Кэш по названию видео на 30 дней. Сеть/база недоступны — level "unknown"."""
    key = re.sub(r"\s+", " ", (title or "").lower()).strip()[:200]
    cache = _load(CACHE_F, {})
    hit = cache.get(key)
    if hit and time.time() - hit.get("t", 0) < 30 * 86400:
        v = hit["v"]
        if v.get("level") in ("pd", "unknown", "notfilm"):   # студии пересчитываем: список мог измениться (/banstudio)
            return v
        return verdict({"qid": v.get("qid", ""), "label": v["film"], "year": v["year"],
                        "studios": v["studios"], "pd": False}, {})
    g = guess(title)
    if not g.get("is_film"):
        return {"level": "notfilm", "film": "", "year": 0, "studios": [], "why": "не фильм"}
    try:
        v = verdict(lookup(g), g)
    except Exception as e:
        log.warning("rights lookup: %s", e)
        return {"level": "unknown", "film": g.get("alt") or g.get("title", ""), "year": g.get("year") or 0,
                "studios": [], "why": "база Wikidata недоступна"}
    cache[key] = {"t": time.time(), "v": v}
    _save(CACHE_F, cache)
    return v


ICON = {"pd": "✅", "ok": "🟢", "medium": "🟡", "high": "🔴", "unknown": "⚪"}
LEVEL_TEXT = {"pd": "можно резать", "ok": "известных рисков нет", "medium": "возможна блокировка в части стран",
              "high": "клипы этой студии блокируют", "unknown": "студию узнать не удалось"}


def text(v: dict) -> str:
    """Строка для Telegram (HTML)."""
    import html
    film = html.escape(v.get("film") or "фильм") + (f" ({v['year']})" if v.get("year") else "")
    studios = ", ".join(v.get("studios") or [])[:150]
    line = f"{ICON.get(v['level'], '⚪')} <b>Права:</b> {film} — {LEVEL_TEXT.get(v['level'], '')}"
    if v.get("why"):
        line += f"\n{html.escape(v['why'])}"
    if studios:
        line += f"\nСтудии: {html.escape(studios)}"
    if v["level"] in ("ok", "unknown"):
        line += "\nЭто не гарантия: заявку может поставить любой правообладатель."
    return line
