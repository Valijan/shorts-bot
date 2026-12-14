"""Запикивание мата «только игры и стримы»: фильмы без писка, игры и стримы — с ним."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pipeline  # noqa: E402


def _st(content, censor="games"):
    return pipeline._with_detected({"content": content, "censor": censor, "subs": "orig"}, {"content": content})


def test_games_mode():
    assert _st("movie")["censor"] == "off"
    assert _st("mlbb")["censor"] == "on"
    assert _st("talk")["censor"] == "on"   # стрим без игры — тоже канал FRAGMENT
    assert pipeline.style_of(_st("mlbb"))["censor"] is True
    assert pipeline.style_of(_st("movie"))["censor"] is False


def test_explicit_modes_untouched():
    assert _st("movie", "on")["censor"] == "on"
    assert _st("mlbb", "off")["censor"] == "off"


def test_migration_once(tmp_path, monkeypatch):
    import json
    from app import bot as B
    monkeypatch.setattr(B, "SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text(json.dumps({"1": {"censor": "off"}, "2": {"censor": "on"}, "3": {}}))
    B._migrate_censor()
    d = json.loads((tmp_path / "settings.json").read_text())
    assert d["1"]["censor"] == d["2"]["censor"] == d["3"]["censor"] == "games"
    assert "censor_games_v1" not in B.get_settings(1)
    B.set_setting(1, "censor", "off")   # потом выключил сам — повторно не включаем
    B._migrate_censor()
    assert B.get_settings(1)["censor"] == "off"
