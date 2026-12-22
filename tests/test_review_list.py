"""📄 Готовый список роликов стримера менеджеру на выплату (openspec: review-list)."""
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B, earn, ytapi  # noqa: E402

D = 86400
TAGS = "#oneshotmlbb #ваншотмлбб"
CAMP = {"name": "Oneshot", "label": "TWITCH: Oneshotmlbb", "tags": TAGS, "min_len": 15, "window": "2 недели",
        "rates": "50 000 — 1 000 ₽\n100 000 — 3 000 ₽", "contact": "@boss", "sum_views": True}


def clip(title, views, age=2, dur=20.0, tags=TAGS, **kw):
    return {"title": f"{title} {tags}", "desc": tags, "views": views, "dur": dur, "ts": time.time() - age * D, **kw}


@pytest.fixture
def channel(monkeypatch, tmp_path):
    def setup(clips, snaps=None, own=None, camp=CAMP):
        monkeypatch.setattr(earn.cfg, "DATA_DIR", tmp_path)
        monkeypatch.setattr(earn, "SNAP", tmp_path / "snap.json")
        (tmp_path / "snap.json").write_text(json.dumps(snaps or {}))
        monkeypatch.setattr(ytapi, "available", lambda chan: False)
        monkeypatch.setattr(earn, "channel_titles",   # новые первыми
                            lambda *a, **k: [(v, (clips[v] or {}).get("title", "")) for v in list(clips)[::-1]])
        monkeypatch.setattr(earn, "owners", lambda: own or {v: {"camp": "o", "ts": 0, "fixed": False} for v in clips})

        def info(vid, client=""):
            if clips[vid] is None:
                raise RuntimeError("Video unavailable")
            return clips[vid]
        monkeypatch.setattr(earn, "_info", info)
        return {"o": camp}
    return setup


def ids(r):
    return [x["id"] for x in r["items"]]


def test_only_good_clips_sorted(channel):
    camps = channel({"a": clip("Первый хороший", 900), "b": clip("Второй хороший", 30000),
                     "short": clip("Короткий ролик", 1600, dur=13), "few": clip("Почти без просмотров", 8),
                     "notag": clip("Без тегов совсем", 700, tags=""), "gone": None,
                     "stub": clip("youtube video", 0, dur=0), "hid": clip("Закрытый ролик", 500, privacy="unlisted")})
    r = earn.review_list(camps, "o")
    assert ids(r) == ["b", "a"]
    why = {t.split(" #")[0].strip(): w for t, _, w in r["skip"]}
    assert "короче 15" in why["Короткий ролик"] and "нет в названии" in why["Без тегов совсем"]
    assert "не для всех" in why["Закрытый ролик"]
    assert (r["low"], r["lost"]) == (1, 2)


def test_repeat_later_clip_out_generic_titles_stay(channel):
    r = earn.review_list(channel({"old": clip("Особенный момент", 100), "new": clip("Особенный момент", 200),
                                  "g1": clip("Момент из катки в MLBB", 300), "g2": clip("Момент из катки в MLBB", 400)}), "o")
    assert ids(r) == ["g2", "g1", "old"]


def test_fallback_titles_are_generic():
    src = (Path(earn.__file__).parent / "ai.py").read_text(encoding="utf-8")
    block = src[src.index("fallback_title = "):][:400]
    titles = re.findall(r'"((?:Момент|Лучший)[^"]+)"', block)
    assert len(titles) == 4 and all(earn.is_generic(earn.title_key(t)) for t in titles)


def test_closed_window_uses_day14(channel):
    now = time.time()
    camps = channel({"m": clip("Есть замер", 300000, age=30), "n": clip("Нет замера", 90000, age=30)},
                    snaps={"m": [[now - 16.1 * D, 60000]]})
    r = earn.review_list(camps, "o")
    assert {x["id"]: (x["views"], x["sure"]) for x in r["items"]} == {"m": (60000, True), "n": (90000, False)}
    assert "90 000 сейчас" in earn.review_text(CAMP, r["items"], now)
    note = earn.review_note(CAMP, r, now)
    assert "уже закончился" in note and "«сейчас»" in note


def test_unknown_length_is_asked_again_then_flagged(channel, monkeypatch):
    camps, calls = channel({"a": clip("Длина не пришла", 900, dur=0), "b": clip("Обычный ролик", 800)}), []
    info = earn._info
    monkeypatch.setattr(earn, "_info", lambda vid, client="": calls.append((vid, client)) or info(vid))
    r = earn.review_list(camps, "o")
    assert sorted(calls) == [("a", ""), ("a", "mweb"), ("b", "")]
    assert "длина, YouTube её не отдал — № 1" in earn.review_note(CAMP, r, time.time())
    answers = [0.0, 13.0]   # со второго раза длина пришла
    monkeypatch.setattr(earn, "_info", lambda vid, client="":
                        {**info(vid), "dur": answers.pop(0)} if vid == "a" else info(vid))
    assert "короче 15" in earn.review_list(camps, "o")["skip"][0][2]


def test_failed_retry_keeps_first_answer(channel, monkeypatch):
    camps = channel({"a": clip("Длина не пришла", 60000, dur=0)})
    info = earn._info
    for second in (None, {"title": "", "desc": "", "views": 0, "dur": 0.0, "ts": 0.0}):
        def ask(vid, client="", second=second):
            if not client:
                return info(vid)
            if second is None:
                raise RuntimeError("429")
            return second
        monkeypatch.setattr(earn, "_info", ask)
        r = earn.review_list(camps, "o")
        assert ids(r) == ["a"] and r["lost"] == 0 and "длина" in r["items"][0]["hand"][0]


