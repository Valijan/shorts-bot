"""Выкладка волнами: слоты 12:00/12:20…, тишина между волнами, сгоревшая волна, лимит, пауза, перезапуск."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pubsched, ui  # noqa: E402

TZ = timezone(timedelta(hours=5))
T = [(12, 0), (19, 0)]


def at(h, m=0, day=19):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)


def test_parse_times():
    assert pubsched.parse_times("1200-1900") == T
    assert pubsched.parse_times("19:00, 12:00") == T
    assert pubsched.parse_times("мусор") == T
    assert pubsched.enc_times([(10, 0), (15, 30)]) == "1000-1530"


def test_wave_slots_and_quiet_between():
    st = {}
    assert pubsched.due(at(11, 59), st, T, 5, 20) is None          # до волны — тишина
    k = pubsched.due(at(12, 0), st, T, 5, 20)
    assert k == "2026-12-19 12:00"
    st = pubsched.after_send(st, k, at(12, 0).timestamp())
    assert pubsched.due(at(12, 10), st, T, 5, 20) is None          # второй — не раньше 12:20
    for i in range(1, 5):
        t = at(12) + timedelta(minutes=20 * i)
        k = pubsched.due(t, st, T, 5, 20)
        assert k, i
        st = pubsched.after_send(st, k, t.timestamp())
    assert st["sent"] == 5
    assert pubsched.due(at(14, 0), st, T, 5, 20) is None           # волна выбрана — ждём 19:00
    assert pubsched.due(at(19, 0), st, T, 5, 20) == "2026-12-19 19:00"


def test_missed_wave_not_dumped():
    # ПК был выключен в 12:00–15:00: в 15:00 окно волны уже закрыто — ничего не выходит до 19:00
    assert pubsched.due(at(15, 0), {}, T, 5, 20) is None
    # включили в 12:50 — волна ещё идёт: ролики выходят по одному, не все разом
    st = {}
    k = pubsched.due(at(12, 50), st, T, 5, 20)
    st = pubsched.after_send(st, k, at(12, 50).timestamp())
    assert pubsched.due(at(12, 51), st, T, 5, 20) is None
    assert pubsched.due(at(13, 0), st, T, 5, 20)


def test_give_back_frees_slot():
    st = pubsched.after_send({}, "2026-12-19 12:00", at(12, 0).timestamp())
    st = pubsched.give_back(st)
    assert st["sent"] == 0 and pubsched.due(at(12, 1), st, T, 5, 20)


def test_upcoming_plan():
    got = pubsched.upcoming(at(11, 0), {}, T, 5, 20, 7)
    assert [t.strftime("%H:%M") for t in got] == ["12:00", "12:20", "12:40", "13:00", "13:20", "19:00", "19:20"]
    got = pubsched.upcoming(at(22, 0), {}, T, 5, 20, 2)
    assert got[0].day == 20 and got[0].hour == 12


def test_campaign_first_and_stable():
    metas = {"a": {}, "b": {"camp": "oneshot"}, "c": {"series": "s", "part": 1}, "d": {"series": "s", "part": 2}}
    got = [x[0] for x in pubsched.order([["a", 1], ["b", 1], ["c", 1], ["d", 1]], lambda c: metas[c])]
    assert got == ["b", "a", "c", "d"]


def _setup(tmp_path, monkeypatch, q, chans, limits=None, settings=None, now=None):
    store = {}
    monkeypatch.setattr(ui, "_q", lambda: list(store.get("q", q)))
    monkeypatch.setattr(ui, "_q_save", lambda v: store.__setitem__("q", list(v)))
    monkeypatch.setattr(ui, "SCHED_NEXT", tmp_path / "next.json")
    monkeypatch.setattr(ui, "_meta", lambda c: {})
    monkeypatch.setattr(ui, "now_local", lambda: now or at(12, 0))
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: (limits or {}).get(ch, 0))
    put = []

    class Q:
        _queue = []

        async def put(self, x):
            put.append(x)
    g = {"sched": "waves", **(settings or {})}
    for c in chans:
        (tmp_path / f"{c}.mp4").write_bytes(b"x")
        os.utime(tmp_path / f"{c}.mp4", (1, 1))   # одного возраста: порядок — как в очереди
    monkeypatch.setattr(ui, "BROKEN", tmp_path / "broken.json")
    ui.B = SimpleNamespace(get_global=lambda: g, OUTBOX=tmp_path, YTQ=Q(), yt_chan=lambda c: chans[c],
                           CHAN_ICON={"game": "🎮 игры", "kino": "🎥 кино"})
    ui.PUBLISHING["cid"] = None
    return store, put


def test_dispatch_both_channels_same_wave(tmp_path, monkeypatch):
    chans = {"g1": "game", "g2": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["g2", 1], ["k1", 1]], chans)
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["g1", "k1"]     # оба канала в одно время
    asyncio.run(ui._dispatch())
    assert len(put) == 2                          # второй игровой — в 12:20


def test_limit_on_one_channel_does_not_stop_other(tmp_path, monkeypatch):
    import time
    chans = {"g1": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["k1", 1]], chans, limits={"game": time.time() + 5 * 3600})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["k1"]
    assert [c for c, _ in store["q"]] == ["g1"]


def test_restart_keeps_wave_count(tmp_path, monkeypatch):
    chans = {"g1": "game"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1]], chans, now=at(13, 5))
    ui.store.write_json(ui.SCHED_NEXT, {"game": {"wave": "2026-12-19 12:00", "sent": 5, "last": at(13, 0).timestamp()}})
    asyncio.run(ui._dispatch())
    assert put == []                               # пять уже вышли до перезапуска


def test_old_state_format_ignored(tmp_path, monkeypatch):
    chans = {"g1": "game"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1]], chans)
    ui.store.write_json(ui.SCHED_NEXT, {"game": 1234567.0})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["g1"]


def test_paused_channel(tmp_path, monkeypatch):
    chans = {"g1": "game", "k1": "kino"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1], ["k1", 1]], chans, settings={"pause_game": "on"})
    asyncio.run(ui._dispatch())
    assert [c for c, _ in put] == ["k1"]


def test_between_waves_nothing(tmp_path, monkeypatch):
    chans = {"g1": "game"}
    store, put = _setup(tmp_path, monkeypatch, [["g1", 1]], chans, now=at(16, 0))
    asyncio.run(ui._dispatch())
    assert put == []
