"""OpenSpec reference-editing, kino-pace: предел киноканала в сутки, запас очереди, итог недели."""
import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import pace, pubsched, ui
from test_publishing_recovery import box  # noqa: F401


@pytest.fixture
def kino(box, monkeypatch):  # noqa: F811
    """Оба канала; кино — клипы, чьё имя начинается с k. sent(cid) пишет выход в журнал."""
    b = ui.B
    chan = lambda c: "kino" if c[0] == "k" else "game"  # noqa: E731
    monkeypatch.setattr(ui, "B", SimpleNamespace(**{**vars(b), "yt_chan": chan, "meta_chan": lambda m: chan(m["title"]),
                                                    "CHAN_ICON": {"kino": "🎥 Кино", "game": "🎮 Игры"}}))
    box.log = lambda ts, **x: ui.PUBLOG.open("a", encoding="utf-8").write(
        json.dumps({"ts": ts, "plat": "yt", "ok": True, "title": "", "chan": "kino", **x}) + "\n")
    box.now = ui.now_local().timestamp()
    return box


def test_second_wave_waits_but_games_and_instagram_go(kino, monkeypatch):
    kino.log(kino.now - 60)
    kino.add("k1")
    kino.add("g1", {"camp": "oneshot"})
    kino.add("k2", {"only": ["ig"], "done": ["yt"]})
    monkeypatch.setattr(ui, "side_ready", lambda m, c="": True)
    asyncio.run(ui._dispatch())
    assert kino.put == ["k2", "g1"] and [x[0] for x in kino.q] == ["k1"]


def test_day_is_counted_from_the_log(kino):
    midnight = ui.now_local().replace(hour=0, minute=0).timestamp()
    kino.log(midnight - 5)                                  # вчера
    kino.log(kino.now - 50, ok=False)                       # сбой предел не тратит
    kino.log(kino.now - 40, plat="ig")
    kino.log(kino.now - 30, chan="game")
    assert ui.day_sent("kino") == 0 and ui.day_left("kino") == 1
    kino.log(kino.now - 20, chan="", title="Сцена | Брат #кино")   # старая запись без канала
    kino.log(kino.now - 10, chan="", title="Саваж #mlbb")
    assert ui.day_sent("kino") == 1 and ui.day_left("kino") == 0 and ui.day_left("game") is None


def test_unsure_publication_takes_the_day(kino):
    ui._log_pub("yt", "Клип", {"ok": False, "published": True}, chan="kino")
    ui.PUBLOG.write_text(ui.PUBLOG.read_text(encoding="utf-8").replace('"ts": ', '"ts0": 0, "ts": ')
                         .replace(str(json.loads(ui.PUBLOG.read_text(encoding="utf-8"))["ts"]), str(kino.now)), encoding="utf-8")
    assert ui.day_sent("kino") == 1
    kino.log(kino.now, title="Клип")   # владелец подтвердил, что вышел: это тот же клип
    assert ui.day_sent("kino") == 1


def test_no_cap_when_kino_does_not_go_to_youtube(kino):
    kino.glob["platforms_kino"] = ["ig"]
    assert ui.day_cap("kino") == 0 and ui.day_left("kino") is None


@pytest.mark.parametrize("cap,out", [(1, ["k1"]), ("2", ["k1", "k2"]), ("0", ["k1", "k2", "k3"]), ("мусор", ["k1"])])
def test_now_mode_obeys_the_cap(kino, cap, out):
    kino.glob.update(sched="now", kino_day=cap)
    for i, c in enumerate(("k1", "k2", "k3")):
        kino.add(c, {"made": kino.now - i * 60})   # свежие выходят первыми
    asyncio.run(ui._dispatch())
    assert kino.put == out


def test_now_mode_approved_clip_goes_to_the_queue(kino):
    kino.glob["sched"] = "now"
    kino.add("k1")
    kino.q.clear()
    asyncio.run(ui.pub_enqueue(kino.bot, "k1", 1, silent=True))
    assert not kino.put and [x[0] for x in kino.q] == ["k1"]


