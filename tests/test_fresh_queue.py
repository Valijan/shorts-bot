"""Очередь: свежие вперёд, срок годности, чистка завала (openspec fresh-first-queue)."""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pubsched, ui  # noqa: E402


def test_fresh_first_campaign_and_series():
    metas = {"old": {}, "new": {}, "camp": {"camp": "oneshot"},
             "s1": {"series": "s", "part": 1}, "s2": {"series": "s", "part": 2}}
    made = {"old": 100, "new": 500, "camp": 50, "s1": 300, "s2": 900}
    items = [[c, 1] for c in ("old", "s2", "new", "camp", "s1")]
    got = [x[0] for x in pubsched.order(items, lambda c: metas[c], lambda c: made[c])]
    assert got == ["camp", "new", "s1", "s2", "old"]   # серия — по самой ранней части и по порядку


def _setup(monkeypatch, tmp_path, ages: dict, chan=lambda c: "game", busy=()):
    q = {"v": [[c, 1] for c in ages]}
    now = time.time()
    monkeypatch.setattr(ui, "_q", lambda: list(q["v"]))
    monkeypatch.setattr(ui, "_q_save", lambda v: q.__setitem__("v", list(v)))
    monkeypatch.setattr(ui, "_meta", lambda c: {"made": now - ages[c] * 86400})
    monkeypatch.setattr(ui, "EXPIRED", tmp_path / "exp.json")
    outbox = tmp_path / "out"
    outbox.mkdir()
    monkeypatch.setattr(ui, "B", SimpleNamespace(
        OUTBOX=outbox, CHAN_ICON={"game": "🎮 Игры", "kino": "🎥 Кино"}, yt_chan=chan,
        YTQ=SimpleNamespace(_queue=[(b, 1) for b in busy]), get_global=lambda: {}))
    monkeypatch.setattr(ui, "PUBLISHING", {"cid": None})
    return q


def test_expire_old_keeps_fresh_and_busy(monkeypatch, tmp_path):
    q = _setup(monkeypatch, tmp_path, {"a": 8, "b": 1, "c": 9}, busy=("c",))
    assert ui.expire_old() == 1
    assert [x[0] for x in q["v"]] == ["b", "c"]
    assert ui.store.read_json(ui.EXPIRED, {})["n"] == 1


def test_keep_fresh_per_channel(monkeypatch, tmp_path):
    ages = {f"g{i}": i for i in range(5)} | {f"k{i}": i for i in range(3)}
    q = _setup(monkeypatch, tmp_path, ages, chan=lambda c: "game" if c[0] == "g" else "kino")
    assert ui.keep_fresh(2) == 4
    assert sorted(x[0] for x in q["v"]) == ["g0", "g1", "k0", "k1"]


def test_cutoff_only_new(monkeypatch, tmp_path):
    q = _setup(monkeypatch, tmp_path, {"a": 0, "b": 0})
    cut = ui.since_ts()
    made = {"a": cut - 3 * 86400, "b": cut + 10 * 3600}   # 18.12 и 21.12 10:00
    monkeypatch.setattr(ui, "_meta", lambda c: {"made": made[c]})
    assert ui.expire_old(now=cut + 86400) == 1
    assert [x[0] for x in q["v"]] == ["b"]
