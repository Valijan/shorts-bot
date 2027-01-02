"""Одобренный клип не теряется и не выходит дважды."""
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import safety, ui, ytupload  # noqa: E402
from app import bot as B  # noqa: E402
from tests.test_publishing_recovery import box as _box  # noqa: E402

box = _box


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, box):
    ui.B.yt_kb = lambda cid, adult: None
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "")
    monkeypatch.setattr(ui.ytupload, "needs_verify", lambda ch: False)
    monkeypatch.setattr(ui, "FORCED", set())


def _yt(monkeypatch, **res):
    """Загрузка с заданным итогом; click=True — «Опубликовать» нажали. Возвращает список вызовов."""
    calls, click, boom = [], res.pop("click", False), res.pop("boom", "")

    def upload(f, *a, on_publish=None, **k):
        calls.append(Path(f).stem)
        if click:
            on_publish("abcdefghijk")
        if boom:
            raise RuntimeError(boom)
        return {"ok": False, "error": "не нажимается «Далее» в окне загрузки", "url": "", **res}
    monkeypatch.setattr(ui.ytupload, "upload", upload)
    return calls


def _meta(box, cid):
    return json.loads((box.dir / f"{cid}.json").read_text())


def _run(box, cid):
    asyncio.run(ui.publish(box.bot, cid, 1))


def _probe_time():
    """Время пробы канала подошло."""
    b = ui.broken()
    for x in b.values():
        x["t"] = 0
    ui.store.write_json(ui.BROKEN, b)


def _slot(box, cid):
    box.q[:] = [x for x in box.q if x[0] != cid]
    ui.DISPATCHED[cid] = "game"
    ui.store.write_json(ui.SCHED_NEXT, {"game": {"wave": "2026-12-22 12:00", "sent": 1, "last": 0}})


def test_failed_clip_returns_with_its_slot_and_channel_waits(box, monkeypatch):
    _yt(monkeypatch)
    box.add("a"), box.add("b")
    _slot(box, "a")
    _run(box, "a")
    assert [x[0] for x in box.q] == ["a", "b"] and ui._next_load()["game"]["sent"] == 0
    assert 14 * 60 < ui.next_probe("yt", "game") - time.time() <= 15 * 60
    assert len(box.sent) == 1 and "Вернул в очередь" in box.sent[0]
    asyncio.run(ui._dispatch())
    assert box.put == []   # канал ждёт пробы, клипы на месте
    ui.unbreak("yt", "game")
    asyncio.run(ui._dispatch())
    assert len(box.put) == 1


def test_second_failure_is_silent_third_asks_owner(box, monkeypatch):
    _yt(monkeypatch)
    box.add("a")
    for n in (1, 2, 3):
        _probe_time()
        _slot(box, "a")
        _run(box, "a")
        assert len(box.sent) == (1 if n < 3 else 2)
    assert box.q == [] and (box.dir / "a.mp4").exists() and not _meta(box, "a")["approved"]


@pytest.mark.parametrize("err", ["не выполнен вход в YouTube", "в браузере выбран не тот канал (x)"])
def test_login_trouble_is_not_the_clips_fault(box, monkeypatch, err):
    _yt(monkeypatch, error=err)
    box.add("a")
    for _ in range(4):
        _probe_time()
        _slot(box, "a")
        _run(box, "a")
    assert [x[0] for x in box.q] == ["a"]


def test_stopped_channel_keeps_its_clips(box, monkeypatch):
    box.kino()
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "страйк")
    box.add("a"), box.add("ig", {"only": ["ig"], "done": ["yt"]})
    asyncio.run(ui._dispatch())
    assert box.put == ["ig"] and ["a", 1] in box.q
    box.put.clear()
    box.glob["sched"] = "now"
    box.q[:] = [["a", 1]]
    asyncio.run(ui._dispatch())
    assert box.put == [] and box.q == [["a", 1]]


def test_now_mode_followers_wait_after_a_failure(box, monkeypatch):
    calls = _yt(monkeypatch)
    box.glob["sched"] = "now"
    box.add("a"), box.add("b")
    box.q.clear()
    _run(box, "a"), _run(box, "b")
    assert calls == ["a"] and {x[0] for x in box.q} == {"a", "b"} and len(box.sent) == 1


def test_browser_crash_returns_the_clip(box, monkeypatch):
    _yt(monkeypatch, boom="браузер занят")
    box.add("a")
    _run(box, "a")
    assert [x[0] for x in box.q] == ["a"] and not ui.PUBLISHING["cid"]


