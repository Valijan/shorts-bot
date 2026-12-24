"""«Длиннее»: кусок исходника рядом с клипом, перерезка из него и новый клип на месте старого."""
import asyncio
import json
import os
import shutil
import subprocess
import time
from collections import deque
from types import SimpleNamespace

import pytest

from app import bot as B
from app import cards, disk, live, media, pieces, ui, verdict, ytupload
from test_card_fix import EXP, LABEL, desk  # noqa: F401
from test_mini_app import OWNER, app, sign, web  # noqa: F401

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")
WRONG = ["label", "на видео не видно надпись"]


def video(path, sec=90, volume="1"):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s=160x90:r=10:d={sec}", "-f", "lavfi",
                    "-i", f"aevalsrc='0.3*sin(2*PI*440*t)*({volume})':s=16000:d={sec}", "-c:v", "libx264", "-g", "37",
                    "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


# ---------- кусок с запасом ----------

def test_margin_keeps_the_moment():
    assert pieces.around(100, 130, 1000) == (70, 160, (30, 60))
    assert pieces.around(10, 40, 50) == (0, 50, (10, 40))   # начало и конец записи


def test_live_buffer_gives_what_it_has(tmp_path):
    r = object.__new__(live.Recorder)
    r.lock = __import__("threading").Lock()
    f = tmp_path / "s.ts"
    f.write_bytes(b"1")
    r.segs = deque([(float(t), t + 2.0, f) for t in (*range(80, 90, 2), *range(96, 120, 2))])   # обрыв 90–96
    a, lead = r.lead(75, 105)
    assert 96 < a < 96.1 and lead == pytest.approx(9)
    r.segs = deque([(float(t), t + 2.0, f) for t in range(60, 120, 2)])
    a, lead = r.lead(75, 105)
    assert 74 < a < 74.1 and lead == pytest.approx(31)
    r.segs = deque([(t - 0.4 * (t % 4 == 2), t + 2.0 - 0.4 * (t % 4 == 2), f) for t in map(float, range(60, 120, 2))])
    a, lead = r.lead(75, 105)   # время кусков перекрывается: в файле ровно те, что посчитаны
    took = [(s, e) for s, e, _ in r.segs if e > a and s < 105]
    assert lead == pytest.approx(sum(min(e, 105) - s for s, e in took))


def test_live_clip_knows_where_its_moment_is(tmp_path):
    got, cuts = [], []
    s = object.__new__(live.LiveSession)
    s.pending, s.dir, s.clips = [{"start": 100.0, "end": 130.0}], tmp_path, 0
    s.rec = SimpleNamespace(covered_until=lambda: 131.0, lead=lambda a, b: (a, b - a),
                            cut=lambda a, b, out: cuts.append((a, b)) or True)
    s.on_clip = lambda out, info: got.append(info)
    s._flush(131.0)
    assert cuts == [(70.0, 131.0)] and got[0]["span"] == (30.0, 60.0)


@pytest.fixture(autouse=True)
def _disk(monkeypatch):
    monkeypatch.setattr(disk, "_free", lambda p: 100 * disk.GB)


@ffmpeg
def test_piece_borders_match_the_picture(tmp_path, monkeypatch):
    monkeypatch.setattr(pieces, "DIR", tmp_path / "pieces")
    src = video(tmp_path / "s.mp4", 120)
    a, b, lo, hi = pieces.save("a", src, 50, 70)
    out = pieces.path("a")
    assert b - a == pytest.approx(20) and 29.5 < a < 36 and lo == 0 and hi == pytest.approx(media.probe(out)["duration"], abs=0.1)

    def frame(f, t):
        return subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(f), "-frames:v", "1", "-f", "rawvideo",
                               "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout
    want = frame(src, 50.05)
    diff = [sum(abs(x - y) for x, y in zip(want, frame(out, a + 0.05 + k * 0.1))) for k in (-3, -2, -1, 0, 1, 2, 3)]
    assert diff.index(min(diff)) in (2, 3, 4)   # тот же кадр, не дальше соседнего


