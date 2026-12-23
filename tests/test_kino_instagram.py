"""Кино доходит до Instagram: сбой YouTube его не отменяет, сбой Instagram не теряет клип, есть кнопка под клипом."""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot, digest, ui  # noqa: E402
from tests.test_publishing_recovery import box as _box  # noqa: E402

box = _box


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, box):
    ui.B.yt_kb = lambda cid, adult: None
    ui.B.meta_chan = bot.meta_chan
    ui.B.yt_chan = lambda c: bot.meta_chan(json.loads((tmp_path / f"{c}.json").read_text()))
    ui.B.CHAN_ICON = bot.CHAN_ICON
    ui.B.YT_TAGS = bot.YT_TAGS
    box.glob["platforms_kino"] = ["yt", "ig"]
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: "")
    monkeypatch.setattr(ui.ytupload, "needs_verify", lambda ch: False)
    monkeypatch.setattr(ui, "FORCED", set())
    monkeypatch.setattr(ui, "RETRYQ", tmp_path / "retry")
    monkeypatch.setattr(digest, "ARCHIVE", tmp_path / "arch")
    items = []
    monkeypatch.setattr(digest, "_load", lambda: items)
    monkeypatch.setattr(digest, "_save", lambda v: None)
    box.items = items


KINO = {"chan": "kino", "approved": True, "qa_ok": True}


def _sites(monkeypatch, yt=None, ig=None):
    calls = []

    def up(f, *a, **k):
        calls.append(("yt", Path(f).stem))
        return {"ok": True, "url": "https://youtube.com/shorts/x", "thumb": True, "error": "", **(yt or {})}

    def soc(p, f, *a, **k):
        calls.append((p, Path(f).stem))
        return {"ok": True, "url": "", "error": "", "shot": None, "unsure": False, **(ig or {})}
    monkeypatch.setattr(ui.ytupload, "upload", up)
    monkeypatch.setattr(ui.social, "upload", soc)
    return calls


def _meta(box, cid):
    return json.loads((box.dir / f"{cid}.json").read_text())


def _run(box, cid):
    box.q[:] = [x for x in box.q if x[0] != cid]
    asyncio.run(ui.publish(box.bot, cid, 1))


def _broken(t, key="ig.kino"):
    ui.store.write_json(ui.BROKEN, {key: {"t": t, "why": "x"}})


@pytest.mark.parametrize("res", [{"ok": False, "error": "лимит", "limit": time.time() + 3600},
                                 {"ok": False, "error": "не нажимается «Далее»"}])
def test_youtube_failure_does_not_cancel_instagram(box, monkeypatch, res):
    _broken(time.time())
    _sites(monkeypatch, yt=res)
    box.add("k", KINO)
    _run(box, "k")
    assert ui._want(_meta(box, "k"), "kino") == ["yt", "ig"] and [x[0] for x in box.q] == ["k"]


def test_old_only_youtube_mark_is_ignored_except_for_campaigns(box):
    assert ui._want({"only": ["yt"]}, "kino") == ["yt", "ig"]
    assert ui._want({"only": ["yt"], "camp": "one"}, "kino") == ["yt"]
    assert not ui.side_only({"only": ["yt"]})


def test_clip_waits_for_broken_instagram_and_goes_there_alone(box, monkeypatch):
    _broken(time.time())
    calls = _sites(monkeypatch)
    box.add("k", KINO)
    _run(box, "k")
    assert calls == [("yt", "k")] and [x[0] for x in box.q] == ["k"]
    m = _meta(box, "k")
    assert m["only"] == ["ig"] and m["done"] == ["yt"] and ui.side_only(m)
    _broken(0)
    _run(box, "k")
    assert calls[1:] == [("ig", "k")] and not (box.dir / "k.json").exists() and box.q == []


def test_instagram_failure_keeps_the_clip(box, monkeypatch):
    calls = _sites(monkeypatch, ig={"ok": False, "error": "не нажимается «Поделиться»"})
    box.add("k", KINO)
    _run(box, "k")
    assert calls == [("yt", "k"), ("ig", "k")] and _meta(box, "k")["only"] == ["ig"]


def test_clip_does_not_wait_for_what_it_cannot_have(box, monkeypatch):
    _broken(time.time())
    _sites(monkeypatch)
    box.glob.update(platforms_kino=["yt", "tt"], kino_day=0)   # TikTok выключен целиком
    box.add("t", KINO)
    _run(box, "t")
    box.glob["platforms_kino"] = ["yt", "ig"]
    box.add("a", {**KINO, "adult": True})
    _run(box, "a")
    assert box.q == [] and not list(box.dir.glob("[ta].json"))


def test_button_sends_a_copy_and_youtube_stays(box, monkeypatch):
    calls = _sites(monkeypatch)
    box.add("k", {**KINO, "key": "x", "series": "s"})
    new, why = ui.send_to_ig("k")
    assert why == "" and new == "kig" and "key" not in _meta(box, new)
    assert ui.send_to_ig("k")[1] and not ui.can_ig(_meta(box, "k"), "kino")   # второй раз — нет
    _run(box, new)
    _run(box, "k")
    assert calls == [("ig", "kig"), ("yt", "k")] and not list(box.dir.glob("k*.mp4"))