@pytest.mark.parametrize("res", [{"published": True, "draft_id": "abcdefghijk"}, {"boom": "окно закрылось"}])
def test_unconfirmed_clip_is_never_sent_again(box, monkeypatch, res):
    calls = _yt(monkeypatch, click=True, **res)
    box.add("a")
    box.q.clear()
    _run(box, "a")
    assert box.q == [] and _meta(box, "a")["yt_sent"]["vid"] == "abcdefghijk" and "мог выйти" in box.sent[-1]
    monkeypatch.setattr(ui, "_find_sent", lambda *a: ("", False))
    _run(box, "a")
    assert calls == ["a"]


def test_click_that_failed_allows_retry(box, monkeypatch):
    _yt(monkeypatch, click=True, error="не нажимается «Сохранить/Опубликовать»")
    box.add("a")
    _run(box, "a")
    assert "yt_sent" not in _meta(box, "a") and [x[0] for x in box.q] == ["a"]


def test_restart_after_publish_click_finds_the_video(box, monkeypatch):
    calls = _yt(monkeypatch)
    box.add("a", {"yt_sent": {"vid": "abcdefghijk", "t": 1}})
    monkeypatch.setattr(ui, "_find_sent", lambda *a: ("abcdefghijk", True))
    _run(box, "a")
    assert calls == [] and not (box.dir / "a.mp4").exists()


def test_same_title_without_mark_is_a_new_clip(box, monkeypatch):
    calls = _yt(monkeypatch, ok=True, error="", url="https://youtube.com/shorts/new")
    ui.PUBLOG.write_text(json.dumps({"ts": time.time(), "plat": "yt", "ok": False, "title": "Момент из катки в MLBB"}))
    box.add("a", {"title": "Момент из катки в MLBB"})
    monkeypatch.setattr(ui, "_find_sent", lambda *a: pytest.fail("искать дубль незачем"))
    _run(box, "a")
    assert calls == ["a"]


def test_find_sent(monkeypatch):
    import yt_dlp
    entries = [{"id": "old", "title": "Он спас всю команду #mlbb"}, {"id": "vid1", "title": "другое"}]

    class Y:
        def __init__(self, o): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, *a, **k): return {"entries": entries}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Y)
    monkeypatch.setattr(ui, "_link_opens", lambda v: v == "unlisted")
    find = lambda vid, title="x", **m: ui._find_sent("game", {"yt_sent": {"vid": vid}, "title": title, **m})
    assert find("vid1") == ("vid1", True) and find("unlisted") == ("unlisted", False)
    assert find("gone", "Он спас всю команду") == ("", False)   # id известен — название уже ни при чём
    assert find("", "Он спас всю команду #pubg") == ("old", True)
    assert find("", "Он спас всю команду", replace={"vid": "old"}) == ("", False)


def test_restart_during_instagram_does_not_repeat(box, monkeypatch):
    box.kino()
    box.glob["platforms_kino"] = ["yt", "ig"]
    box.add("a", {"done": ["yt"], "trying": ["ig"]})
    monkeypatch.setattr(ui.social, "upload", lambda *a: pytest.fail("второй раз нельзя"))
    _run(box, "a")
    assert "проверь профиль" in box.sent[-1]


def test_failed_check_gives_slot_back_and_waits_for_owner(box, monkeypatch):
    monkeypatch.setattr(ui.qa, "check", lambda f, e: {"ok": False, "problems": ["короткий"], "ai": True})
    monkeypatch.setattr(ui, "_retry_load", lambda: [])
    ui.B.recut_row = lambda cid: []
    box.add("a", {"expect": {"x": 1}})
    _slot(box, "a")
    _run(box, "a")
    assert ui._next_load()["game"]["sent"] == 0
    ui.B.YTQ._queue = []
    assert [x[2] for x in ui.ready_clips()] == ["ask"]


def test_update_waits_for_the_upload(monkeypatch):
    said, exits = [], []

    class M:
        async def answer(self, t): said.append(t)
    monkeypatch.setattr(B, "SUPERVISED", True)
    monkeypatch.setattr(B, "LIVE", {})
    monkeypatch.setattr(ui, "PUBLISHING", {"cid": "a"})
    monkeypatch.setattr(B.os, "_exit", lambda c: exits.append(ui.PUBLISHING["cid"]))

    async def go():
        t = asyncio.create_task(B.do_update(M()))
        await asyncio.sleep(0.3)
        assert not exits and ui.PUBLISHING["stop"]
        ui.PUBLISHING["cid"] = None
        await t
    asyncio.run(go())
    assert exits == [None] and "Дождусь" in said[-1]


