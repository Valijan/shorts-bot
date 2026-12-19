"""Установщик для Windows ставит только коммит main, у которого прошли проверки."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import selfupdate  # noqa: E402

spec = importlib.util.spec_from_file_location("win_setup", ROOT / "windows" / "setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)

CASES = [[], [{"status": "completed", "conclusion": "skipped"}],
         [{"status": "completed", "conclusion": "success"}],
         [{"status": "in_progress", "conclusion": None}],
         [{"status": "completed", "conclusion": "success"}, {"status": "completed", "conclusion": "failure"}],
         [{"status": "completed", "conclusion": "success"}, {"status": "completed", "conclusion": "neutral"}]]


def test_same_rule_as_selfupdate():
    for runs in CASES:
        assert setup.is_green(runs) == selfupdate.is_green(runs), runs


def test_picks_previous_green(monkeypatch):
    runs = {"a1": [{"status": "in_progress", "conclusion": None}],
            "b2": [{"status": "completed", "conclusion": "success"}]}

    def api(url):
        if "/check-runs" in url:
            return {"check_runs": runs[url.split("/commits/")[1].split("/")[0]]}
        return [{"sha": "a1"}, {"sha": "b2"}]
    monkeypatch.setattr(setup, "_api", api)
    assert setup.green_sha() == "b2"


def test_stops_without_green_or_network(monkeypatch):
    monkeypatch.setattr(setup, "_api", lambda url: {"check_runs": []} if "/check-runs" in url else [{"sha": "a1"}])
    with pytest.raises(RuntimeError, match="непроверенный"):
        setup.green_sha()

    def down(url):
        raise OSError("нет сети")
    monkeypatch.setattr(setup, "_api", down)
    with pytest.raises(RuntimeError, match="не удалось проверить"):
        setup.green_sha()
