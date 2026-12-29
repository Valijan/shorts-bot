"""OpenSpec audit-fixes: клипы эфира и ночной разбор переживают перезапуск; копии и «часть 2» в /campfix."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import bot as B
from app import night, ui


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(B, "NIGHT_STATE", tmp_path / "night_run.json")
    monkeypatch.setattr(B, "RESTORING", [])
    monkeypatch.setattr(B, "PLANNED", {"exit": False})
    monkeypatch.setattr(B, "LIVE", {})
    monkeypatch.setattr(B, "NIGHT", {"run": None})
    monkeypatch.setattr(B, "STATE", {"busy": False, "cancel": False, "job": None, "last": 0, "warned": False})
    monkeypatch.setattr(B, "OUTBOX", tmp_path / "outbox")
    monkeypatch.setattr(B.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(B.cfg, "ALLOWED_USERS", set())


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **k):
        self.sent.append(text)
        return SimpleNamespace(message_id=9)


def live(root, n, **kw):
    d = root / "jobs" / f"w{n}"
    d.mkdir(parents=True)
    (d / "source.mp4").write_bytes(b"piece")
    return {"type": "live", "src": d / "source.mp4", "workdir": d, "chat_id": 1, "uid": 5, "status_id": n,
            "channel": "Twitch a", "live_key": "night", "mood": {"kind": "fun"}, "span": (1.0, 9.0), **kw}


def restart(monkeypatch, jobs, running=None, planned=False):
    async def run():
        monkeypatch.setattr(B, "queue", asyncio.Queue())
        for j in jobs:
            B.queue.put_nowait(j)
        B.STATE["job"], B.PLANNED["exit"] = running, planned
        B.jobs_sync()
        monkeypatch.setattr(B, "queue", asyncio.Queue())   # новый процесс
        B.STATE["job"], B.PLANNED["exit"] = None, False
        B.clean_leftovers()
        B.sweep_jobs(0)
        bot = Bot()
        await B.restore_jobs(bot)
        return list(B.queue._queue), bot
    return asyncio.run(run())


def test_waiting_live_clips_survive_restart(monkeypatch, tmp_path):
    got, bot = restart(monkeypatch, [live(tmp_path, 1), live(tmp_path, 2, live_key="buster")])
    assert [j["status_id"] for j in got] == [1, 2] and bot.sent == []   # сообщение «Монтирую…» уже есть
    assert all(isinstance(j["src"], Path) and j["src"].read_bytes() == b"piece" for j in got)
    assert isinstance(got[0]["workdir"], Path) and list(got[0]["span"]) == [1.0, 9.0]


def test_interrupted_live_clip_gets_a_clean_folder(monkeypatch, tmp_path):
    job = live(tmp_path, 1)
    got, _ = restart(monkeypatch, [], running=job)
    assert len(got) == 1 and got[0]["workdir"] != job["workdir"] and got[0]["src"].read_bytes() == b"piece"


def test_finished_live_clip_is_not_cut_again(monkeypatch, tmp_path):
    assert restart(monkeypatch, [], running=live(tmp_path, 1, ready=True))[0] == []


def test_lost_piece_is_reported(monkeypatch, tmp_path):
    job = live(tmp_path, 1)
    job["src"].unlink()
    got, bot = restart(monkeypatch, [job])
    assert got == [] and "не сохранился" in bot.sent[0]


def test_unknown_folders_are_still_cleaned(monkeypatch, tmp_path):
    junk = tmp_path / "jobs" / "junk"
    junk.mkdir(parents=True)
    restart(monkeypatch, [live(tmp_path, 1)])
    assert not junk.exists() and (tmp_path / "jobs" / "w1").exists()


def test_update_keeps_live_queue(monkeypatch, tmp_path):
    async def run():
        monkeypatch.setattr(B, "queue", asyncio.Queue())
        B.queue.put_nowait(live(tmp_path, 1, live_key="buster"))
        B.STATE["job"] = live(tmp_path, 2, live_key="buster")
        B.LIVE["buster"] = SimpleNamespace(stop=lambda: None, label="buster", clips=1)
        B.stop_live("buster", keep=True)
        assert B.queue.qsize() == 1 and not B.STATE["cancel"] and not B.LIVE
        assert (tmp_path / "jobs" / "w1").exists()
        B.LIVE["buster"] = SimpleNamespace(stop=lambda: None, label="buster", clips=1)
        B.stop_live("buster")   # обычная остановка по-прежнему убирает всё
        assert B.queue.qsize() == 0 and B.STATE["cancel"] and not (tmp_path / "jobs" / "w1").exists()
    asyncio.run(run())


def _night(monkeypatch, tmp_path, stop_after=None, **kw):
    """Разбор двух стримеров по 3 клипа. stop_after — на каком клипе «пропал свет»."""
    cut, states = [], []

    def on_clip(path, m, login):
        if stop_after is not None and len(cut) == stop_after:
            raise SystemExit
        cut.append((login, m["at"]))
    monkeypatch.setattr(night, "muted_spans", lambda vid: [])
    monkeypatch.setattr(night, "vod_chat", lambda *a, **k: ["x"])
    monkeypatch.setattr(night, "grab", lambda *a: True)
    monkeypatch.setattr(night, "latest_vod", lambda login: {"id": "v" + login, "dur": 4000, "live": False, "ago": 1})
    monkeypatch.setattr(night, "find_moments", lambda *a, **k: [{"start": t, "end": t + 9} for t in (100, 200, 300, 400)])
    monkeypatch.setattr("app.chatmood.rank", lambda m: m["start"])
    args = {"logins": ["a", "b"], "per": 3, **kw}
    run = night.NightRun(args.pop("logins"), args.pop("per"), tmp_path / "n", on_clip, lambda t: None, lambda: 0,
                         on_state=states.append, **args)
    try:
        run.run()
    except SystemExit:
        pass
    return cut, states


def test_night_run_continues_where_it_stopped(monkeypatch, tmp_path):
    whole, states = _night(monkeypatch, tmp_path)
    assert len(whole) == 6 and states[-1] is None
    for n in range(6):
        first, states = _night(monkeypatch, tmp_path, stop_after=n)
        st = json.loads(json.dumps([x for x in states if x][-1]))   # последнее, что успело лечь на диск
        st.pop("paused")
        rest, _ = _night(monkeypatch, tmp_path, **st)
        assert first + rest == whole, n


def _resume(monkeypatch, state):
    started = []

    async def start(*a):
        started.append(a)
    monkeypatch.setattr(B, "start_night", start)
    if state is not None:
        B.store.write_json(B.NIGHT_STATE, state)
    asyncio.run(B.night_resume(Bot()))
    return started


STATE = {"logins": ["b"], "per": 4, "vods": {"b": {"id": "1"}}, "taken": {"b": [5]}, "paused": True, "chat": 7, "uid": 5}


def test_night_resume(monkeypatch):
    assert _resume(monkeypatch, None) == []
    a = _resume(monkeypatch, STATE)[0]
    assert a[1:5] == (7, 5, ["b"], 4) and a[6:] == ({"b": {"id": "1"}}, {"b": [5]}, True, 1)
    assert _resume(monkeypatch, {**STATE, "tries": 3}) == []   # трижды обрывалось без единого клипа
    assert _resume(monkeypatch, None) == []


def test_stopped_night_run_does_not_come_back(monkeypatch):
    B.store.write_json(B.NIGHT_STATE, STATE)
    B.store.write_json(B.NIGHT_STATE, STATE)   # появилась запасная копия
    B.night_forget()
    assert _resume(monkeypatch, None) == []


def test_owner_update_is_not_a_night_failure(monkeypatch):
    B.store.write_json(B.NIGHT_STATE, {**STATE, "tries": 3})
    B.night_planned()
    assert len(_resume(monkeypatch, None)) == 1


# ---------- /campfix ----------

def _shorts(monkeypatch, tmp_path, chan, log=()):
    monkeypatch.setattr(B, "_channel_shorts_list", lambda limit=200: (
        [{"id": i, "title": t, "views": v} for i, t, v in chan], ""))
    monkeypatch.setattr(B.ytupload, "campfix_skip_ids", lambda: set())
    (tmp_path / "publog.jsonl").write_text("".join(json.dumps(
        {"ts": time.time(), "plat": "yt", "ok": True, "url": f"https://youtube.com/shorts/{i}", "title": t, **kw}) + "\n"
        for i, t, kw in log), encoding="utf-8")
    return {x["id"]: x for x in B._game_shorts()[0]}


LONG = "Ваншот вынес всю команду врага на последнем лорде: "


def test_long_titles_are_compared_whole(monkeypatch, tmp_path):
    got = _shorts(monkeypatch, tmp_path, [("one111", LONG + "первая #x", 1), ("two222", LONG + "вторая #x", 1),
                                          ("cop333", LONG + "вторая #y", 5)])
    assert {k: v["dup"] for k, v in got.items()} == {"one111": False, "two222": True, "cop333": True}
    vids = list(got.values())
    assert B._extra_copies(vids, {}) == {"two222"}
    assert B._extra_copies(vids, {"two222": {"views": 90}}) == {"cop333"}   # точные просмотры важнее списка
    same = _shorts(monkeypatch, tmp_path, [("new111", LONG, None), ("old222", LONG, None)])
    assert B._extra_copies(list(same.values()), {}) == {"new111"}   # просмотров нет — оригинал старший


def test_game_parts_are_checked_and_old_films_are_not(monkeypatch, tmp_path):
    got = _shorts(monkeypatch, tmp_path,
                  [("game11", "Разборка на миде часть 2 #mlbb", 1), ("bind22", "Разборка часть 3 #shorts", 1),
                   ("film33", "Часть 1 #shorts", 1), ("film44", "Побег часть 2 | Фильм #shorts", 1),
                   ("kino55", "Побег часть 2 #x", 1)],
                  [("bind22", "Разборка часть 3 #shorts", {"camp": "a"}), ("kino55", "Побег часть 2 #x", {"chan": "kino"}),
                   ("jour66", "Катка часть 2 #shorts", {"chan": "game"}), ("jour77", "Часть 5 #shorts", {})])
    assert set(got) == {"game11", "bind22", "jour66"}


def test_untouched_clips_are_not_counted_as_fixed(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "PUBLOG", tmp_path / "publog.jsonl")
    sel = [{"id": "aaaaaa", "title": "a"}, {"id": "bbbbbb", "title": "b"}, {"id": "cccccc", "title": "c"}]
    B._campfix_write("camp", sel, {"done": ["aaaaaa"], "skipped": ["bbbbbb"]})
    rows = [json.loads(x) for x in ui.PUBLOG.read_text(encoding="utf-8").splitlines()]
    assert [x["camp"] for x in rows] == ["camp", "camp"]   # привязка к стримеру остаётся у обоих
    assert ui._fixed_today() == 1 and ui._published_today() == 0


def test_old_contact_is_fixed_in_waiting_clips(tmp_path):
    B.OUTBOX.mkdir()
    old = {"title": "т", "desc": "текст\n\n#a\nTG: @qwertyu_zxc", "approved": True}
    (B.OUTBOX / "a.json").write_text(json.dumps(old), encoding="utf-8")
    (B.OUTBOX / "b.json").write_text(json.dumps({"title": "без описания", "desc": None}), encoding="utf-8")
    B._migrate_tg_nick()
    assert B.store.read_json(B.OUTBOX / "a.json") == {**old, "desc": "текст\n\n#a\nTG: @qwerty_zxc"}
    assert B.store.read_json(B.OUTBOX / "b.json")["desc"] is None
