"""Равномерная выкладка: промежутки, сдвиг каналов, лимит одного канала, перезапуск, приоритет."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pubsched, ui  # noqa: E402

H = 3600


def test_interval_10_per_day():
    assert abs(pubsched.interval(10) - 2.4 * H) < 1
    assert pubsched.interval(10, quiet=True, hour=3) == 2 * pubsched.interval(10)
    assert pubsched.interval(10, quiet=True, hour=12) == pubsched.interval(10)


def test_channels_offset_by_half():
    t = pubsched.first_slot("kino", 1000.0, {"game": 1000.0}, 10)
    assert abs(t - (1000 + 1.2 * H)) < 1
    assert pubsched.first_slot("game", 1000.0, {}, 10) == 1000.0


def test_campaign_first_and_stable():
    metas = {"a": {}, "b": {"camp": "oneshot"}, "c": {"series": "s", "part": 1}, "d": {"series": "s", "part": 2}}
    got = [x[0] for x in pubsched.order([["a", 1], ["b", 1], ["c", 1], ["d", 1]], lambda c: metas[c])]
    assert got == ["b", "a", "c", "d"]


def test_due_rules():
    assert pubsched.due("game", 100, {"game": 50}, False, 0, False)
    assert not pubsched.due("game", 100, {"game": 150}, False, 0, False)
    assert not pubsched.due("game", 100, {"game": 50}, True, 0, False)      # пауза
    assert not pubsched.due("game", 100, {"game": 50}, False, 200, False)   # лимит
    assert not pubsched.due("game", 100, {"game": 50}, False, 0, True)      # канал публикуется


def _setup(tmp_path, monkeypatch, q, chans, limits=None, settings=None):
    store = {}
    monkeypatch.setattr(ui, "_q", lambda: list(store.get("q", q)))
    monkeypatch.setattr(ui, "_q_save", lambda v: store.__setitem__("q", list(v)))
    monkeypatch.setattr(ui, "SCHED_NEXT", tmp_path / "next.json")
    monkeypatch.setattr(ui, "_meta", lambda c: {})
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: (limits or {}).get(ch, 0))
    put = []

    class Q:
        _queue = []

        async def put(self, x):
            put.append(x)
    g = {"sched": "even", **(settings or {})}
    ui.B = SimpleNamespace(get_global=lambda: g, YTQ=Q(), yt_chan=lambda c: chans[c],
                           CHAN_ICON={"game": "🎮 игры", "kino": "🎥 кино"})
    ui.PUBLISHING["cid"] = None
    return store, put


def test_dispatch_one_per_channel_and_spacing(tmp_path, monkeypatch):
    chans = {"g1": "game", "g2": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["g2", 1], ["k1", 1]], chans)
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["g1"]          # кино сдвинуто на полпромежутка
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["g1"]          # второй игровой — не раньше чем через 2 ч 24 мин
    nxt = ui._next_load()
    assert nxt["kino"] - nxt["game"] < 0 and abs(nxt["game"] - nxt["kino"] - 1.2 * H) < 5


def test_limit_on_one_channel_does_not_stop_other(tmp_path, monkeypatch):
    import time
    chans = {"g1": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["k1", 1]], chans, limits={"game": time.time() + 5 * H})
    ui.store.write_json(ui.SCHED_NEXT, {"game": 0, "kino": 0})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["k1"]
    assert [c for c, _ in store["q"]] == ["g1"]   # игровой ждёт снятия лимита, не потерян


def test_restart_keeps_schedule(tmp_path, monkeypatch):
    import time
    chans = {"g1": "game"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1]], chans)
    ui.store.write_json(ui.SCHED_NEXT, {"game": time.time() + H})   # сохранено до перезапуска
    asyncio.run(ui._dispatch())
    assert put == [] and [c for c, _ in ui._q()] == ["g1"]


def test_paused_channel(tmp_path, monkeypatch):
    chans = {"g1": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["k1", 1]], chans, settings={"pause_game": "on"})
    ui.store.write_json(ui.SCHED_NEXT, {"game": 0, "kino": 0})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["k1"]


def test_stale_schedule_does_not_fire_both(tmp_path, monkeypatch):
    import time
    chans = {"g1": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["k1", 1]], chans)
    ui.store.write_json(ui.SCHED_NEXT, {"game": time.time() - 10 * H, "kino": time.time() - 10 * H})
    asyncio.run(ui._dispatch())
    assert len(put) == 1


def test_normal_tick_lag_keeps_offset(tmp_path, monkeypatch):
    import time
    now = time.time()
    chans = {"g1": "game"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1]], chans)
    ui.store.write_json(ui.SCHED_NEXT, {"game": now - 50, "kino": now + 1.2 * H - 50})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["g1"]   # опоздание на минуту — не повод сдвигать слот
