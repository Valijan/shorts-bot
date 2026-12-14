"""Кампании берутся у того, кто нарезал клип (uid в журнале), а не только у владельца."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B, config as cfg  # noqa: E402


def test_camps_all_merges_uploaders(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(B, "SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text(json.dumps({
        "camps:1": {"oneshot": {"name": "Oneshot", "tags": "#oneshotmlbb"}},
        "camps:2": {"smetana": {"name": "Smetanduck", "tags": "#SmetanaMlbb"},
                    "oneshot": {"name": "чужая копия", "tags": "#x"}}}))
    (tmp_path / "publog.jsonl").write_text(
        json.dumps({"plat": "yt", "ok": True, "uid": 2}) + "\n" + json.dumps({"plat": "yt", "ok": True}) + "\n"
        + "не json\n")
    assert B.pub_uids() == {2}
    camps = B.camps_all(1)
    assert set(camps) == {"oneshot", "smetana"}
    assert camps["oneshot"]["name"] == "Oneshot"   # одинаковый id — у владельца приоритет
