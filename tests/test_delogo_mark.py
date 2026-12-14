"""Чужой логотип находится только в углу и только неподвижный; ник не того стримера не ставится."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import delogo, pipeline  # noqa: E402


def _frames(logo: bool, n=30, w=320, h=180, seed=1):
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        f = rng.integers(0, 255, (h, w), dtype=np.uint8)   # каждая сцена своя
        f = np.repeat(np.repeat(f[::8, ::8], 8, 0), 8, 1)[:h, :w].copy()
        if logo:
            f[8:30, 260:310] = 30
            f[12:26, 266:304] = 240   # белая надпись на тёмной плашке — неподвижна
        out.append(f)
    return out


def test_logo_found_in_corner():
    boxes = delogo.find_boxes(_frames(True), 180)
    assert boxes and boxes[0][0] > 0.75 and boxes[0][1] < 0.1


def test_no_logo_no_boxes():
    assert delogo.find_boxes(_frames(False), 180) == []


def test_static_scene_skipped():
    f = _frames(False, 1)[0]
    assert delogo.find_boxes([f] * 30, 180) == []   # одна и та же картинка — логотип не отличить


def test_vf():
    assert delogo.vf([(10, 5, 40, 20)]) == "delogo=x=10:y=5:w=40:h=20,"
    assert delogo.vf(None) == ""


CAMPS = {"one": {"name": "Oneshot", "label": "TWITCH: Oneshotmlbb", "tags": "#oneshotmlbb"},
         "sme": {"name": "Smetanduck", "label": "Twitch — Smetanduck", "tags": "#SmetanaMlbb"}}


def test_unknown_source_with_two_streamers_no_nick():
    st = {"content": "mlbb", "content_lock": 1, "_camps": CAMPS, "camp_id": "sme",
          "camp_label": "Twitch — Smetanduck", "camp_tags": "#SmetanaMlbb"}
    out = pipeline._with_detected(st, {"content": "mlbb"})
    assert not out.get("camp_label") and not out.get("camp_id")


def test_known_source_gets_its_streamer():
    st = {"content": "mlbb", "content_lock": 1, "_camps": CAMPS, "camp_id": "sme", "camp_label": "Twitch — Smetanduck"}
    out = pipeline._with_detected(st, {"content": "mlbb", "src_owner": "Oneshot_MLBB"})
    assert out["camp_id"] == "one" and "Oneshot" in out["camp_label"]
