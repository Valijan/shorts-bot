"""Просьба владельца словами, план сцен и выбор моментов по подписке Claude."""
import json
import subprocess

import pytest

from app import ai, bot, pipeline

URL = "https://youtu.be/abc"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(ai, "_sub_off_until", 0.0)
    monkeypatch.setattr(ai, "_key_off_until", 0.0)
    monkeypatch.setattr(ai.cfg, "CLAUDE_SUB", True)
    monkeypatch.setattr(ai, "_sub_exe", lambda: "claude")


@pytest.mark.parametrize("text", ["только драки, без разговоров", "возьми момент где он сбежал", "только экшен"])
def test_plain_words_are_a_request(text):
    over = bot.with_ask(bot.parse_overrides(f"{text} {URL}"), f"{text} {URL}")
    assert over["ask"] == text and over["confirm"] == "on"


@pytest.mark.parametrize("text", ["", "фильм 3", "mlbb 2 клипа", "топ", "тест фильм 2", "сезон 5", "/film",
                                  "сериал Менталист 5 серия", "только это 1:20-2:05"])
def test_short_notes_stay_notes(text):
    over = bot.parse_overrides(f"{text} {URL}")
    assert bot.with_ask(over, f"{text} {URL}") == over


def test_right_away_and_test_skip_the_question():
    for t in ("сразу нарежь только драки", "тест только драки без разговоров"):
        over = bot.with_ask(bot.parse_overrides(t), t)
        assert over["ask"] and "confirm" not in over


def test_plan_shows_film_reason_and_escapes():
    t = bot.plan_text([{"start": 60, "end": 125, "title": "Побег <3", "why": "погоня & крыша", "film_ai": "Беглец"}])
    assert "«Беглец»" in t and "1:00–2:05" in t and "&lt;3" in t and "&amp;" in t
    long = bot.plan_text([{"start": 0, "end": 60, "title": "т" * 60, "why": "п" * 140}] * 60)
    assert len(long) < 3800


def _run(monkeypatch, out, code=0):
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, code, json.dumps(out).encode(), b"")
    monkeypatch.setattr(ai.subprocess, "run", fake)
    return seen


def test_subscription_gets_no_keys_and_only_search(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://x")
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/c")
    seen = _run(monkeypatch, {"result": "ок", "is_error": False})
    assert ai.subscription("привет") == "ок"
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "BOT_TOKEN"} & set(seen["env"])
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == "/c" and "PATH" in seen["env"]
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == "WebSearch" and seen["input"].decode() == "привет"


def test_not_logged_in_pauses_and_falls_back(monkeypatch):
    _run(monkeypatch, {"result": "Not logged in · Please run /login", "is_error": True}, 1)
    monkeypatch.setattr(ai, "_llm", lambda *a: '{"clips":[{"start":1,"end":40}]}')
    assert ai.ask_list("x", "clips", 100, sub=True) == [{"start": 1, "end": 40}]
    with pytest.raises(RuntimeError, match="паузе"):
        ai.subscription("x")


def test_empty_key_is_not_asked_again(monkeypatch):
    calls = []

    def dead(*a):
        calls.append(1)
        raise RuntimeError("429 API_KEY_QUOTA_EXHAUSTED")
    monkeypatch.setattr(ai.cfg, "ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ai.cfg, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(ai, "_gem_off_until", 0.0)
    monkeypatch.setattr(ai, "_anthropic", dead)
    monkeypatch.setattr(ai, "_gemini", lambda *a: "g")
    assert ai.llm("x") == ai.llm("x") == ai.llm("x", 10, "fast") == "g" and len(calls) == 1


@pytest.mark.parametrize("guest", [False, True])
def test_choose_passes_request_and_keeps_guests_off_subscription(monkeypatch, guest):
    got = {}

    def pick(*a, **kw):
        got.update(extra=a[7], **kw)
        return []
    monkeypatch.setattr(pipeline, "_use_llm", lambda: True)
    monkeypatch.setattr(ai, "pick_llm", pick)
    monkeypatch.setattr(ai, "pick_heuristic", lambda *a, **k: [])
    A = {"dur": 100.0, "segments": [{"s": 0.0, "e": 5.0, "t": "а", "words": []}], "cuts": [], "score": [], "events": [],
         "loud": [], "lang": "ru", "src_title": "Беглец", "content": "movie", "info": {}}
    st = {"content": "movie", "content_lock": 1, "ask": "только погони", "length": "auto", "_guest": guest}
    pipeline.choose(A, st, 3)
    assert "только погони" in got["extra"] and "Беглец" in got["extra"] and bool(got.get("sub")) is not guest
