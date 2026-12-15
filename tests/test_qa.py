"""Проверка ролика перед выкладкой: надпись стримера/канала, чужие надписи, теги, длина."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pipeline, qa  # noqa: E402

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")


def _clip(tmp_path, dur=20):
    p = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=540x960:d={dur}", "-f", "lavfi",
                    "-i", f"sine=d={dur}", "-shortest", "-pix_fmt", "yuv420p", str(p)], check=True)
    return p


def test_has_label():
    assert qa.has_label("TWITCH: Oneshotmlbb", ["▶ ONESHOTMLBB"])
    assert qa.has_label("Twitch — Smetanduck", ["twitch.tv/smetanduck"])
    assert qa.has_label("@FRAGMENTClips", ["@FRAGMENTCLIPS"])
    assert not qa.has_label("TWITCH: Smetanduck", ["KINO CHRONOGATETV"])


EXP = {"content": "mlbb", "label": "TWITCH: Smetanduck", "forbid": ["kino ChronogateTV", "TWITCH: Oneshotmlbb"],
       "tags": "#SmetanaMlbb", "title": "Камбэк #SmetanaMlbb #shorts", "desc": ""}


@ffmpeg
def test_good_clip(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {"labels": ["▶ TWITCH: SMETANDUCK"], "kind": "game"})
    assert qa.check(_clip(tmp_path), EXP)["ok"]


@ffmpeg
def test_kino_mark_on_stream(tmp_path, monkeypatch):   # тот самый случай: стрим Smetanduck с «KINO CHRONOGATETV»
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {"labels": ["▶ KINO CHRONOGATETV"], "kind": "game"})
    r = qa.check(_clip(tmp_path), EXP)
    assert not r["ok"] and any("не видно" in p for p in r["problems"]) and any("чужая" in p for p in r["problems"])


@ffmpeg
def test_short_and_missing_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {"labels": ["TWITCH: SMETANDUCK"], "kind": "game"})
    r = qa.check(_clip(tmp_path, 10), {**EXP, "title": "Камбэк #shorts"})
    assert any("15 с" in p for p in r["problems"]) and any("#SmetanaMlbb" in p for p in r["problems"])


@ffmpeg
def test_no_ai_still_checks_tech(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {})
    r = qa.check(_clip(tmp_path), EXP)
    assert r["ok"] and not r["ai"]


def test_expected_label():
    assert pipeline.expected_label({"content": "mlbb", "camp_label": "TWITCH: Smetanduck"}) == "TWITCH: Smetanduck"
    own = pipeline.expected_label({"content": "mlbb", "mark": "kino ChronogateTV"})
    assert "chronogate" not in own.lower() and own   # знак кино на стриме не ожидаем — ожидаем свой канал
    assert pipeline.expected_label({"content": "movie", "mark_kino": "@chronogatetv"}) == "@chronogatetv"


@ffmpeg
def test_ai_chatter_does_not_block(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {"labels": ["TWITCH: SMETANDUCK"], "kind": "game",
                                                            "notes": "лицо частично под субтитрами"})
    assert qa.check(_clip(tmp_path), EXP)["ok"]


def test_guest_gets_no_owner_label():
    st = pipeline.style_of({"_guest": True}, None)
    assert st["_guest"]


def test_same_streamer_other_spelling_not_forbidden():
    import os
    os.environ.setdefault("BOT_TOKEN", "1:x")
    import app.bot as B
    camps = {"a": {"label": "TWITCH: Oneshotmlbb"}, "b": {"label": "Twitch: oneshotmlbb"}}
    e = B.qa_expect({"content": "mlbb", "camp_id": "a", "camp_label": "TWITCH: Oneshotmlbb"}, camps)
    assert not any("oneshot" in f.lower() for f in e["forbid"])


def test_audit_download_fail_one_line(monkeypatch):
    from app import earn, ytupload
    monkeypatch.setattr(earn, "channel_shorts", lambda: ["a", "b"])
    monkeypatch.setattr(earn, "owners", lambda: {})
    monkeypatch.setattr(earn, "_info", lambda v: {"title": "x #SmetanaMlbb", "desc": "#SmetanaMlbb", "views": 1})
    monkeypatch.setattr(earn, "detect_camp", lambda i, c, o: "s")
    monkeypatch.setattr(ytupload, "cookies_file", lambda ch: None)
    monkeypatch.setattr(qa, "_download", lambda *a: (_ for _ in ()).throw(RuntimeError("Sign in to confirm")))
    txt = qa.audit_channel({"s": {"name": "S", "label": "TWITCH: S", "tags": "#SmetanaMlbb"}}, 30, None, "@x")
    assert "не проверены у 2" in txt and "Sign in" not in txt and "✅ В порядке: 0" in txt
