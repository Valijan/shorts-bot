"""OpenSpec reference-editing: проба прав, сцены и части, эдит «авто», допуск музыки, игровые названия."""
import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app import ai, media, outro, pipeline, probe, qa, store, ui, verdict, ytupload
from app import bot as B

# ---------- проба в Studio ----------


class Loc:
    def __init__(self, page, sel):
        self.page, self.sel, self.first = page, sel, self

    def set_input_files(self, *a, **k):
        self.page.files.append(a[0])

    def wait_for(self, **k):
        if "video-url" in self.sel and not self.page.has_id:
            raise RuntimeError("нет ссылки")

    def get_attribute(self, *a, **k):
        return "https://youtube.com/shorts/NEWdraft001"

    def inner_text(self, **k):
        return self.page.body


class Page:
    url = "https://studio.youtube.com/channel/x"

    def __init__(self, has_id=True, body=""):
        self.files, self.clicks, self.has_id, self.body = [], [], has_id, body

    def locator(self, sel):
        return Loc(self, sel)

    def content(self):
        return "https://youtu.be/OLDvideo001"

    def wait_for_timeout(self, *a):
        pass


@pytest.fixture
def studio(monkeypatch, tmp_path):
    import playwright.sync_api as pw
    page = Page()
    ctx = SimpleNamespace(new_page=lambda: page, close=lambda: page.clicks.append("closed"))
    monkeypatch.setattr(pw, "sync_playwright", _Ctx)
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ytupload, "_refused", lambda c: {})
    monkeypatch.setattr(ytupload, "_context", lambda *a, **k: ctx)
    monkeypatch.setattr(ytupload, "_open_upload", lambda *a: None)
    monkeypatch.setattr(ytupload, "_type_box", lambda *a: None)
    monkeypatch.setattr(ytupload, "_verify_visible", lambda p: False)
    monkeypatch.setattr(ytupload, "_click_first", lambda p, sels, *a: page.clicks.append(sels[0]) or True)
    monkeypatch.setattr(ytupload, "_wait_uploaded", lambda p: None)
    monkeypatch.setattr(ytupload, "_wait_checks", lambda *a: "claim")
    monkeypatch.setattr(ytupload, "_delete_video", lambda p, v: page.clicks.append("del " + v) or True)
    monkeypatch.setattr(ytupload, "_note_upload", lambda c: page.clicks.append("counted"))
    return page


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_probe_never_publishes_and_deletes_its_draft(studio, monkeypatch):
    seen = []
    r = ytupload.probe(Path("x.mp4"), "kino", on_draft=seen.append)
    assert r["answer"] == "claim" and not r["draft"] and seen == ["NEWdraft001"]
    assert not any("done-button" in c or "PUBLIC" in c or "PRIVATE" in c for c in studio.clicks)
    assert studio.clicks[-3:] == ["del NEWdraft001", "closed", "counted"]


def test_probe_reports_a_draft_it_could_not_delete(studio, monkeypatch):
    monkeypatch.setattr(ytupload, "_delete_video", lambda p, v: False)
    assert ytupload.probe(Path("x.mp4"))["draft"].endswith("NEWdraft001")
    studio.has_id = False   # id не узнали — чужое видео удалять нельзя, говорим владельцу
    monkeypatch.setattr(ytupload, "_delete_video", lambda *a: pytest.fail("удаляет неизвестно что"))
    assert "studio.youtube.com" in ytupload.probe(Path("x.mp4"))["draft"]


def test_probe_deletes_draft_after_a_failure(studio, monkeypatch):
    def boom(*a):
        raise RuntimeError("окно упало")
    monkeypatch.setattr(ytupload, "_wait_checks", boom)
    r = ytupload.probe(Path("x.mp4"))
    assert r["answer"] == "" and "упало" in r["error"] and "del NEWdraft001" in studio.clicks