@ffmpeg
def test_piece_stops_at_cut_out_sound(tmp_path, monkeypatch):
    monkeypatch.setattr(pieces, "DIR", tmp_path / "pieces")
    a, b, lo, hi = pieces.save("a", video(tmp_path / "s.mp4", 70, "between(t,10,60)"), 30, 45)
    assert (a, b) == (30, 45) and lo == pytest.approx(10, abs=0.5) and hi == pytest.approx(60, abs=0.5)


@ffmpeg
def test_silent_margin_is_not_a_silent_moment(tmp_path):
    f = video(tmp_path / "s.mp4", 40, "gt(t,15)")
    assert media.silence_in(f, (16, 40)) == 0 and media.silence_in(f, (5, 40)) == pytest.approx(10, abs=0.5)


def test_low_disk_leaves_clip_without_piece(tmp_path, monkeypatch):
    monkeypatch.setattr(pieces, "DIR", tmp_path / "pieces")
    monkeypatch.setattr(disk, "_free", lambda p: 0)
    assert pieces.save("a", tmp_path / "none.mp4", 1, 2) is None and not pieces.path("a").exists()


# ---------- новые границы ----------

def words(*spans):
    return [{"s": a, "e": b, "words": [{"s": a, "e": b, "w": "x"}]} for a, b in spans]


@pytest.mark.parametrize("piece,want", [
    ([30, 50, 0, 80], (22.5, 57.5)),
    ([30, 50, 0, 51], (16, 51)),     # справа запаса нет — добираем слева
    ([2, 22, 0, 80], (0, 35)),
    ([5, 25, 3, 27], (3, 27))])
def test_longer_by_fifteen_seconds(piece, want):
    assert pieces.longer(piece, [], 90) == pytest.approx(want)


def test_longer_respects_limit():
    s, e = pieces.longer([30, 70, 0, 110], [], 45)
    assert e - s == pytest.approx(45) and s <= 30 and e >= 70


def test_longer_does_not_cut_a_phrase():
    s, e = pieces.longer([30, 50, 0, 80], words((20, 24), (25, 29), (45, 59), (61, 70)), 90)
    assert 19 < s < 20 and 59 < e < 61
    s, e = pieces.longer([30, 50, 0, 80], words((0, 80)), 90)   # говорят без пауз
    assert (s, e) == (22.5, 57.5)
    s, e = pieces.longer([30, 50, 0, 80], words((0, 21), (22, 25), (26, 54), (55, 60), (61, 80)), 90)
    assert 21 < s < 22 and 60 < e < 61   # лучше чуть длиннее, чем заметно короче задуманного


# ---------- кнопка, перерезка, замена ----------

