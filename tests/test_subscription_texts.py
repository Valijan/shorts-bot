"""Тексты пишет подписка владельца, когда не ответили ни ключ Claude, ни Gemini."""
import json
import subprocess

import pytest

from app import ai, bot, pipeline

SEGS = [{"s": 0.0, "e": 5.0, "t": "привет братан", "words": []}]


@pytest.fixture(autouse=True)
def dead_keys(monkeypatch):
    def dead(*a):
        raise RuntimeError("Gemini 429: лимит исчерпан")
    monkeypatch.setattr(ai, "_llm", dead)
    monkeypatch.setattr(ai, "_sub_off_until", 0.0)
    monkeypatch.setattr(ai, "_text_off_until", 0.0)
    monkeypatch.setattr(ai.cfg, "CLAUDE_SUB", True)
    monkeypatch.setattr(ai.cfg, "LLM_ON", True)
    monkeypatch.setattr(ai, "_sub_exe", lambda: "claude")
    bot.PUBTEXT.clear()
    yield
    bot.PUBTEXT.clear()


def _sub(monkeypatch, answer):
    calls = []

    def fake(cmd, **kw):
        calls.append((cmd, kw))
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": answer}).encode(), b"")
    monkeypatch.setattr(ai.subprocess, "run", fake)
    return calls


def _pub(**st):
    r = {"path": "a.mp4", "content": "mlbb", "title": "Рабочий заголовок", "start": 0, "end": 5}
    return bot.pub_text(r, st, SEGS, "ru")


def test_owner_title_comes_from_subscription(monkeypatch):
    calls = _sub(monkeypatch, '{"title":"Фанни забрала троих 🔥","desc":"Тройной кил.","tags":"#fanny"}')
    got = _pub()
    assert "Фанни забрала троих" in got["title"] and "lost" not in got
    cmd = calls[0][0]
    assert cmd[cmd.index("--tools") + 1] == "" and "WebSearch" not in cmd


def test_guest_gets_stub_without_subscription(monkeypatch):
    calls = _sub(monkeypatch, "{}")
    assert _pub(_guest=True)["lost"] and not calls


def test_working_keys_do_not_spend_subscription(monkeypatch):
    calls = _sub(monkeypatch, "{}")
    monkeypatch.setattr(ai, "_llm", lambda *a: "ок")
    with ai.spare_sub():
        assert ai.llm("x") == "ок"
    assert not calls


def test_images_and_plain_calls_stay_on_keys(monkeypatch):
    calls = _sub(monkeypatch, "ок")
    with pytest.raises(RuntimeError, match="429"):
        ai.llm("x")
    with ai.spare_sub(), pytest.raises(RuntimeError, match="429"):
        ai.llm([{"type": "image", "source": {}}])
    assert not calls


def test_silence_pauses_texts_but_not_moments(monkeypatch):
    calls = _sub(monkeypatch, subprocess.TimeoutExpired("claude", 1))
    assert _pub()["lost"]
    with ai.spare_sub(), pytest.raises(RuntimeError, match="429"):
        ai.llm("x")
    assert len(calls) == 1 and ai._sub_off_until == 0.0 and ai._text_off_until > 0


def test_permission_ends_with_the_block():
    with pytest.raises(ValueError), ai.spare_sub():
        raise ValueError
    assert not ai._last.spare


@pytest.mark.parametrize("guest", [False, True])
def test_film_hooks(monkeypatch, guest):
    calls = _sub(monkeypatch, '{"scenes":[{"mood":"action","hooks":["Он бежит"]}]}')
    monkeypatch.setattr(pipeline, "split_scene", lambda c, s: [dict(c)])
    clips = [{"start": 0.0, "end": 5.0, "title": "Побег"}]
    A = {"segments": SEGS, "lang": "ru", "score": [], "loud": [], "events": [], "cuts": [], "dur": 5.0}
    monkeypatch.setattr(pipeline, "guess_mood", lambda *a: "drama")
    pipeline.movie_parts(clips, A, {"_guest": guest})
    assert bool(calls) is not guest
