"""Трек эдита не повторяется чаще раза в 10 роликов, если есть другие."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import outro  # noqa: E402


def test_fresh_first(tmp_path, monkeypatch):
    monkeypatch.setattr(outro, "USED", tmp_path / "used.json")
    for n in ("a.mp3", "b.mp3"):
        outro.remember(Path(n))
    for _ in range(20):
        assert outro.by_freshness(["a.mp3", "b.mp3", "c.mp3"])[0] == "c.mp3"
    assert outro.by_freshness(["a.mp3", "b.mp3"])[0] == "a.mp3"   # оба звучали — давний первым


def test_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(outro, "USED", tmp_path / "used.json")
    names = [f"{i}.mp3" for i in range(12)]
    seq = []
    for _ in range(12):
        n = outro.by_freshness(list(names))[0]
        outro.remember(Path(n))
        seq.append(n)
    assert len(set(seq[-10:])) == 10