def test_probe_respects_limit(monkeypatch):
    monkeypatch.setattr(ytupload, "needs_verify", lambda c: False)
    monkeypatch.setattr(ytupload, "paused", lambda c: "")
    monkeypatch.setattr(ytupload, "limit_until", lambda c: 9e9)
    monkeypatch.setattr(ytupload, "limit_msg", lambda c: "лимит")
    monkeypatch.setattr(ytupload, "_context", lambda *a, **k: pytest.fail("открыл браузер"))
    assert ytupload.probe(Path("x.mp4"))["error"] == "лимит"


# ---------- проба фильма ----------

CLIPS = [{"start": float(s), "end": s + 90.0} for s in (100, 900, 2000, 3000, 3300)]


@pytest.fixture
def film(monkeypatch, tmp_path):
    src = tmp_path / "f.mp4"
    src.write_bytes(b"film" * 1000)
    monkeypatch.setattr(probe, "FILE", tmp_path / "p.json")
    monkeypatch.setattr(probe, "DRAFTS", tmp_path / "d.json")
    monkeypatch.setattr(probe, "_cut", lambda s, a, b, dst: dst.write_bytes(b"x"))
    box = SimpleNamespace(src=src, asked=0, answers=[], tmp=tmp_path)

    def ask(path, chan, on_draft=None):
        box.asked += 1
        a = box.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, dict) else {"answer": a, "error": "", "draft": "", "file_sent": True}
    monkeypatch.setattr(probe.ytupload, "probe", ask)
    box.run = lambda *a: (box.answers.extend(a), probe.film(src, CLIPS, 3600.0, tmp_path))[1]["state"]
    return box


@pytest.mark.parametrize("got,state,asked", [
    (("clean", "clean", "clean"), "clean", 3), (("clean", "claim", "clean"), "claim", 3),
    (("clean", "block"), "block", 2), (("clean", "", "clean"), "clean", 3), (("clean", "", ""), "", 3)])
def test_film_answers(film, got, state, asked):
    assert film.run(*got) == state and film.asked == asked
    assert not list(film.tmp.glob("probe_*.mp4"))
    assert probe.saved(film.src) == state


def test_same_film_is_not_asked_again_for_30_days(film):
    film.run("clean", "clean", "clean")
    assert probe.saved(film.src) == "clean"
    store.update_json(probe.FILE, lambda d: {k: {**v, "t": time.time() - 31 * 86400} for k, v in d.items()}, {})
    assert probe.saved(film.src) == ""


def test_restart_asks_only_the_rest(film):
    with pytest.raises(KeyboardInterrupt):
        film.run("clean", KeyboardInterrupt())
    assert probe.saved(film.src) == ""
    assert film.run("clean", "clean") == "clean" and film.asked == 4


def test_limit_stops_asking(film):
    r = {"answer": "", "error": "лимит", "limit": 5, "file_sent": False}
    assert film.run(r) == "" and film.asked == 1 and probe.saved(film.src) == ""
    assert "59 секунд" in probe.text({"state": "", "why": "лимит"})


class Sent:
    def __init__(self, fail=False):
        self.fail, self.text = fail, []

    async def send_message(self, chat, text, **k):
        if self.fail:
            raise RuntimeError("нет связи")
        self.text.append(text)


def test_undeleted_draft_is_told_even_after_cancel(film, monkeypatch):
    link = "https://youtube.com/shorts/LEFTdraft01"
    film.answers = [{"answer": "clean", "error": "", "draft": link, "file_sent": True}]
    stop = iter([False, True])
    with pytest.raises(pipeline.Cancelled):
        probe.film(film.src, CLIPS, 3600.0, film.tmp, cancelled=lambda: next(stop))
    assert probe.leftovers() == [link]
    asyncio.run(probe.tell(Sent(fail=True), 1))
    assert probe.leftovers() == [link]   # сообщение не дошло — не забываем
    bot = Sent()
    asyncio.run(probe.tell(bot, 1))
    asyncio.run(probe.tell(bot, 1))
    assert len(bot.text) == 1 and link in bot.text[0] and not probe.leftovers()


