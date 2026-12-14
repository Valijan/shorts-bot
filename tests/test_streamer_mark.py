"""Свой ник не может быть ником стримера из кампаний."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "1:x")


def test_streamer_mark(tmp_path, monkeypatch):
    import app.bot as B
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"7": {"mark": "Smetanduck"}, "8": {"mark": "@fragmentclips"},
                             "camps:7": {"s": {"name": "Smetanduck", "label": "TWITCH: Smetanduck"}},
                             "camps:8": {"s": {"name": "Smetanduck", "label": "TWITCH: Smetanduck"}}}))
    monkeypatch.setattr(B, "SETTINGS_FILE", f)
    assert B.streamer_of("Smetanduck", 7) == "Smetanduck"
    assert B.streamer_of("@fragmentclips", 7) == ""
    B._migrate_streamer_mark()
    d = json.loads(f.read_text())
    assert d["7"]["mark"] == "" and d["8"]["mark"] == "@fragmentclips"
