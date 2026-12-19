"""Определение типа: другие игры по названию, вертикальные видео, кампании только для MLBB/PUBG, название фильма."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, pipeline  # noqa: E402


def test_title_guess_games():
    assert ai.title_guess("GTA 6 стрим, ограбление") == "game"
    assert ai.title_guess("Free Fire 1 vs 4") == "game"
    assert ai.title_guess("Standoff 2 клатч") == "game"
    assert ai.title_guess("лучшее", "honor of kings ranked.mp4") == "game"
    assert ai.title_guess("Mobile Legends ранг") == "mlbb"
    assert ai.title_guess("Сибирь (2018) фильм") == "movie"
    assert ai.title_guess("Minecraft выживание") == ""
    assert ai.game_name("гта рп") == "GTA"


def test_detect_without_llm(monkeypatch):
    monkeypatch.setattr(ai.cfg, "LLM_ON", False)
    d = ai.detect("x.mp4", 100, "GTA V RP")
    assert d["content"] == "game" and d["game"] == "GTA"
    assert ai.detect("x.mp4", 100, "непонятно")["content"] == "auto"


def test_other_game_style_and_no_campaign():
    A = {"content": "game", "info": {"w": 1920, "h": 1080}}
    st = pipeline._with_detected({"content": "auto", "camp_label": "TWITCH: oneshotmlbb", "camp_id": "c"}, A)
    assert st["content"] == "game" and st["mode"] == "game" and not st["camp_id"]


def test_vertical_source_no_game_layout():
    A = {"content": "mlbb", "info": {"w": 1080, "h": 1920}}
    st = pipeline._with_detected({"content": "auto"}, A)
    assert st["content"] == "mlbb" and st["mode"] == "auto"


def test_film_name_only_when_confident():
    assert pipeline.film_name({"film_guess": "Брат", "film_conf": 0.9}) == "Брат"
    assert pipeline.film_name({"film_guess": "Брат", "film_conf": 0.5}) == ""
