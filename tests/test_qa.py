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