def test_draft_in_work_is_not_a_leftover(film, monkeypatch):
    def ask(path, chan, on_draft=None):
        on_draft("WORKdraft01")
        assert probe.leftovers() == [] and "WORKdraft01" in probe.DRAFTS.read_text()   # переживёт обрыв
        return {"answer": "clean", "error": "", "draft": "", "file_sent": True}
    monkeypatch.setattr(probe.ytupload, "probe", ask)
    probe._upload(film.tmp / "x.mp4")
    assert probe.leftovers() == [] and "WORKdraft01" not in probe.DRAFTS.read_text()


def test_probe_error_is_safe_for_telegram():
    t = probe.text({"state": "", "why": 'locator resolved to hidden <div id="textbox">\nCall log: <a>'})
    assert "&lt;div" in t and "<" not in t and "Call log" not in t


def test_retry_does_not_prolong_old_answers(film):
    film.run("clean", "", "")
    store.update_json(probe.FILE, lambda d: {k: {**v, "t": time.time() - 29 * 86400} for k, v in d.items()}, {})
    film.run("", "")
    assert next(iter(json.loads(probe.FILE.read_text()).values()))["t"] < time.time() - 28 * 86400


def test_piece_is_small_and_plays(tmp_path):
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x960:r=30:d=3", "-f", "lavfi",
                    "-i", "sine=d=3", "-preset", "ultrafast", str(src)], check=True)
    probe._cut(src, 0.5, 2.5, tmp_path / "o.mp4")
    i = media.probe(tmp_path / "o.mp4")
    assert (i["w"], i["h"]) == (1440, 720) and i["audio"] and abs(i["duration"] - 2) < 0.2


def test_pieces_come_from_different_places():
    got = probe.pieces(CLIPS, 3600.0)
    assert [a for a, _ in got] == [100, 2000, 3300] and all(30 <= b - a <= 59 for a, b in got)
    one = probe.pieces([{"start": 10.0, "end": 20.0}], 3600.0)
    assert len(one) == 3 and all(30 <= b - a <= 59 for a, b in one) and one[-1][0] > 1000
    assert probe.pieces([], 40.0) == [(0.0, 40.0)]


def test_block_waits_for_the_owner_button(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "RIGHTS_HOLD", tmp_path / "h.json")
    sent = []

    class Bot:
        async def send_message(self, chat, text, reply_markup=None, **k):
            sent.append((text, reply_markup.inline_keyboard[0][0]))

    async def status(*a, **k):
        pass
    asyncio.run(B._hold_film(Bot(), 1, {"type": "new", "uid": 1, "film_probe": "block", "over": {}}, status))
    text, btn = sent[0]
    assert "заблокировал" in text and btn.text == "Всё равно резать"
    job = B.rights_take(btn.callback_data.split(":")[1])
    assert job["over"]["probe_ok"] == 1 and job["film_probe"] == "block"


@pytest.mark.parametrize("over,g,uid,on", [({}, {}, 1, True), ({"test": 1}, {}, 1, False), ({}, {}, 7, False),
                                           ({}, {"yt_mode": "off"}, 1, False), ({}, {"platforms_kino": ["ig"]}, 1, False)])
def test_who_is_probed(monkeypatch, over, g, uid, on):
    monkeypatch.setattr(B, "is_guest", lambda u: u == 7)
    monkeypatch.setattr(B, "get_global", lambda: {"yt_mode": "button", "platforms_kino": ["yt"], **g})
    monkeypatch.setattr(B.ytupload, "available", lambda: True)
    assert B.film_probe_on({"uid": uid, "over": over}, {}) is on


def test_clip_verdict_shows_probe(monkeypatch):
    monkeypatch.setattr(verdict, "_history", lambda *a: None)
    monkeypatch.setattr(verdict, "_current", lambda m: ({"x": 1}, {}))
    of = lambda p: verdict.of("c", {"content": "movie", "title": "x", "qa_ok": True, **p})  # noqa: E731
    assert of({})["level"] == of({"probe": "clean"})["level"] == "green"
    assert of({"probe": "claim"})["level"] == of({"probe": ""})["level"] == "yellow"
    assert of({"probe": "block"})["level"] == "red"


# ---------- сцены и части ----------

SEGS = [{"s": float(t), "e": t + 4.0, "t": "Фраза.", "words": [{"s": float(t), "e": t + 4.0, "w": "Фраза."}]}
        for t in range(0, 600, 5)]


