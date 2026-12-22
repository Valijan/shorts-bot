"""Подпись стримера ставится по тому, чей это стрим, — в любой игре и при любом числе вызовов правила."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B, pipeline  # noqa: E402

CAMPS = {"one": {"label": "TWITCH: Oneshotmlbb", "tags": "#oneshotmlbb #ваншотмлбб", "min_len": 15,
                 "req": {"nick": "oneshotmlbb"}},
         "sme": {"label": "Twitch — Smetanduck", "tags": "#SmetanaMlbb", "req": {"nick": "smetanduck"}}}


def _st(active="", **k):
    c = CAMPS.get(active, {})
    return {"content": "mlbb", "_camps": CAMPS, "camp_id": active, "camp_label": c.get("label", ""),
            "camp_tags": c.get("tags", ""), "mark": "", "mark_kino": "", **k}


def _passes(st, A, n=3):
    """Настройки после каждого из n вызовов подряд: монтаж и описание видят разные."""
    for _ in range(n):
        st = pipeline._with_detected(st, A)
        yield st


@pytest.mark.parametrize("game", ["mlbb", "pubg", "game"])
@pytest.mark.parametrize("active", ["one", "sme", ""])
def test_live_clip_keeps_its_streamer_in_any_game(game, active):
    for st in _passes(_st(active, _src_name="🔴 Эфир Twitch oneshotmlbb"), {"content": game}):
        assert st["camp_id"] == "one" and st["camp_min"] == 15
        assert pipeline.expected_label(st) == "TWITCH: Oneshotmlbb"
        exp = B.qa_expect(st, CAMPS)
        assert exp["label"] == "TWITCH: Oneshotmlbb" and exp["tags"] == CAMPS["one"]["tags"]


@pytest.mark.parametrize("camps", [CAMPS, {"one": CAMPS["one"]}, {}])
def test_unknown_author_of_other_game_gets_own_channel(camps):
    for st in _passes(_st("one", _camps=camps), {"content": "game"}):
        assert not st["camp_id"] and not st["camp_label"] and not st["camp_tags"]
        assert "FRAGMENT" in pipeline.expected_label({**st, "mark": "@FRAGMENTClips"})


def test_strangers_stream_of_other_game_gets_own_channel():
    for st in _passes(_st("one"), {"content": "game", "src_owner": "Someone", "src_title": "Dota 2 ranked"}):
        assert not st["camp_id"] and not st["camp_label"]


def test_film_never_gets_streamer():
    for st in _passes(_st("one", _src_name="🔴 Эфир Twitch oneshotmlbb"), {"content": "movie"}):
        assert not st["camp_id"] and not st["camp_label"] and not st["camp_tags"]


def test_recut_choice_works_in_other_game():
    for st in _passes(_st("one", camp_force="sme"), {"content": "game"}):
        assert st["camp_id"] == "sme"
    for st in _passes(_st("one", camp_force="-", _src_name="oneshotmlbb"), {"content": "game"}):
        assert not st["camp_id"]


@pytest.mark.parametrize("name,asked", [("", 1), ("One shot ace", 1), ("Эфир Twitch oneshotmlbb", 0)])
def test_nick_on_screen_is_read_in_other_game(monkeypatch, tmp_path, name, asked):
    """Dota 2 без ника в названии: стример берётся с картинки; ник уже известен — ИИ не спрашиваем."""
    calls = []
    monkeypatch.setattr(pipeline.cfg, "LLM_ON", False)
    monkeypatch.setattr(pipeline.media, "probe", lambda s: {"duration": 60.0, "audio": False, "w": 1280, "h": 720})
    monkeypatch.setattr(pipeline.media, "scan_video", lambda *a: (np.random.rand(60), []))
    monkeypatch.setattr(pipeline.ai, "streamer_on_screen", lambda s, d, nicks: calls.append(nicks) or "oneshotmlbb")
    st = _st("sme", content="game", content_lock=1, **{"_src_file" if name == "One shot ace" else "_src_name": name})
    A = pipeline._analyze(tmp_path / "v.mp4", st, lambda t: None)
    assert len(calls) == asked
    assert pipeline._with_detected(st, A)["camp_id"] == "one"


@pytest.mark.parametrize("title", ["One shot one kill CS2", "Counter-Strike: one-shot AWP ace"])
def test_common_words_in_title_are_not_the_nick(title):
    """«One shot» в названии чужого шутера — не ник Oneshot; полный ник в названии — он."""
    for active in ("one", ""):
        for st in _passes(_st(active), {"content": "game", "src_owner": "RandomGuy", "src_title": title}):
            assert not st["camp_id"] and not st["camp_label"]
    for st in _passes(_st(), {"content": "game", "src_title": "Dota 2 со стрима Oneshot_MLBB"}):
        assert st["camp_id"] == "one"
    for st in _passes(_st(), {"content": "mlbb", "src_title": "ONESHOT тащит катку"}):   # в MLBB как раньше
        assert st["camp_id"] == "one"
