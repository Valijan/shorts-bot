"""Тесты 🧪 тест-нарезки: распознавание «тест», ожидание /test, очистка настроек, замер громкости, отчёт.
Запуск: python -m pytest tests"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import guest, testrun  # noqa: E402


@pytest.mark.parametrize("text,ok", [
    ("тест", True), ("Тест mlbb", True), ("фильм тест 2", True), ("test", True), ("TEST 1:20-2:05", True),
    ("тестостерон", False), ("contest", False), ("протест", False), ("фильм 3", False), ("", False),
])
def test_wants_test(text, ok):
    assert testrun.wants_test(text) is ok


def test_preset_from_args():
    assert testrun.preset_from_args("mlbb") == "mlbb"
    assert testrun.preset_from_args("ПАБГ") == "pubg"
    assert testrun.preset_from_args("фильм") == "movie"
    assert testrun.preset_from_args("авто") == "auto"
    assert testrun.preset_from_args("") is None


def test_arm_take_once_and_expiry():
    testrun.arm(1, "movie", now=100.0)
    assert testrun.take(1, now=110.0) == {"content": "movie", "content_lock": 1, "test": 1}
    assert testrun.take(1, now=111.0) is None          # одна проба — одно видео
    testrun.arm(2, "auto", now=0.0)
    assert testrun.take(2, now=testrun.PENDING_TTL + 1) is None   # устарело — режется как обычно
    testrun.arm(3, "pubg")
    assert testrun.disarm(3) and testrun.take(3) is None


def test_sanitize_strips_publishing_and_campaigns():
    st = {"camp_id": "x", "camp_label": "Twitch: oneshot", "camp_tags": "#oneshot", "camp_min": 30,
          "camp_req": {"nick": "oneshot"}, "_camps": {"x": {}}, "confirm": "on", "pick": "top", "clips": 5,
          "music": "on", "subs": "ru"}
    out = testrun.sanitize(st)
    assert out["_test"] is True and out["_camps"] == {} and not out["camp_id"] and not out["camp_label"]
    assert out["camp_min"] == 0 and out["confirm"] == "off" and out["pick"] == "best" and out["clips"] == 1
    assert out["music"] == "on" and out["subs"] == "ru"   # то, что меняет сам монтаж, остаётся как у тебя
    assert testrun.sanitize({"clips": 3}, clips_given=True)["clips"] == 3
    assert testrun.sanitize({"clips": 0}, clips_given=True)["clips"] == 1   # «все клипы» в пробе — нет


def test_guest_can_use_test():
    assert guest.message_verdict("/test mlbb", False, False, False) == "pass"
    assert guest.callback_allowed("test:movie")
    assert guest.callback_allowed("test:off")


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")


def _tone(path: Path, parts):
    """parts: [(секунды, амплитуда)] — синус 440 Гц кусками разной громкости."""
    vol = "+".join(f"between(t,{sum(p[0] for p in parts[:i])},{sum(p[0] for p in parts[:i + 1])})*{a}"
                   for i, (_, a) in enumerate(parts))
    dur = sum(p[0] for p in parts)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=f=440:d={dur}:sample_rate=48000",
                    "-af", f"volume='{vol}':eval=frame", "-c:a", "aac", "-b:a", "192k", str(path)], check=True)


@needs_ffmpeg
def test_measure_speech_vs_music_vs_edit(tmp_path):
    f = tmp_path / "clip.m4a"
    # 0–2 «речь» громко, 2–4 «музыка» в 10 раз тише (−20 dB), 4–6 речь, 6–8 эдит громче музыки
    _tone(f, [(2, 0.5), (2, 0.05), (2, 0.5), (2, 0.25)])
    m = testrun.measure(f, [(0.0, 2.0), (4.0, 6.0)], body_end=6.0)
    assert m["audio"] and abs(m["dur"] - 8.0) < 0.2
    assert abs((m["speech_db"] - m["pause_db"]) - 20) < 2.5, m   # музыка на ~20 dB тише речи
    assert abs((m["edit_db"] - m["pause_db"]) - 14) < 2.5, m
    assert m["pause_s"] > 1.0 and m["edit_s"] > 1.5


@needs_ffmpeg
def test_measure_without_speech(tmp_path):
    f = tmp_path / "clip.m4a"
    _tone(f, [(3, 0.3)])
    m = testrun.measure(f, [])
    assert m["speech_db"] is None and m["pause_db"] is not None and m["edit_db"] is None


def test_report_text_fields():
    r = {"index": 1, "total": 1, "dur": 52.4, "start": 61.0, "end": 113.0,
         "spans": [(61.0, 75.0), (3600 + 12.0, 3600 + 40.0)],
         "applied": {"subs": 14, "subs_lang": "ru", "music": "к фильму, настроение «drama»", "hero": 6.2,
                     "cut_pauses": 2.5}}
    m = {"audio": True, "dur": 52.4, "speech_db": -18.0, "pause_db": -31.0, "edit_db": -16.0, "edit_s": 6.0}
    t = testrun.report_text(r, m, "movie", elapsed=95, loud=-14.2)
    for part in ("52.4 с", "1:01–1:15", "1:00:12–1:00:40", "14 строк", "музыка тише речи на 13 dB",
                 "Эдит про героя в конце: да, 6.2 с", "−14.2 LUFS".replace("−", "-"), "1:35", "Никуда не выложено"):
        assert part in t, (part, t)


def test_report_flags_loud_music_and_missing_edit():
    r = {"index": 1, "total": 2, "dur": 30, "start": 0, "end": 30, "applied": {"subs": 0, "hero": 0.0}}
    t = testrun.report_text(r, {"audio": True, "speech_db": -30.0, "pause_db": -20.0}, "mlbb")
    assert "⚠️ в паузах громче" in t and "Субтитры: нет" in t and "не вышел" in t and "Музыка: нет" in t
    t2 = testrun.report_text(r, {"audio": True, "speech_db": -12.0, "pause_db": -40.0}, "movie")
    assert "фон тише речи на 28 dB" in t2 and "музыка тише" not in t2   # без музыки не пишем «музыка»
