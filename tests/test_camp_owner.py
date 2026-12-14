"""Кампании берутся у того, кто нарезал клип, а не только у владельца."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B  # noqa: E402


def test_camps_of_all_users(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(B, "GUESTS", {3})
    (tmp_path / "settings.json").write_text(json.dumps({
        "camps:1": {"oneshot": {"name": "Oneshot", "tags": "#oneshotmlbb"}},
        "camps:2": {"smetana": {"name": "Smetanduck", "tags": "#SmetanaMlbb"},
                    "oneshot": {"name": "чужая копия", "tags": "#x"}},
        "camps:3": {"guest": {"name": "гость", "tags": "#g"}},
        "2": {"clips": 3}}))
    assert B.camp_uids() == {1, 2}
    assert [(u, c) for u, c, _ in B.camps_by_user(1)] == [(1, "oneshot"), (2, "smetana")]
    camps = B.camps_all(1)
    assert set(camps) == {"oneshot", "smetana"}
    assert camps["oneshot"]["name"] == "Oneshot"   # одинаковый id — у владельца приоритет