@pytest.fixture
def shop(desk, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(pieces, "DIR", tmp_path / "pieces")
    monkeypatch.setattr(B.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ui, "OUT", set())
    pieces.DIR.mkdir()

    def add(cid, probs=(), ai=True, queued=False, **meta):
        pieces.path(cid).write_bytes(b"piece")
        desk.put(cid, probs, ai, **{"piece": [30, 50, 0, 80], "cut": {"who": "Twitch stream1"}, "uid": OWNER, **meta})
        if queued:
            ui._q_save(ui._q() + [[cid, OWNER]])
    desk.clip = add
    return desk


def act(shop, do="longer", cid="a"):
    async def go(c):
        r = await c.post("/api/act", json={"id": cid, "do": do}, headers={"X-Init": sign()})
        return r.status, await r.json()
    return web(shop, go)


def test_button_queues_one_recut(shop):
    shop.clip("a", camp="one")
    assert cards.info("a", shop.meta("a"))["longer"]
    code, r = act(shop)
    job = B.queue._queue[0]
    assert code == 200 and "длиннее" in r["say"] and r["clip"]["stop"] == cards.RECUTTING and not r["clip"]["longer"]
    assert job["swap"] == "a" and job["add"] == pieces.STEP and job["camp"] == "one" and job["src"].read_bytes() == b"piece"
    assert act(shop)[0] == 409 and B.queue.qsize() == 1
    assert (shop.out / "a.mp4").exists()
    B.queue.get_nowait()   # отменили или упала: старый клип снова можно решать
    assert not cards.info("a", shop.meta("a"))["stop"]


@pytest.mark.parametrize("meta", [{"piece": [0, 50, 0, 52]}, {"piece": [5, 95, 0, 200]}, {"piece": None},
                                  {"content": "movie", "chan": "kino"}, {"done": ["yt"]}, {"yt_sent": 1}])
def test_no_button_when_nowhere_to_grow(shop, meta):
    shop.clip("a", **meta)
    assert not B.clip_room("a", shop.meta("a"))


def test_no_button_without_file_and_campaign_limit(shop, monkeypatch):
    shop.clip("a", camp="one")
    monkeypatch.setattr(B, "get_camps", lambda uid: {"one": {"req": {"max_len": 25}}})
    assert not B.clip_room("a", shop.meta("a"))
    monkeypatch.setattr(B, "get_camps", lambda uid: {"one": {"req": {"max_len": 40}}})
    assert B.clip_room("a", shop.meta("a")) == 18
    pieces.drop("a")
    assert not B.clip_room("a", shop.meta("a"))


def test_chat_has_the_button(shop):
    shop.clip("a")
    kb = cards.card_kb("a", cards.info("a", shop.meta("a")))
    assert "ui:card:longer:a" in [b.callback_data for r in kb.inline_keyboard for b in r]
    assert "longer:a" in [b.callback_data for r in B.yt_kb("a", False).inline_keyboard for b in r]


def swap(shop, **kw):
    job = {"swap": "a", "old": shop.meta("a"), **kw}
    shop.clip("n", made=time.time())
    return job


R = {"start": 22.0, "end": 58.0}


def test_new_clip_takes_the_place(shop):
    shop.clip("b", made=100, queued=True)
    shop.clip("a", made=200, queued=True, autofix=True, src_url="https://x/v", key="https://x/v|mlbb|130|150")
    shop.clip("c", made=300, queued=True)
    assert B.swap_clip(swap(shop), "n", R)
    m = shop.meta("n")
    assert [x[0] for x in ui._q()] == ["b", "n", "c"] and m["approved"] and m["made"] == 200 and m["autofix"]
    assert m["key"] == "https://x/v|mlbb|122|158" and m["src_url"] == "https://x/v"
    assert not (shop.out / "a.mp4").exists() and not (shop.out / "a.json").exists() and not pieces.path("a").exists()


def test_deleted_meanwhile_waits_for_decision(shop):
    shop.clip("a", made=200)
    job = swap(shop)
    ui.drop_files("a")
    assert B.swap_clip(job, "n", R) and not shop.meta("n").get("approved") and ui._q() == []


@pytest.mark.parametrize("how", ["out", "busy", "sent"])
def test_published_meanwhile_no_second_video(shop, monkeypatch, how):
    shop.clip("a", **({"yt_sent": 1} if how == "sent" else {}))
    job = swap(shop)
    if how == "out":
        ui.drop_files("a")
        ui.OUT.add("a")
    elif how == "busy":
        monkeypatch.setitem(ui.PUBLISHING, "cid", "a")
    assert not B.swap_clip(job, "n", R) and not (shop.out / "n.json").exists() and not pieces.path("n").exists()


def test_recut_keeps_type_and_streamer():
    job = {"old": {"content": "game"}, "camp": "one", "add": 15}
    st = B.recut_style({"content": "movie", "subs": "none", "jumpcut": "auto"}, job)
    assert st["content"] == "game" and st["content_lock"] and st["camp_force"] == "one" and st["jumpcut"] == "off"
    assert st["subs"] == "none" and st["mode"] == "game"


def test_no_streamer_stays_no_streamer():
    st = B.recut_style({"content": "game"}, {"old": {"content": "game", "cut": {"long": True}}, "camp": ""})
    assert st["camp_force"] == "-" and st["jumpcut"] == "off"
    got = B.pipeline._with_detected({**st, "_src_name": "GTA 5: one shot challenge", "_camps": {
        "one": {"label": "TWITCH: Oneshotmlbb", "req": {"nick": "oneshotmlbb"}}}}, {"content": "game", "info": {}})
    assert not got["camp_id"] and not got["camp_label"]


def test_old_copy_leaves_the_archive(shop, monkeypatch, tmp_path):
    monkeypatch.setattr(B.digest, "ARCHIVE", tmp_path / "arc")
    monkeypatch.setattr(B.digest, "INDEX", tmp_path / "arc" / "index.jsonl")
    shop.clip("a", ord=[1], skip=["tt"])
    B.digest.archive({"path": shop.out / "a.mp4", "start": 0, "end": 20})
    other = tmp_path / "o.mp4"
    other.write_bytes(b"other clip, other size")
    B.digest.archive({"path": other, "start": 0, "end": 20, "title": "другой"})
    assert B.swap_clip(swap(shop, add=15), "n", R)
    assert [i["title"] for i in B.digest._load()] == ["другой"] and len(list((tmp_path / "arc").glob("*.mp4"))) == 1
    m = shop.meta("n")
    assert m["ord"] == [1] and m["skip"] == ["tt"] and m["cut"]["long"]


def test_waiting_recut_keeps_its_source(shop):
    shop.clip("a")
    act(shop)
    d = B.queue._queue[0]["workdir"]
    os.utime(d, (1, 1))
    B.sweep_jobs()
    assert d.exists()
    B.queue.get_nowait()
    B.sweep_jobs()
    assert not d.exists()


@pytest.mark.parametrize("handler,data", [("on_ytup", "ytup:a"), ("on_recut", "recut:a:menu")])
def test_old_chat_buttons_wait_for_the_recut(shop, handler, data):
    shop.clip("a", src_url="https://x/v")
    act(shop)
    says = []

    async def answer(text="", **k):
        says.append(text)
    asyncio.run(getattr(B, handler)(SimpleNamespace(data=data, bot=shop.bot, answer=answer, message=None)))
    assert says == [cards.RECUTTING] and B.queue.qsize() == 1 and not ui._q()


def test_piece_goes_with_the_clip(shop):
    for cid in ("a", "b", "c", "d"):
        shop.clip(cid)
    ui.drop_files("a")
    ui._drop_queued({"b"})
    os.utime(shop.out / "c.json", (1, 1))
    os.utime(shop.out / "c.mp4", (1, 1))
    ytupload.cleanup_old(shop.out)
    pieces.path("zz").write_bytes(b"1")
    pieces.sweep(shop.out)
    assert [f.stem for f in pieces.DIR.glob("*.mp4")] == ["d"]


# ---------- неправильная надпись ----------

def check(monkeypatch, codes, ai=True):
    monkeypatch.setattr(verdict.qa, "check", lambda f, exp: {"ok": not codes, "problems": ["x"] * len(codes),
                                                            "codes": codes, "ai": ai})


def fresh(shop, **meta):
    shop.clip("a", **meta)
    m = shop.meta("a")
    m.pop("pre")
    (shop.out / "a.json").write_text(json.dumps(m))


def test_wrong_label_is_recut_once(shop, monkeypatch):
    fresh(shop)
    check(monkeypatch, ["label"])
    assert asyncio.run(verdict.scan_once(shop.bot))
    job = B.queue._queue[0]
    assert job["swap"] == "a" and job["camp"] == "one" and not job["add"] and job["old"]["autofix"]   # чья надпись — по мете
    assert EXP["label"] == LABEL and shop.meta("a")["pre"]["problems"]
    B.queue.get_nowait()
    fresh(shop, autofix=True)   # после перерезки надпись снова не та
    assert asyncio.run(verdict.scan_once(shop.bot)) and not B.queue.qsize()
    assert verdict.of("a", shop.meta("a"))["level"] == "red"


@pytest.mark.parametrize("codes,ai,meta", [(["label"], False, {}), (["short"], True, {}), (["label", "kind"], True, {}),
                                           (["label"], True, {"piece": None}), ([], True, {})])
def test_nothing_is_recut_without_reason(shop, monkeypatch, codes, ai, meta):
    fresh(shop, **meta)
    check(monkeypatch, codes, ai)
    asyncio.run(verdict.scan_once(shop.bot))
    assert not B.queue.qsize()


def test_fix_button_works_for_stream_clip(shop):
    shop.clip("a", [WRONG])
    assert cards.info("a", shop.meta("a"))["fix"] == "recut"
    assert act(shop, "fix")[0] == 200 and B.queue._queue[0]["swap"] == "a" and not B.queue._queue[0]["add"]