def test_unopened_clip_outside_journal_is_reported(channel, monkeypatch):
    camps = channel({"a": clip("Выложен руками", 900)}, own={"z": {"camp": "x", "ts": 0}})

    def down(vid, client=""):
        raise RuntimeError("429")
    monkeypatch.setattr(earn, "_info", down)
    r = earn.review_list(camps, "o")
    assert r["lost"] == 1 and "Не открылись" in earn.review_note(CAMP, r, time.time())


def test_opens_only_this_streamers_clips(channel, monkeypatch):
    clips = {"a": clip("Ролик из журнала", 900), "tag": clip("Ролик руками с тегами", 800),
             "x": clip("Чужой ролик", 700, tags="#other"), "y": clip("Ролик руками с тегами", 600, tags="")}
    camps, opened = channel(clips, own={"a": {"camp": "o", "ts": 0}, "x": {"camp": "z", "ts": 0}}), []
    info = earn._info
    monkeypatch.setattr(earn, "_info", lambda vid, client="": opened.append(vid) or info(vid))
    assert ids(earn.review_list(camps, "o")) == ["a", "tag"]
    assert sorted(opened) == ["a", "tag"]


def test_per_clip_rates(channel):
    camp = {k: v for k, v in CAMP.items() if k != "sum_views"}   # по умолчанию — за каждый ролик
    r = earn.review_list(channel({"a": clip("Большой ролик", 60000), "b": clip("Малый ролик", 40000)}, camp=camp), "o")
    assert ids(r) == ["a"] and [x[0] for x in r["below"]] == [40000] and not r["skip"]
    note = earn.review_note(camp, r, time.time())
    assert "1 000 ₽" in note and "по сумме" not in note and "не хватает 10 000" in note


def test_list_and_report_agree_when_snapshot_gap(channel):
    camp, now = {k: v for k, v in CAMP.items() if k != "sum_views"}, time.time()
    camps = channel({"a": clip("Был перерыв", 60000, age=20), "b": clip("Замеров не было", 120000, age=20)},
                    snaps={"a": [[now - 9 * D, 48000]]}, camp=camp)
    r = earn.review_list(camps, "o")
    assert {x["id"]: x["sure"] for x in r["items"]} == {"a": True, "b": False}
    assert abs(r["items"][1]["views"] - 52000) <= 1 and "<b>до 4 000 ₽" in earn.review_note(camp, r, now)
    assert "не знает" in earn.review_note({**camp, "rates": ""}, r, now)


def test_note_sum_and_deadline(channel):
    camps = channel({"a": clip("Старый ролик", 30000, age=12), "b": clip("Новый ролик", 21000)})
    r = earn.review_list(camps, "o")
    note = earn.review_note(CAMP, r, time.time())
    assert "51 000" in note and "1 000 ₽" in note and "по сумме" in note and "у 1 рол." in note
    r["items"] = r["items"][1:]
    assert "не хватает <b>29 000</b>" in earn.review_note(CAMP, r, time.time())


def test_channel_list_down_uses_journal(channel, monkeypatch):
    camps = channel({"a": clip("Ролик из журнала", 500)})

    def down(*a, **k):
        raise RuntimeError("503")
    monkeypatch.setattr(earn, "channel_titles", down)
    r = earn.review_list(camps, "o")
    assert ids(r) == ["a"] and "из журнала" in earn.review_note(CAMP, r, time.time())


class Bot:
    def __init__(self):
        self.sent, self.kb = [], None

    async def send_message(self, chat, text, reply_markup=None, **kw):
        assert len(text) <= 4096
        self.sent.append(text)
        self.kb = reply_markup or self.kb
        k = len(self.sent) - 1

        async def edit_text(t, **kw):
            self.sent[k] = t
        return NS(edit_text=edit_text)


def test_button_splits_long_text_and_keeps_notes_apart(channel, monkeypatch):
    clips = {f"id{k:09d}": clip(f"Ролик <номер> {k}", 1000 + k) for k in range(120)}
    clips["short"] = clip("Короткий ролик", 1600, dur=13)
    camps, bot, acks = channel(clips), Bot(), []
    monkeypatch.setattr(B, "get_camps", lambda uid: camps)

    async def answer(*a, **k):
        acks.append(len(bot.sent))
    c = NS(data="camp:rep:o", from_user=NS(id=1), bot=bot, answer=answer, message=NS(chat=NS(id=1)))
    asyncio.run(B.on_camp(c))
    assert acks == [0]   # нажатие подтверждено сразу, до долгой проверки
    pre = [t for t in bot.sent if t.startswith("<pre>")]
    assert len(pre) > 1 and all(t.endswith("</pre>") for t in pre)
    links = re.findall(r"shorts/(id\d{9}) ", "\n".join(pre))
    assert len(links) == len(set(links)) == 120
    assert "@boss" in bot.sent[0]
    assert not any("Короткий" in t or "Только для тебя" in t for t in pre)
    assert "Только для тебя" in bot.sent[-1] and "короче 15" in bot.sent[-1]


def test_button_when_nothing_fits(channel):
    camps, bot = channel({"short": clip("Короткий ролик", 1600, dur=13)}), Bot()
    asyncio.run(B._review_list(1, camps, "o", bot))
    assert "пока нечего" in bot.sent[0] and "короче 15" in bot.sent[1] and len(bot.sent) == 2


def test_buttons_under_earnings_report(channel, monkeypatch, tmp_path):
    camps, bot = channel({}), Bot()
    monkeypatch.setattr(B, "get_camps", lambda uid: camps)
    monkeypatch.setattr(earn, "report", lambda *a: ("отчёт", 0))
    asyncio.run(B._earnings(1, 1, bot))
    data = [b.callback_data for row in bot.kb.inline_keyboard for b in row]
    assert data == ["camp:rep:o", "dup:scan"]