def _pick(monkeypatch, clip, **st):
    monkeypatch.setattr(pipeline, "_use_llm", lambda: True)
    monkeypatch.setattr(ai, "pick_llm", lambda *a, **k: [{"title": "т", "score": 9, "type": "best", **clip}])
    A = {"dur": 600.0, "segments": SEGS, "cuts": [], "events": [], "score": np.zeros(600), "lang": "ru", "content": "movie"}
    got = pipeline.choose(A, {"content": "movie", "_rights": "clean", **st}, 1)
    return got, [p for c in got for p in pipeline.split_scene(c, SEGS)]


def test_scene_stays_whole(monkeypatch):
    _, parts = _pick(monkeypatch, {"start": 100.0, "end": 195.0, "cliff": [150.0]})
    assert len(parts) == 1 and "part" not in parts[0] and 90 <= parts[0]["end"] - parts[0]["start"] <= 100


def test_short_scene_is_not_stretched(monkeypatch):
    got, _ = _pick(monkeypatch, {"start": 100.0, "end": 139.0})
    assert got[0]["end"] - got[0]["start"] < 42


def test_long_scene_with_a_question_goes_in_parts(monkeypatch):
    _, parts = _pick(monkeypatch, {"start": 100.0, "end": 299.0, "cliff": [199.0]})
    assert [p["part"] for p in parts] == [1, 2] and abs(parts[0]["end"] - 199) < 1
    assert parts[1]["end"] > 298 and all(p["end"] - p["start"] <= 120 for p in parts)


@pytest.mark.parametrize("extra,st", [({}, {}), ({"cliff": [110.0]}, {}), ({"cliff": [199.0]}, {"movie_parts": "off"})])
def test_long_scene_without_a_question_keeps_its_ending(monkeypatch, extra, st):
    _, parts = _pick(monkeypatch, {"start": 100.0, "end": 299.0, **extra}, **st)
    assert len(parts) == 1 and parts[0]["end"] > 298 and parts[0]["end"] - parts[0]["start"] <= 121


def test_unproved_rights_mean_short_and_no_parts(monkeypatch):
    _, parts = _pick(monkeypatch, {"start": 100.0, "end": 299.0, "cliff": [199.0]}, _rights="claim")
    assert len(parts) == 1 and parts[0]["end"] - parts[0]["start"] <= 53


@pytest.mark.parametrize("beats", [
    [(100.0, 160.0, "setup"), (500.0, 506.0, "end")],
    [(50.0, 100.0, "setup"), (200.0, 220.0, "climax"), (300.0, 306.0, "end")],
    [(10.0, 13.0, "hook"), (100.0, 170.0, "setup"), (200.0, 260.0, "climax")]])
def test_story_never_exceeds_the_limit(monkeypatch, beats):
    a, b = beats[0][0], beats[-1][1]
    got, _ = _pick(monkeypatch, {"start": a, "end": b, "beats": beats}, _rights="")
    for c in got:
        n = sum(e - s for s, e, _ in c["beats"]) if c.get("beats") else c["end"] - c["start"]
        assert 20 <= n <= 52.5
    assert got