def test_update_restarts_even_if_live_stop_fails(monkeypatch):
    exits = []

    class M:
        async def answer(self, t):
            if "Дождусь" in t:
                raise RuntimeError("нет сети")
    monkeypatch.setattr(B, "SUPERVISED", True)
    monkeypatch.setattr(B, "LIVE", {"x": 1})
    monkeypatch.setattr(B, "stop_live", lambda k, keep=False: 1 / 0)
    monkeypatch.setattr(ui, "PUBLISHING", {"cid": None})
    monkeypatch.setattr(B.os, "_exit", lambda c: exits.append(c))
    with pytest.raises(ZeroDivisionError):
        asyncio.run(B.do_update(M()))
    assert exits == [0]


def test_old_video_is_removed_before_the_clip_is_forgotten(box, monkeypatch):
    """/update ждёт конца выкладки, а удаление старого ролика — её часть; обрыв доделывается после перезапуска."""
    _yt(monkeypatch, ok=True, error="", url="https://youtube.com/shorts/new", thumb=True)
    gone = []

    async def rm(bot, chat, rep):
        assert _meta(box, "a")["done"] == ["yt"] and _meta(box, "a")["drop_old"] == rep
        gone.append(rep["vid"])
    ui.B.delete_old_video = rm
    box.add("a", {"replace": {"vid": "old"}})
    _run(box, "a")
    assert gone == ["old"]
    box.add("a", {"done": ["yt"], "drop_old": {"vid": "old2"}})
    _run(box, "a")
    assert gone == ["old", "old2"] and not (box.dir / "a.mp4").exists()


def test_clip_not_for_youtube_ignores_its_hold(box, monkeypatch):
    box.kino()
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "страйк")
    box.glob["platforms_kino"] = ["ig"]
    box.add("a")
    asyncio.run(ui._dispatch())
    assert box.put == ["a"]


def test_stopped_channel_does_not_expire_clips(box, monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "STOPS", tmp_path / "stops.json")
    monkeypatch.setattr(ui, "EXPIRED", tmp_path / "exp.json")
    monkeypatch.setattr(ui, "since_ts", lambda: 0)
    now = time.time()
    monkeypatch.setattr(ui, "made_ts", lambda c: now - 8 * 86400)
    ui.B.YTQ._queue = []
    box.add("a")
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "страйк")
    assert ui.expire_old(now) == 0
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "")
    assert ui.expire_old(now + 86400) == 0 and ui.expire_old(now + 8 * 86400) == 1


def test_probes_in_now_mode_speak_once(box, monkeypatch):
    _yt(monkeypatch, error="не выполнен вход")
    box.glob["sched"] = "now"
    box.add("a")
    for _ in range(4):
        _probe_time()
        _run(box, "a")
    assert len(box.sent) == 1 and len(box.q) == 1


def test_covers_rest_after_three_refusals(monkeypatch, tmp_path):
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)
    assert [ytupload.note_thumb("game", False) for _ in range(4)] == [False, False, True, False]
    assert ytupload.thumb_resting("game") and not ytupload.thumb_resting("kino")
    ytupload.note_thumb("game", True)
    assert not ytupload.thumb_resting("game")


@pytest.mark.parametrize("alive,ok", [(True, True), (False, False)])
def test_covered_button_is_clicked_only_when_enabled(alive, ok):
    js = []

    class Loc:
        first = property(lambda s: s)
        def wait_for(self, **k): pass
        def click(self): raise RuntimeError("перекрыта")
        def evaluate(self, code):
            js.append(code)
            return alive
    assert ytupload._click_first(SimpleNamespace(locator=lambda s: Loc()), ["#next-button"]) is ok
    assert len(js) == (2 if ok else 1)


@pytest.mark.parametrize("t", ["у меня страх, я не боюсь страха", "член экипажа, члены совета",
                               "бледный бледная побледнел бледнеет", "упорный спорный опорный", "голыми руками",
                               "застрахован, трахея, Эссекс"])
def test_clean_words(t):
    assert not safety.check(t)["adult"]


@pytest.mark.parametrize("t", ["секс", "порно", "голая", "они трахались", "голый мужик"])
def test_adult_words(t):
    assert safety.check(t)["adult"]


def test_wrong_channel_is_named():
    assert "не тот канал" in ui.plain_error("yt", "в браузере выбран не тот канал (UC1), а нужен «X» … вход есть")
