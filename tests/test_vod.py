"""Прошедшие стримы: чьи записи режем и что не режем повторно."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B  # noqa: E402


def test_vod_logins_from_camps(monkeypatch):
    from app import earn
    monkeypatch.setattr(earn, "camp_req", lambda c: {})
    camps = {"o": {"label": "TWITCH: Oneshotmlbb"}, "s": {"label": "Twitch — Smetanduck"},
             "y": {"label": "YouTube: @someone"}}
    monkeypatch.setattr(B.cfg, "ALLOWED_USERS", {1})
    monkeypatch.setattr(B, "get_camps", lambda uid: camps)
    monkeypatch.setattr(B, "get_global", lambda: {"auto_list": ["Oneshotmlbb", "buster"]})
    assert B.vod_logins() == ["oneshotmlbb", "smetanduck", "buster"]


def test_vod_new_once(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "VOD_DONE", tmp_path / "vod.json")
    vods = {"a": {"id": "1", "live": False, "dur": 7200, "ago": 600},
            "b": {"id": "2", "live": True, "dur": 7200, "ago": 0},
            "c": {"id": "3", "live": False, "dur": 7200, "ago": 3 * 86400}}
    monkeypatch.setattr(B.night, "latest_vod", lambda login: vods[login])
    assert B.vod_new(["a", "b", "c"]) == {}   # впервые видим — только запоминаем
    vods["a"] = {"id": "9", "live": False, "dur": 7200, "ago": 60}
    assert list(B.vod_new(["a", "b", "c"])) == ["a"]
    B.vod_mark("a", "9")                      # разбор начался — отмечено
    assert B.vod_new(["a"]) == {}
