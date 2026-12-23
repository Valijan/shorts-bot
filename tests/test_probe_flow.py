"""OpenSpec reference-editing, film-probe: проба внутри нарезки — между выбором сцен и монтажом."""
from types import SimpleNamespace

import pytest

from app import bot as B
from app import pipeline
from test_queue_reliability import Bot, _env, _job, _worker  # noqa: F401

LONG = {"start": 100.0, "end": 190.0, "title": "т"}


@pytest.fixture
def cut(monkeypatch, tmp_path):
    """Нарезка фильма без сети и ffmpeg. answers — что ответит проба; choose — с какими правами выбирали сцены."""
    x = SimpleNamespace(answers=[], asked=0, choose=[], rendered=[], bot=Bot(), saved="", settings={})
    src = tmp_path / "f.mp4"
    src.write_bytes(b"x")

    async def fetch(*a):
        return src

    def ask(src, clips, dur, work, progress=None, cancelled=None):
        x.asked += 1
        a = x.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return {"state": a, "why": ""}

    def choose(A, st, *a):
        x.choose.append(st.get("_rights"))
        return [dict(LONG)]

    async def render(s, sid, clips, *a):
        x.rendered.append((s["st"]["_rights"], s["A"]["film_probe"]))
    base = {**B.DEFAULTS, "content": "movie", "kino_rights": "smart"}
    monkeypatch.setattr(B, "get_settings", lambda u: {**base, **x.settings})
    monkeypatch.setattr(B, "get_global", lambda: {"yt_mode": "button", "platforms_kino": ["yt"]})
    monkeypatch.setattr(B, "get_camps", lambda u: {})
    monkeypatch.setattr(B, "is_guest", lambda u: u == 7)
    monkeypatch.setattr(B, "film_banned", lambda t: "")
    monkeypatch.setattr(B.ytupload, "available", lambda: True)
    monkeypatch.setattr(B.rights, "check", lambda t: {"level": "notfilm"})
    monkeypatch.setattr(B.probe, "saved", lambda s: x.saved)
    monkeypatch.setattr(B.probe, "film", ask)
    monkeypatch.setattr(B.srccache, "used_spans", lambda s: [])
    monkeypatch.setattr(pipeline, "analyze", lambda *a: {"info": {"w": 1920, "h": 1080}, "dur": 3000.0, "segments": [],
                                                         "content": "movie", "lang": "ru"})
    monkeypatch.setattr(pipeline, "choose", choose)
    monkeypatch.setattr(pipeline, "render", lambda *a, **k: x.rendered.append("test") or [])
    monkeypatch.setattr(B, "_do_render", render)
    x.run = lambda **kw: _worker(monkeypatch, x.bot, [_job(1, **{"uid": 1, **kw})], fetch)
    return x


def test_clean_film_is_cut_as_chosen(cut):
    cut.answers = ["clean"]
    cut.run()
    assert cut.choose == ["clean"] and cut.rendered == [("clean", "clean")]


@pytest.mark.parametrize("answer", ["claim", "", RuntimeError("Studio не открылась")])
def test_other_answers_choose_short_scenes(cut, answer):
    state = "" if isinstance(answer, Exception) else answer
    cut.answers = [answer]
    cut.run()
    assert cut.choose == ["clean", state] and cut.rendered == [(state, state)]


def test_block_stops_before_montage_and_button_cuts(cut):
    cut.answers = ["block"]
    cut.run()
    assert not cut.rendered and any("заблокировал" in t for _, t in cut.bot.sent)
    key = next(iter(B.store.read_json(B.RIGHTS_HOLD, {})))
    job = B.rights_take(key)
    cut.run(over=job["over"], film_probe=job["film_probe"])
    assert cut.asked == 1 and cut.choose[-1] == "block" and cut.rendered == [("block", "block")]


def test_saved_block_stops_before_choosing(cut):
    cut.saved = "block"
    cut.run()
    assert not cut.choose and not cut.asked and not cut.rendered


@pytest.mark.parametrize("kw", [{"uid": 7}, {"over": {"test": 1}}, {"film_probe": "clean", "sent": [[1, 2]]}])
def test_guest_test_cut_and_resumed_job_are_not_probed(cut, kw):
    cut.run(**kw)
    assert cut.asked == 0 and cut.rendered


def test_owner_ranges_are_probed_but_not_changed(cut):
    cut.answers, cut.settings = ["claim"], {"ranges": [(100.0, 190.0)]}
    cut.run()
    assert cut.choose == ["clean"] and cut.rendered == [("claim", "claim")]


def test_top_five_does_not_count_as_clean(cut, monkeypatch):
    seen = []

    async def top(s, *a):
        seen.append(s["st"]["_rights"])
    monkeypatch.setattr(B, "_do_top", top)
    cut.settings = {"pick": "top"}
    cut.run()
    assert seen == [""]   # значит, и «ещё клипы» после неё будут короткими


def test_probe_switched_off_is_said(cut):
    cut.settings = {"kino_rights": "off"}
    cut.run()
    assert not cut.asked and cut.rendered == [("", "")] and any("не проверены" in t for _, t in cut.bot.sent)


def test_cancel_during_the_probe(cut, monkeypatch):
    monkeypatch.setattr(B.probe, "film", lambda *a: (_ for _ in ()).throw(pipeline.Cancelled()))
    cut.run()
    assert not cut.rendered and not any("❌" in t for _, t in cut.bot.sent)