def test_top_of_an_unproved_film_is_short(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(pipeline, "choose", lambda A, st, k, lengths=None: seen.append(lengths[1] * k) or [])
    for r in ("", "claim", "clean"):
        with pytest.raises(RuntimeError):
            pipeline.compile_top(None, tmp_path, {"content": "movie", "_rights": r}, {}, None)
    assert seen[0] <= 59 and seen[1] <= 59 and seen[2] == 110


@pytest.mark.parametrize("raw,strong,cliff", [
    ({"strong": "WIN ", "cliff": [50, "40"]}, "win", [40.0, 50.0]), ({}, "none", None), ({"strong": "круто"}, "none", None),
    ({"strong": None, "cliff": "скоро"}, "none", None), ({"cliff": [1, 2, 3]}, "none", [1.0, 2.0]), ({"cliff": 5}, "none", None)])
def test_ai_fields(raw, strong, cliff):
    f = ai._story_fields(raw)
    assert f["strong"] == strong and f.get("cliff") == cliff


def test_season_moves_cliff_with_the_scene():
    from app import season
    assert season._shift_clip({"start": 1.0, "end": 2.0, "cliff": [1.5]}, 100.0)["cliff"] == [101.5]


def test_edit_only_after_a_strong_moment():
    w = pipeline.wants_edit
    assert w({}, {"strong": "win"}) and not w({}, {"strong": "none"}) and not w({}, {})
    assert w({"kino_outro": "on"}, {}) and not w({"kino_outro": "off"}, {"strong": "win"})


def test_edit_setting_moves_once(monkeypatch, tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"1": {"kino_outro": "on"}, "2": {"kino_outro": "off"}, "3": {}}), encoding="utf-8")
    monkeypatch.setattr(B, "SETTINGS_FILE", f)
    monkeypatch.setattr(B, "load_all", lambda: json.loads(f.read_text(encoding="utf-8")))
    B._migrate_kino_outro()
    d = B.load_all()
    assert (d["1"]["kino_outro"], d["2"]["kino_outro"], d["3"]) == ("auto", "off", {})
    d["1"]["kino_outro"] = "on"
    store.write_json(f, d)
    B._migrate_kino_outro()
    assert B.load_all()["1"]["kino_outro"] == "on"


@pytest.mark.parametrize("bpm", [70, 75, 80, 92, 100, 110, 120, 128, 140, 160])
def test_edit_is_never_longer_than_six_seconds(monkeypatch, tmp_path, bpm):
    beat = 60 / bpm
    monkeypatch.setattr(outro, "hot_start", lambda t: 0.0)
    monkeypatch.setattr(outro, "beat_info", lambda *a: (0.0, beat))
    assert outro._timing(tmp_path / "a.mp3")[2] * outro.N_SHOTS <= 6.001
    monkeypatch.setattr(outro, "find_hero_shots", lambda *a, n=3, rank=0, avoid=(), **k:
                        [(500.0, .5, .5)] if rank else [(t, .5, .5) for t in (10., 100., 200., 300.)])
    seq = outro.whip_sequence(None, 5, 20, [], tmp_path, beat)
    assert len(seq) >= 3 and sum(p[3] for p in seq) <= 6.001


# ---------- музыка ----------

@pytest.fixture
def music(monkeypatch, tmp_path):
    m = tmp_path / "music"
    for d in ("ref", "edit", "drama"):
        (m / d).mkdir(parents=True)
    for n in ("ref/ego.mp3", "ref/enigma.mp3", "edit/x_00.mp3", "drama/free.mp3", "drama/mine.mp3"):
        (m / n).write_bytes(n.encode())
    (m / "CREDITS.txt").write_text("\ufeffМузыка: Pixabay\n\ndrama/free.mp3 (Pixabay ID 1)\n../../x.mp3 (Pixabay ID 2)\n",
                                   encoding="utf-8")
    monkeypatch.setattr(outro.fx, "MUSIC_DIR", m)
    for k, v in (("CREDITS", m / "CREDITS.txt"), ("REF_DIR", m / "ref"), ("EDIT_DIR", m / "edit"),
                 ("RIGHTS", tmp_path / "r.json"), ("USED", tmp_path / "u.json")):
        monkeypatch.setattr(outro, k, v)
    monkeypatch.setattr(outro, "_timing", lambda t: (t, 0.0, 2.0))
    return m


def _names(mood="drama"):
    return {outro.plan_music(mood)[0].name for _ in range(12)}


def test_unchecked_track_never_plays(music):
    for mood in ("drama", "action", "sad", ""):
        assert _names(mood) == {"free.mp3"}
    assert outro.plan_music("drama", music / "ref/ego.mp3")[0].name == "free.mp3"
    (music / "CREDITS.txt").unlink()
    assert outro.plan_music("drama")[0] is None