def test_button_moves_a_clip_that_waits_only_for_instagram(box):
    box.add("k", {**KINO, "only": ["ig"], "done": ["yt"]})
    assert ui.send_to_ig("k") == ("k", "") and box.q == []


@pytest.mark.parametrize("meta", [{"adult": True}, {"camp": "one", "only": ["yt", "tt"]}, {"done": ["ig"]}])
def test_button_refuses(box, meta):
    box.add("k", {**KINO, **meta})
    assert not ui.can_ig(_meta(box, "k"), "kino")
    assert ui.send_to_ig("k")[1] and ui.send_to_ig("нет")[1]


def test_details_row_has_the_button(box, monkeypatch):
    monkeypatch.setattr(bot, "OUTBOX", box.dir)
    box.add("k", KINO), box.add("a", {**KINO, "adult": True})
    assert [b.callback_data for b in bot.details_row("k")] == ["ui:det:k", "ui:ig:k"]
    assert [b.callback_data for b in bot.details_row("a")] == ["ui:det:a"]


def test_publish_screen_shows_that_instagram_is_off(box):
    box.glob.update(yt_mode="auto", platforms=["yt"])
    ui.B.YT_LABELS = bot.YT_LABELS
    text, kbd = ui.pub_view()
    assert "не работает" not in text
    _broken(time.time())
    text, kbd = ui.pub_view()
    assert "Instagram" in text and "не работает после сбоя" in text
    assert "ui:plat_on:ig:kino" in [b.callback_data for r in kbd.inline_keyboard for b in r]


def test_old_clips_do_not_repeat_what_goes_to_instagram_itself(box, monkeypatch):
    _sites(monkeypatch)
    (box.dir / "arch").mkdir()
    for n, size in (("queued", 5), ("free", 6)):
        (box.dir / "arch" / f"{n}.mp4").write_bytes(b"x" * size)
        box.items.append({"id": n, "file": f"{n}.mp4", "ts": time.time(), "title": n, "content": "movie", "adult": False})
    box.add("k", KINO)
    (box.dir / "k.mp4").write_bytes(b"x" * 5)
    assert asyncio.run(ui.repost_old(box.bot, 1, "kino", "ig")) == 1
    assert (box.dir / "rfreeig.mp4").exists()
    _run(box, "k")
    assert all(i["posted"] == ["ig"] for i in box.items)


@pytest.mark.parametrize("tt_on", [None, "1"])
def test_campaign_without_youtube_never_goes_there(box, monkeypatch, tt_on):
    """Кампания разрешила только Instagram и TikTok: кнопка не должна увести клип на YouTube."""
    calls = _sites(monkeypatch)
    box.glob["tt_on"] = tt_on
    _broken(time.time(), "tt.kino")
    box.add("c", {**KINO, "camp": "one", "only": ["ig", "tt"]})
    monkeypatch.setattr(ui.B, "get_camps", lambda u: {"one": {"tags": "#a"}}, raising=False)
    monkeypatch.setattr(ui.B, "camp_check", lambda m, st: [], raising=False)
    new, why = ui.send_to_ig("c")
    assert why == ""
    _run(box, new)
    if new != "c":   # TikTok включён, но сломан: сам клип ждёт его
        assert ui.side_only(_meta(box, "c")) and not ui.side_ready(_meta(box, "c"), "kino")
        _run(box, "c")
        assert [x[0] for x in box.q] == ["c"]
    assert calls == [("ig", new)]


def test_interrupted_post_is_not_repeated_from_archive(box, monkeypatch):
    calls = _sites(monkeypatch)
    (box.dir / "arch").mkdir()
    (box.dir / "arch" / "a.mp4").write_bytes(b"x")
    box.items.append({"id": "a", "file": "a.mp4", "ts": time.time(), "title": "a", "content": "movie", "adult": False})
    box.add("k", {**KINO, "only": ["ig"], "trying": ["ig"]})
    _run(box, "k")
    assert calls == [] and box.items[0]["posted"] == ["ig"]


def test_clip_sent_from_archive_does_not_go_again_itself(box, monkeypatch):
    _sites(monkeypatch)
    box.glob["platforms_kino"] = ["yt"]
    (box.dir / "arch").mkdir()
    (box.dir / "arch" / "a.mp4").write_bytes(b"x")
    box.items.append({"id": "a", "file": "a.mp4", "ts": time.time(), "title": "a", "content": "movie", "adult": False})
    box.add("k", KINO)
    assert asyncio.run(ui.repost_old(box.bot, 1, "kino", "ig")) == 1
    box.glob["platforms_kino"] = ["yt", "ig"]
    assert ui._want(_meta(box, "k"), "kino") == ["yt"] and not ui.can_ig(_meta(box, "k"), "kino")
