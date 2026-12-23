"""«Исправить» на карточке: теги дописывает бот, видео перерезается, подсказки ИИ клип не держат."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app import bot as B
from app import cards, digest, ui, verdict
from test_mini_app import OWNER, app, sign, web  # noqa: F401

LABEL = "TWITCH: Stream1"
CAMPS = {"one": {"name": "S", "label": LABEL, "tags": "#aaa #bbb"},
         "two": {"name": "T", "label": "TWITCH: Other", "tags": "#ccc"}}
EXP = {"content": "mlbb", "label": LABEL, "forbid": ["TWITCH: Other"], "tags": "#aaa #bbb"}
TAGS = [["tag", "нет тега #aaa в названии"], ["tag", "нет тега #bbb в названии"]]
NOTE = ["note", "ИИ заметил: картинка обрезана"]
SRC = {"src_url": "https://x/v", "key": "https://x/v|mlbb|10|40"}


@pytest.fixture
def desk(app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(verdict.cfg, "LLM_ON", True)
    monkeypatch.setattr(B, "get_camps", lambda uid: CAMPS)
    monkeypatch.setattr(B, "queue", asyncio.Queue())
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B, "PUB_KEYS", tmp_path / "keys.json")
    monkeypatch.setattr(ui, "LEGACY", tmp_path / "legacy.json")
    monkeypatch.setattr(cards, "FIXING", set())

    def put(cid, probs=(), ai=True, **meta):
        app.add(cid, title="Звонит", desc="Описание", expect=EXP, **meta)
        m = app.meta(cid)
        res = {"ok": not probs, "problems": [p for _, p in probs], "codes": [c for c, _ in probs], "ai": ai}
        app.add(cid, **{**m, "pre": verdict.pack(ui.qa_need(m), res, 3)})
    app.put, app.of = put, lambda c: verdict.of(c, app.meta(c))
    return app


def test_bot_adds_tags_itself(desk):
    desk.put("a", [*TAGS, NOTE], qa=["нет тега #aaa в названии"], legacy=True)
    ui.store.write_json(ui.LEGACY, {"cids": ["a", "b"], "msg": {"7": 1}})
    assert desk.of("a")["level"] == "red"
    assert asyncio.run(verdict.scan_once())
    m, v = desk.meta("a"), desk.of("a")
    assert m["camp"] == "one" and "#aaa #bbb" in m["title"] and "#aaa #bbb" in m["desc"] and "qa" not in m
    assert v["level"] == "green" and not v["why"] and v["hints"] == [NOTE[1]] and not v["qa"]
    assert verdict.ready(m, ui.qa_need(m))["ok"]
    assert ui.store.read_json(ui.LEGACY, {}) == {"cids": ["b"], "msg": {"7": 1}}
    assert not asyncio.run(verdict.scan_once())   # второй раз не трогает


def test_other_remarks_stay(desk):
    desk.put("a", [["short", "короче 15 с"], *TAGS], qa=["x"])
    asyncio.run(verdict.scan_once())
    assert desk.of("a")["why"] == ["короче 15 с"] and desk.of("a")["level"] == "yellow"
    assert desk.meta("a")["qa"] == ["короче 15 с"]


@pytest.mark.parametrize("probs,ai,camps", [
    ([["label", "нет надписи"], *TAGS], True, CAMPS),
    ([["forbid", "чужая"], *TAGS], True, CAMPS),
    (TAGS, False, CAMPS),
    (TAGS, True, {"two": CAMPS["two"]}),
    (TAGS, True, {**CAMPS, "copy": CAMPS["one"]}),
    ([["short", "короче"]], True, CAMPS)])
def test_not_sure_whose_clip(desk, monkeypatch, probs, ai, camps):
    monkeypatch.setattr(B, "get_camps", lambda uid: camps)
    desk.put("a", probs, ai=ai)
    assert not asyncio.run(verdict.scan_once())
    assert "camp" not in desk.meta("a") and desk.meta("a")["title"] == "Звонит"


@pytest.mark.parametrize("fresh", [True, False])
def test_approved_clip_goes_out_with_tags(desk, monkeypatch, tmp_path, fresh):
    ups = []
    res = {"ok": False, "problems": [p for _, p in TAGS], "codes": ["tag", "tag"], "ai": True}
    desk.put("a", TAGS, approved=True)
    if fresh:
        m = desk.meta("a")
        m.pop("pre")
        desk.add("a", **m)
    monkeypatch.setattr(ui.qa, "check", lambda f, e: res)
    monkeypatch.setattr(ui, "_plats", lambda m, c: ["yt"])
    monkeypatch.setattr(ui, "PUBLOG", tmp_path / "log")
    monkeypatch.setattr(ui.panel, "DAY", tmp_path / "day.json")

    def upload(*a, **k):
        ups.append(desk.meta("a"))
        return {"ok": False, "error": "x", "rights": "block", "rights_seen": "block"}
    monkeypatch.setattr(ui.ytupload, "upload", upload)
    asyncio.run(ui._publish(desk.bot, "a", OWNER))
    assert len(ups) == 1 and "#aaa #bbb" in ups[0]["title"] and ups[0]["qa_ok"]


def _act(desk, cid="a"):
    async def go(c):
        r = await c.post("/api/act", json={"id": cid, "do": "fix"}, headers={"X-Init": sign()})
        return r.status, await r.json()
    return web(desk, go)


def test_button_adds_tags_when_video_was_not_seen(desk):
    desk.put("a", TAGS, ai=False)
    assert cards.info("a", desk.meta("a"))["fix"] == "tags"
    code, r = _act(desk)
    assert code == 200 and "дописаны" in r["say"] and r["clip"]["fix"] == "" and r["clip"]["video"]
    assert r["clip"]["level"] == "yellow" and "не удалось" in r["clip"]["why"][0]
    assert "#aaa" in desk.meta("a")["title"] and "_ts" not in desk.meta("a")


def test_button_recuts_same_piece_once(desk):
    desk.put("a", [["label", "нет надписи"]], camp="one", **SRC)
    assert cards.info("a", desk.meta("a"))["fix"] == "recut"
    code, r = _act(desk)
    job = B.queue._queue[0]
    assert code == 200 and job["url"] == SRC["src_url"] and job["uid"] == OWNER
    assert job["over"]["ranges"] == [[10.0, 40.0]] and job["over"]["camp_force"] == "one"
    assert job["over"]["_replace"]["key"] == SRC["key"] and (desk.out / "a.mp4").exists()
    assert r["clip"]["stop"] == cards.RECUTTING and not r["clip"]["fix"]
    assert _act(desk)[0] == 409 and B.queue.qsize() == 1
    with pytest.raises(cards.Refuse, match="перерезается"):
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"])
    job = B.queue.get_nowait()   # нарезка не удалась — решать снова можно
    assert not cards.info("a", desk.meta("a"))["stop"]
    B.STATE["job"] = job
    assert cards.info("a", desk.meta("a"))["stop"]


def test_two_taps_make_one_job(desk):
    desk.put("a", [["label", "нет надписи"]], **SRC)

    async def slow(*a, **k):
        await asyncio.sleep(0.05)
        return SimpleNamespace(message_id=1)
    desk.bot.send_message = slow

    async def go():
        return await asyncio.gather(cards.fix(desk.bot, "a", OWNER), cards.fix(desk.bot, "a", OWNER), return_exceptions=True)
    got = asyncio.run(go())
    assert B.queue.qsize() == 1 and isinstance(got[1], cards.Refuse)
    assert "camp_force" not in B.queue._queue[0]["over"]


@pytest.mark.parametrize("probs,meta", [
    ([["label", "x"]], {}),                                          # исходника нет
    ([["label", "x"]], {**SRC, "key": "https://x/v"}),               # неизвестно, какой кусок
    ([["label", "x"]], {**SRC, "content": "movie", "chan": "kino"}),
    ([["kind", "x"], ["label", "y"]], SRC),
    ([["title", "x"]], SRC),
    ([["short", "x"]], SRC),
    ([["label", "x"]], {**SRC, "done": ["yt"], "only": ["ig"]}),     # уже вышел: перерезка удалила бы ролик с канала
    ([["label", "x"]], {**SRC, "yt_url": "https://youtu.be/abcdefghijk"}),
    ([], SRC)])
def test_nothing_to_offer(desk, probs, meta):
    desk.put("a", probs, **meta)
    assert cards.info("a", desk.meta("a"))["fix"] == ""
    assert _act(desk)[0] == 409 and not B.queue.qsize()


def test_button_in_chat(desk):
    desk.put("a", [*TAGS, NOTE], ai=False)
    x, says, edits = cards.info("a", desk.meta("a")), [], []
    assert "ui:card:fix:a" in [b.callback_data for r in cards.card_kb("a", x).inline_keyboard for b in r]
    assert "💡 ИИ заметил" in cards.card_text(x, 1)

    async def answer(text="", **k):
        says.append(text)

    async def edit(**k):
        edits.append(k["text"])
    c = SimpleNamespace(answer=answer, message=SimpleNamespace(chat=SimpleNamespace(id=OWNER), message_id=5, caption=None,
                                                               edit_text=edit))
    asyncio.run(cards.on_card(c, desk.bot, ["ui", "card", "fix", "a"]))
    assert "дописаны" in says[0] and "нет тега" not in edits[0]


def test_old_text_remarks_are_split_too(desk):
    desk.add("a", expect=EXP, qa=["короче 15 с", NOTE[1]])
    v = desk.of("a")
    assert v["why"] == ["короче 15 с"] and v["hints"] == [NOTE[1]]


def test_archive_keeps_streamer(desk, monkeypatch, tmp_path):
    monkeypatch.setattr(digest, "ARCHIVE", tmp_path / "arch")
    monkeypatch.setattr(digest, "INDEX", tmp_path / "arch" / "index.jsonl")
    monkeypatch.setattr(digest, "MARKS_OK_SINCE", 0)
    f = tmp_path / "r.mp4"
    for n, camp in enumerate(("one", "")):
        f.write_bytes(b"x" * (3 + n))
        digest.archive({"path": f, "title": f"К{n}", "content": "mlbb", "start": 0, "end": 20}, False, camp, OWNER)
    assert asyncio.run(ui.repost_old(desk.bot, OWNER, "game", "tt")) == 2
    got = {m["title"]: m for m in (json.loads(p.read_text()) for p in desk.out.glob("*.json"))}
    assert got["К0"]["camp"] == "one" and got["К0"]["uid"] == OWNER and "camp" not in got["К1"]
    assert got["К0"]["only"] == ["tt"] and "#aaa" in ui.qa_need(got["К0"])["title"]
    assert time.time() - digest._load()[0]["ts"] < 60


def test_replacement_is_not_taken_for_the_old_clip(desk):
    desk.put("a", [["label", "x"]], **SRC)
    _act(desk)
    B.queue._queue[0]["_replaced"] = True   # новый клип с тем же ключом уже пришёл
    assert not cards.info("a", desk.meta("a"))["stop"]


def test_recut_remembers_where_clip_already_went(desk):
    old = {**SRC, "replace": {"vid": "abcdefghijk"}, "skip": ["ig"], "done": ["yt", "tt"]}
    assert B.recut_over(old, "mlbb")["_replace"] == {"vid": "abcdefghijk", "key": SRC["key"], "chan": "game",
                                                     "skip": ["ig", "tt"]}


@pytest.mark.parametrize("who,camp,job_uid,force", [
    (8, "one", 8, "one"), (9, "one", OWNER, "one"), (8, "gone", 8, None)])
def test_recut_keeps_streamer_of_the_one_who_cut(desk, monkeypatch, who, camp, job_uid, force):
    monkeypatch.setattr(B, "get_camps", lambda uid: CAMPS if uid in (OWNER, 8) else {})
    desk.put("a", [["label", "x"]], camp=camp, uid=who, **SRC)
    assert _act(desk)[0] == 200
    job = B.queue._queue[0]
    assert job["uid"] == job_uid and job["over"].get("camp_force") == force


def test_clip_with_replacement_on_the_way_is_left_alone(desk):
    desk.put("a", TAGS, recut=True)
    assert not asyncio.run(verdict.scan_once()) and "camp" not in desk.meta("a")


def test_old_label_remark_survives_when_ai_is_down(desk):
    desk.put("a", TAGS, ai=False, qa=["на видео не видно «X»", "нет тега #aaa в названии"])
    assert cards.info("a", desk.meta("a"))["fix"] == ""
    assert any("не видно" in x for x in desk.of("a")["why"])


def test_outage_mark_does_not_become_a_ban(desk):
    desk.put("a", TAGS, only=["yt"])
    before = ui._want(desk.meta("a"), "game")
    asyncio.run(verdict.scan_once())
    assert desk.meta("a")["camp"] == "one" and ui._want(desk.meta("a"), "game") == before


def test_old_clip_is_not_published_during_recut(desk, monkeypatch):
    desk.put("a", [["label", "x"]], approved=True, qa_ok=True, **SRC)
    B.queue.put_nowait({"over": B.recut_over(desk.meta("a"), "mlbb")})
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: pytest.fail("вышел старый клип"))
    asyncio.run(ui._publish(desk.bot, "a", OWNER))
    assert desk.meta("a")["approved"] is False and (desk.out / "a.mp4").exists()


def test_no_publishing_while_recut_is_being_queued(desk):
    desk.put("a", [["label", "x"]], **SRC)
    cards.FIXING.add("a")
    with pytest.raises(cards.Refuse, match="перерезается"):
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"])


def test_fixed_clip_does_not_return_to_old_list(desk):
    desk.put("b", [["label", "x"]])
    ui.store.write_json(ui.LEGACY, {"cids": ["a", "b"], "msg": {}})
    desk.put("a")

    async def send(*a, **k):
        ui.legacy_forget("a")
        return SimpleNamespace(message_id=3)
    desk.bot.send_message = send
    asyncio.run(ui._legacy_hold(desk.bot, OWNER, "b", desk.meta("b")))
    assert ui.store.read_json(ui.LEGACY, {}) == {"cids": ["b"], "msg": {str(OWNER): 3}}