def test_clean_track_plays_for_30_days(music):
    ego = music / "ref/ego.mp3"
    outro.set_rights(ego, "clean")
    assert _names() == {"free.mp3", "ego.mp3"}
    outro._note(outro.track_id(ego), t=time.time() - 31 * 86400)
    assert _names() == {"free.mp3"} and outro.next_to_check() is not None
    outro.set_rights(ego, "claim", "чужое")
    assert not outro.allowed(ego) and "ego — чужое" in outro.music_text()
    ego.replace(music / "ref/enigma.mp3")
    assert not outro.allowed(music / "ref/enigma.mp3")   # переименование запрет не снимает


def test_one_track_a_day(music, monkeypatch, tmp_path):
    asked, ans = [], ["", "claim", "clean"]
    monkeypatch.setattr(probe, "DRAFTS", tmp_path / "d.json")
    monkeypatch.setattr(outro, "track_video", lambda t, f: asked.append(t.name) or f.write_bytes(b"x"))
    monkeypatch.setattr(probe.ytupload, "probe", lambda *a, **k: {"answer": ans.pop(0), "draft": "", "error": ""})
    days = iter(["1", "1", "2", "3", "4", "4"])
    monkeypatch.setattr(probe.time, "strftime", lambda *a: next(days))
    for _ in range(6):
        if not ans:
            break
        probe.check_track(tmp_path)
    assert asked == ["ego.mp3", "enigma.mp3", "x_00.mp3"]   # без ответа — в конец очереди, не по кругу сразу
    st = {r["name"]: r.get("state") for r in json.loads(outro.RIGHTS.read_text(encoding="utf-8"))["tracks"].values()}
    assert st == {"ego": None, "enigma": "claim", "x_00": "clean"}


@pytest.mark.parametrize("answer,film_state,off", [("claim", "clean", True), ("claim", "claim", False),
                                                   ("claim", "", False), ("clean", "clean", False)])
def test_late_claim_takes_the_track_off(music, answer, film_state, off):
    ego = music / "ref/ego.mp3"
    outro.set_rights(ego, "clean")
    sent = []

    class Bot:
        async def send_message(self, *a, **k):
            sent.append(a)
    asyncio.run(ui._track_off(Bot(), 1, {"probe": film_state, "track": [outro.track_id(ego), "ego"]}, answer))
    assert outro.allowed(ego) is not off and len(sent) == off


def test_background_music_uses_the_same_gate(music):
    assert [p.name for p in outro.fx.any_music()] == ["free.mp3"]


def test_track_goes_to_clip_card(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "OUTBOX", tmp_path / "o")
    monkeypatch.setattr(B, "get_global", lambda: {"yt_mode": "button"})
    monkeypatch.setattr(B.ytupload, "available", lambda: True)
    monkeypatch.setattr(B.cfg, "LLM_ON", False)
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")

    def cut(free, start):
        r = {"path": str(f), "start": start, "end": start + 20, "content": "movie", "text": "Т",
             "applied": {"track": "ego", "track_id": "abc", "track_free": free}}
        cid = B.yt_prepare(r, {"segments": [], "film_probe": "clean"}, {**B.DEFAULTS, "content": "movie"})["id"]
        return json.loads((tmp_path / "o" / f"{cid}.json").read_text())
    m = cut(False, 0)
    assert m["track"] == ["abc", "ego"] and m["music"] and m["probe"] == "clean"
    m = cut(True, 50)
    assert "track" not in m and "music" not in m


# ---------- игры ----------

@pytest.mark.parametrize("title,hollow", [
    ("Mobile Legends: реакция стримера после катки", True), ("Момент из катки в MLBB", True),
    ("Лучшие моменты PUBG Mobile 🔥 #pubg", True), ("Oneshotmlbb: реакция на катке", True), ("", True),
    ("Стример в шоке", True), ("Эмоции стримера", True), ("Прикол со стрима", True), ("Весёлая катка", True),
    ("Общение со зрителями", True), ("Вот это да", True), ("Ты должен это видеть", True), ("Insane moment", True),
    ("Crazy reaction", True), ("MLBB highlights", True), ("O'yin lahzasi", True), ("Eng yaxshi lahzalar", True),
    ("Strimer reaksiyasi", True), ("1v5", False), ("1 против 5 и победа", False), ("Чу и Х.Борг против всех", False),
    ("Ling 1v3 clutch", False), ("Украл Лорда у пятерых", False),
    ("Реакция стримера на кражу Лорда", False), ("Фанни вынесла всю команду", False), ("В кого жать таунт?", False),
    ("Savage на Ланселоте 🔥 #mlbb", False), ("Камбэк с одной вышкой | OneShot", False)])
