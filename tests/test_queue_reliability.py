"""Очередь нарезки: не встаёт, не теряет видео при перезапуске и не считает паузы зависанием."""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import GetMe

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import night, selfupdate, store  # noqa: E402
from app import bot as B  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(B, "RIGHTS_HOLD", tmp_path / "rights.json")
    monkeypatch.setattr(B, "DAILY", tmp_path / "daily.json")
    monkeypatch.setattr(B, "RESTORING", [])
    monkeypatch.setattr(B, "PLANNED", {"exit": False})
    monkeypatch.setattr(B, "STATE", {"busy": False, "cancel": False, "job": None, "last": 0, "warned": False})
    monkeypatch.setattr(B.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(B.cfg, "ALLOWED_USERS", set())


def _job(n, **kw):
    return {"type": "new", "src": "url", "url": f"https://x/{n}", "uid": 5, "chat_id": n, "status_id": 1,
            "label": f"видео {n}", "qid": str(n), "over": {}, **kw}


class Bot:
    def __init__(self, fail=None):
        self.fail, self.sent = fail or {}, []

    async def send_message(self, chat, text, **k):
        self.sent.append((chat, text))
        return SimpleNamespace(message_id=9)

    async def edit_message_text(self, text, chat_id=0, **k):
        if chat_id in self.fail:
            raise self.fail[chat_id]
        self.sent.append((chat_id, text))


def _worker(monkeypatch, bot, jobs, fetch, after=None):
    async def run():
        q = asyncio.Queue()
        monkeypatch.setattr(B, "queue", q)
        for j in jobs:
            q.put_nowait(j)
        t = asyncio.create_task(B.worker_forever(bot))
        await asyncio.wait_for(q.join(), 20)
        t.cancel()
    monkeypatch.setattr(B, "_fetch_url", fetch)
    asyncio.run(run())


@pytest.mark.parametrize("err", [TelegramForbiddenError(GetMe(), "bot was blocked by the user"),
                                 TelegramNetworkError(GetMe(), "timeout")])
def test_telegram_errors_do_not_stop_cutting(monkeypatch, err):
    seen, bot = [], Bot({1: err})

    async def fetch(job, workdir, progress, *a):
        seen.append((job["chat_id"], B.STATE["cancel"]))
        await asyncio.to_thread(progress, "качаю")   # заблокировавший бота — отменяется здесь
        raise RuntimeError("не скачалось")
    _worker(monkeypatch, bot, [_job(1), _job(2)], fetch)
    assert seen == [(1, isinstance(err, TelegramForbiddenError)), (2, False)]
    assert bot.sent[-1][0] == 2 and "❌" in bot.sent[-1][1]


def test_removed_job_frees_the_counter(monkeypatch):
    async def run():
        q = asyncio.Queue()
        monkeypatch.setattr(B, "queue", q)
        q.put_nowait(_job(1))

        async def nop(*a, **k):
            pass
        await B.on_job_fix(SimpleNamespace(data="jf:1:drop", answer=nop, message=SimpleNamespace(edit_text=nop)))
        assert q._unfinished_tasks == 0
        await asyncio.wait_for(q.join(), 1)
    asyncio.run(run())


def test_second_restart_while_restoring_keeps_everything(monkeypatch):
    B.JOBS_FILE.write_text(json.dumps([_job(n) for n in (1, 2, 3)]), encoding="utf-8")
    on_disk = []

    class Slow(Bot):
        async def send_message(self, chat, text, **k):
            B.jobs_sync()   # в это время уже работает нарезка и сохраняет очередь
            on_disk.append(sorted(j["chat_id"] for j in B.jobs_load()))
            return await super().send_message(chat, text)

    async def run():
        monkeypatch.setattr(B, "queue", asyncio.Queue())
        await B.restore_jobs(Slow())
        assert B.queue.qsize() == 3 and B.RESTORING == []
    asyncio.run(run())
    assert on_disk == [[1, 2, 3]] * 3


@pytest.mark.parametrize("planned,count", [(True, 3), (False, 4)])
def test_update_is_not_a_failure(monkeypatch, planned, count):
    async def run():
        monkeypatch.setattr(B, "queue", asyncio.Queue())
        B.STATE["job"] = _job(1, resumed=3, last_sent=0)
        B.PLANNED["exit"] = planned
        B.jobs_sync()
        B.STATE["job"] = None
        await B.restore_jobs(Bot())
        assert B.queue.qsize() == (1 if planned else 0)   # четвёртый обрыв убирает видео, обновление — нет
        if planned:
            assert B.queue._queue[0]["resumed"] == count
    asyncio.run(run())


class Exit(Exception):
    pass


def _beat(monkeypatch, tmp_path, online, clock, progress=False):
    """Один-два круга heartbeat: clock — на сколько сдвинуть часы за время сна."""
    now, slept = [1000000.0], []

    async def sleep(s):
        if slept:
            raise asyncio.CancelledError
        slept.append(s)
        now[0] += clock
        if progress:   # поток нарезки отметился раньше heartbeat
            B.STATE["stage_t"] = now[0]

    def leave(code):
        raise Exit(code)
    monkeypatch.setattr(B, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(B, "online", lambda: online)
    monkeypatch.setattr(B.os, "_exit", leave)
    monkeypatch.setattr(B.asyncio, "sleep", sleep)
    B.STATE.update(busy=True, job=_job(1), stage="качаю", stage_t=now[0] - 60)
    try:
        asyncio.run(B.heartbeat(tmp_path / "beat", Bot()))
    except asyncio.CancelledError:
        pass
    return now[0]


def test_sleeping_pc_is_not_a_hang(monkeypatch, tmp_path):
    _beat(monkeypatch, tmp_path, True, 8 * 3600)


def test_progress_right_after_waking_keeps_hang_detection(monkeypatch, tmp_path):
    now = _beat(monkeypatch, tmp_path, True, 8 * 3600, progress=True)
    assert B.STATE["stage_t"] <= now   # не в будущем: иначе настоящее зависание не заметим часами


def test_real_hang_still_restarts_and_no_internet_waits(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "PC_SLEPT", 10 ** 9)
    with pytest.raises(Exit):
        _beat(monkeypatch, tmp_path, True, 2000)
    _beat(monkeypatch, tmp_path, False, 2000)


def test_cut_moments_are_remembered_at_once(monkeypatch, tmp_path):
    used = []
    monkeypatch.setattr(B.srccache, "add_used", lambda src, spans: used.extend(spans))

    def render(src, wd, st, A, clips, progress, on_clip, cancel):
        on_clip({"start": 1, "end": 2, "spans": []})
        on_clip({"start": 5, "end": 6, "spans": [(5, 6), (8, 9)]})
        raise RuntimeError("свет отключили")
    monkeypatch.setattr(B.pipeline, "render", render)
    s = {"st": {}, "A": {}, "src": tmp_path / "a", "workdir": tmp_path, "used": []}
    with pytest.raises(RuntimeError):
        asyncio.run(B._do_render(s, "x", [], None, lambda st, A: lambda r: None, None, None))
    assert used == [(1, 2), (5, 6), (8, 9)]


def _night(monkeypatch, tmp_path, chat, grab=True):
    marks = []
    run = night.NightRun(["a"], 2, tmp_path / "n", lambda *a: marks.append("клип"), lambda *a: None, lambda: 0,
                         on_vod=lambda *a: marks.append("разобрано"),
                         vods={"a": {"id": "v1", "dur": 4000, "live": False, "ago": 10}})
    monkeypatch.setattr(night, "muted_spans", lambda vid: [])
    monkeypatch.setattr(night, "vod_chat", chat)
    monkeypatch.setattr(night, "grab", lambda *a: grab)
    monkeypatch.setattr(night, "find_moments", lambda *a, **k: [{"start": 1, "end": 2}, {"start": 5, "end": 6}])
    monkeypatch.setattr("app.chatmood.rank", lambda m: 0)
    run.run()
    return marks


def test_recording_is_marked_only_when_there_is_a_result(monkeypatch, tmp_path):
    def broken(*a, **k):
        raise OSError("нет связи")
    assert _night(monkeypatch, tmp_path, broken) == []
    assert _night(monkeypatch, tmp_path, lambda *a, **k: ["x"], grab=False) == []
    assert _night(monkeypatch, tmp_path, lambda *a, **k: ["x"]) == ["клип", "разобрано", "клип"]
    assert _night(monkeypatch, tmp_path, lambda *a, **k: []) == ["разобрано"]


def test_failing_recording_is_not_tried_forever(monkeypatch, tmp_path):
    marks = []
    monkeypatch.setattr(B, "VOD_TRIES", tmp_path / "tries.json")   # счёт переживает перезапуск
    monkeypatch.setattr(B, "vod_mark", lambda *a: marks.append(a))
    vods = {"a": {"id": "v1"}}
    assert [bool(B.vod_limit(vods)) for _ in range(4)] == [True, True, True, False] and marks == [("a", "v1")]


def test_daily_work_is_not_repeated_after_restart(monkeypatch):
    waits = []

    async def sleep(s):
        waits.append(s)
    monkeypatch.setattr(B.asyncio, "sleep", sleep)
    asyncio.run(B.daily("x", 5))
    asyncio.run(B.daily("x", 5))
    assert waits[:2] == [5, 5] and 86000 < waits[2] <= 86400 and len(waits) == 3
    store.write_json(B.DAILY, {"x": time.time() - 90000})
    asyncio.run(B.daily("x", 5))
    assert waits[3:] == [5]


def test_film_waiting_for_rights_answer_survives_restart():
    key = B.rights_hold(_job(1, resumed=2, workdir=Path("x")))
    job = B.rights_take(key)   # всё читается с диска
    assert job["url"] == "https://x/1" and not {"resumed", "status_id", "workdir"} & set(job)
    assert B.rights_take(key) is None


def test_broken_download_is_not_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(B.srccache, "ROOT", tmp_path / "src")
    d = B.srccache.dir_for("k")
    (d / "source.mp4").write_bytes(b"not a video")
    with pytest.raises(RuntimeError, match="скачаю заново"):
        B.whole("k", d / "source.mp4")
    assert not d.exists()


def test_failed_library_install_is_repeated(monkeypatch, tmp_path):
    monkeypatch.setattr(selfupdate, "PIP_RETRY", tmp_path / "data" / "pip_retry")
    codes = [1, 0]
    monkeypatch.setattr(selfupdate.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=codes.pop(0)))
    assert not selfupdate.install_libs() and selfupdate.PIP_RETRY.exists()
    assert selfupdate.install_libs() and not selfupdate.PIP_RETRY.exists()

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("pip", 1)
    monkeypatch.setattr(selfupdate.subprocess, "run", slow)
    assert not selfupdate.install_libs() and selfupdate.PIP_RETRY.exists()


def test_cached_reading_sees_changes(tmp_path):
    f = tmp_path / "a.json"
    f.write_text('{"a": 1}')
    B.os.utime(f, (1000, 1000))
    store.read_cached(f)["a"] = 5   # правка копии не портит запомненное
    assert store.read_cached(f) == {"a": 1}
    f.write_text('{"a": 2}')
    assert store.read_cached(f) == {"a": 2}
    f.unlink()
    assert store.read_cached(f) == {}


def test_rights_answer_after_downtime_still_queues_the_film(monkeypatch):
    async def run():
        monkeypatch.setattr(B, "queue", asyncio.Queue())

        async def old(*a, **k):
            raise TelegramNetworkError(GetMe(), "query is too old")
        key = B.rights_hold(_job(1))
        await B.on_rights_ok(SimpleNamespace(data=f"rightsok:{key}", answer=old, message=SimpleNamespace(answer=old)))
        assert B.queue.qsize() == 1 and B.queue._queue[0]["over"]["rights_ok"] == 1
    asyncio.run(run())


def test_daily_work_goes_on_when_the_disk_is_full(monkeypatch):
    async def sleep(s):
        pass

    def full(*a, **k):
        raise OSError("нет места")
    monkeypatch.setattr(B.asyncio, "sleep", sleep)
    monkeypatch.setattr(B.store, "update_json", full)
    asyncio.run(B.daily("x", 5))