def test_publish_over_the_cap_only_by_hand(kino, monkeypatch):
    kino.log(kino.now)
    kino.add("k1", {"title": "k1", "qa_ok": True})
    kino.q.clear()
    calls = []
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: calls.append(1) or {"ok": False, "error": "x"})
    asyncio.run(ui._publish(kino.bot, "k1", 1))
    assert not calls and [x[0] for x in kino.q] == ["k1"]
    monkeypatch.setattr(ui, "FORCED", {"k1"})
    asyncio.run(ui._publish(kino.bot, "k1", 1))
    assert calls


def test_plan_and_stock_know_the_cap(kino):
    days = [t.day for t in ui.plan_times("kino", 3)]
    assert days == [days[0], days[0] + 1, days[0] + 2]
    kino.log(kino.now)
    assert ui.plan_times("kino", 1)[0].day == days[0] + 1
    assert pubsched.stock_days(7, pubsched.per_day([(12, 0), (19, 0)], 5, 1)) == 7
    assert pubsched.per_day([(12, 0), (19, 0)], 5) == 10


def test_capped_clips_live_longer(kino, monkeypatch):
    monkeypatch.setattr(ui, "STOPS", kino.dir / "stops")
    monkeypatch.setattr(ui, "EXPIRED", kino.dir / "exp")
    monkeypatch.setattr(ui, "since_ts", lambda: 0)
    monkeypatch.setattr(ui, "yt_stopped", lambda c: "")
    old = time.time() - 10 * 86400
    kino.add("k1", {"made": old})
    kino.add("g1", {"made": old})
    ui.expire_old()
    assert [x[0] for x in kino.q] == ["k1"]


# ---------- итог недели ----------

@pytest.fixture
def week(kino, monkeypatch):
    monkeypatch.setattr(pace, "STATE", kino.dir / "pace.json")
    monkeypatch.setattr(pace.earn, "_info", lambda v: {"views": 100 if v.startswith("old") else 700})
    kino.glob["auto_chat"] = 5
    kino.kbs = []

    async def send(chat, text, reply_markup=None, **k):
        kino.sent.append(text)
        kino.kbs.append(reply_markup)
    kino.bot.send_message = send
    return kino


def _week(week, n):
    t0 = 1_000_000.0
    for i in range(3):
        week.log(t0 - 86400 * (i + 1), url=f"https://youtube.com/shorts/oldvideo{i:03d}")
    asyncio.run(pace.tick(week.bot, t0))
    for i in range(n):
        week.log(t0 + 60 + 80000 * i, url=f"https://youtube.com/shorts/newvideo{i:03d}")
    for h in range(0, 7 * 24 + 1, 6):
        asyncio.run(pace.tick(week.bot, t0 + h * 3600))


def test_report_once_with_enough_data(week):
    _week(week, 7)
    asyncio.run(pace.tick(week.bot, 1_000_000.0 + 9 * 86400))
    assert len(week.sent) == 1
    text = week.sent[0]
    assert "700" in text and "100" in text and "рано" not in text and "приблизительн" in text
    assert [b.callback_data for b in week.kbs[0].inline_keyboard[0]] == ["ui:pace:1", "ui:pace:2"]


def test_report_with_little_data(week):
    _week(week, 2)
    assert len(week.sent) == 1 and "рано" in week.sent[0] and "700" in week.sent[0]


def test_late_measure_is_not_compared(week):
    t0 = 1_000_000.0
    asyncio.run(pace.tick(week.bot, t0))
    week.log(t0 + 10, url="https://youtube.com/shorts/newvideo001")
    asyncio.run(pace.tick(week.bot, t0 + timedelta(days=6).total_seconds()))   # ПК был выключен
    st = json.loads(pace.STATE.read_text())
    assert st["views"]["newvideo001"][1] > pace.LATE
    asyncio.run(pace.tick(week.bot, t0 + 8 * 86400))
    assert "700" not in week.sent[0]