def test_hollow_titles(title, hollow):
    assert ai.hollow_title(title, "TWITCH: oneshotmlbb") is hollow


def test_nick_in_another_case_and_alphabet_is_not_an_event():
    assert ai.hollow_title("Реакция Сметаны на катку", "TWITCH: SMETANA #smetana")
    assert not ai.hollow_title("Сметана украл Лорда", "TWITCH: SMETANA #smetana")


def test_title_is_rewritten_once(monkeypatch):
    monkeypatch.setattr(ai.cfg, "LLM_ON", True)
    said = ["Mobile Legends: реакция стримера", "Тигрил поймал пятерых 🔥"]
    monkeypatch.setattr(ai, "_claude", lambda *a: json.dumps({"title": said.pop(0), "desc": "д", "tags": "#mlbb"}))
    clip = {"title": "", "start": 0, "end": 9, "type": "kill"}
    assert ai.publish_text(clip, [], "mlbb", must_tags="#oneshotmlbb")["title"].startswith("Тигрил поймал") and not said
    said[:] = ["Момент из катки", "Реакция стримера", "лишний"]
    r = ai.publish_text({**clip, "title": "Украл Лорда"}, [], "mlbb", must_tags="#oneshotmlbb")
    assert r["title"].startswith("Украл Лорда") and said == ["лишний"] and r["tags"].startswith("#oneshotmlbb")


def test_hollow_title_waits_for_the_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(qa.media, "probe", lambda p: {"duration": 20, "audio": True})
    monkeypatch.setattr(qa.media, "silence", lambda p: 0)
    monkeypatch.setattr(qa, "frames", lambda *a: [])
    r = qa.check(tmp_path / "a.mp4", {"content": "mlbb", "title": "Реакция стримера после катки #mlbb"})
    assert r["codes"] == ["title"] and not r["ok"]
    assert qa.check(tmp_path / "a.mp4", {"content": "movie", "title": "Реакция"})["ok"]


def test_tip_wins_only_when_close(monkeypatch):
    def pick(tip, kill):
        monkeypatch.setattr(ai, "ask_list", lambda *a: [
            {"start": 0, "end": 20, "title": "Бой", "type": "kill", "score": kill, "question": "без знака"},
            {"start": 50, "end": 70, "title": "Сборка", "type": "tip", "score": tip, "question": "Что собрать на Ланселота?"}])
        got = ai.pick_llm([], 2, 15, 30, "ru", "mlbb")
        return max(got, key=lambda c: c["score"])
    best = pick(8, 8)
    assert best["type"] == "tip" and pipeline.plate_text(best) == "Что собрать на Ланселота?"
    best = pick(6, 8)
    assert best["type"] == "kill" and pipeline.plate_text(best) == "Бой"


def _plate_px(f, t):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(f), "-frames:v", "1", "-vf",
                        "crop=1080:270:0:300,format=gray", "-f", "rawvideo", "-"], capture_output=True)
    return max(r.stdout, default=0)


@pytest.mark.parametrize("title,bright", [("hook", True), ("off", False)])
def test_plate_is_on_the_first_frame_of_the_teaser(tmp_path, title, bright):
    src = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x101010:s=1080x1920:r=30:d=9",
                    "-f", "lavfi", "-i", "sine=d=9", "-shortest", "-preset", "ultrafast", str(src)], check=True)
    c = {"title": "Бой", "question": "В кого жать?", "fx_t": [7.0], "_style": {"title": title, "hook_dark": True}}
    out = pipeline._teaser(src, tmp_path, c, {"teaser": "on", "content": "mlbb"}, {"audio": True})
    assert out.name == "teaser.mp4" and (_plate_px(out, 0) > 150) is bright and _plate_px(out, 3) < 60
    assert abs(media.probe(out)["duration"] - 10.5) < 0.2
