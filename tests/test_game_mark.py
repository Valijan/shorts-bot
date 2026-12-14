"""Знак кино-канала не попадает на стримы; стример узнаётся по нику на экране."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pipeline, subs  # noqa: E402

CAMPS = {"oneshot": {"name": "Oneshot", "label": "TWITCH: Oneshotmlbb", "req": {"nick": "oneshotmlbb"}},
         "smetanduck": {"name": "Smetanduck", "label": "TWITCH: Smetanduck", "req": {"nick": "Smetanduck"}}}


def test_screen_nick_picks_streamer():
    st = {"content": "mlbb", "content_lock": 1, "_camps": CAMPS, "camp_id": "smetanduck"}
    out = pipeline._with_detected(st, {"content": "mlbb", "screen_nick": "smetanduck"})
    assert out["camp_id"] == "smetanduck" and out["camp_label"] == "TWITCH: Smetanduck"


def test_kino_mark_not_on_stream(tmp_path):
    segs = [{"s": 0, "e": 3, "t": "раз", "words": [{"s": 0, "e": 3, "w": "раз"}]}]
    st = pipeline.style_of({"mark": "kino ChronogateTV"}, None)
    subs.build_ass(tmp_path / "a.ass", segs, 0, 3, "", True, style={**st, "_guest": True})
    assert "Chronogate" not in (tmp_path / "a.ass").read_text(encoding="utf-8")


def test_recut_forced_streamer_and_none():
    st = {"content": "mlbb", "content_lock": 1, "_camps": CAMPS, "camp_force": "smetanduck"}
    out = pipeline._with_detected(st, {"content": "mlbb", "src_title": "Oneshot стрим"})
    assert out["camp_id"] == "smetanduck"          # владелец сказал — так и есть, даже если в названии другой
    out = pipeline._with_detected({**st, "camp_force": "-", "camp_id": "oneshot", "camp_label": "x"},
                                  {"content": "mlbb", "src_title": "Oneshot стрим"})
    assert not out.get("camp_id") and not out.get("camp_label")


def test_recut_film_never_gets_campaign():
    st = {"content": "movie", "content_lock": 1, "_camps": CAMPS, "camp_force": "smetanduck",
          "camp_label": "TWITCH: Smetanduck", "camp_id": "smetanduck"}
    out = pipeline._with_detected(st, {"content": "movie"})
    assert not out.get("camp_label")
