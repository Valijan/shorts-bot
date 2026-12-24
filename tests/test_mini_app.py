"""Мини-приложение: чужих не пускает, решения можно отменить, порядок выхода меняется вручную."""
import asyncio
import hashlib
import hmac
import json
import re
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import bot as B
from app import cards, panel, pubsched, tunnel, ui, verdict, webapp

TOKEN, OWNER = "1:test", 7


def sign(uid=OWNER, token=TOKEN, age=0, **more):
    d = {"auth_date": str(int(time.time() - age)), "user": json.dumps({"id": uid}), "query_id": "q", **more}
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    d["hash"] = hmac.new(key, "\n".join(f"{k}={d[k]}" for k in sorted(d)).encode(), hashlib.sha256).hexdigest()
    return urlencode(d)


class Bot:
    def __init__(self):
        self.sent, self.gone, self.edits, self.n = [], [], [], 0

    async def send_message(self, chat, text, **k):
        self.n += 1
        self.sent.append(text)
        return SimpleNamespace(message_id=self.n)

    async def send_video(self, chat, f, caption="", **k):
        return await self.send_message(chat, caption)

    async def delete_message(self, chat, mid):
        self.gone.append(mid)

    async def edit_message_text(self, text, **k):
        self.edits.append(text)


@pytest.fixture
def app(monkeypatch, tmp_path):
    out = tmp_path / "outbox"
    out.mkdir()
    glob = {"waves": "1200-1900", "wave_n": 2, "wave_gap": 20}
    monkeypatch.setattr(ui, "B", B)
    monkeypatch.setattr(B, "OUTBOX", out)
    monkeypatch.setattr(B, "get_global", lambda: glob)
    monkeypatch.setattr(B, "film_bans", lambda: ["Брат"])
    monkeypatch.setattr(B, "YTQ", asyncio.Queue())
    monkeypatch.setitem(B.STATE, "job", None)
    for n in ("PUBQ", "RETRYQ", "SCHED_NEXT", "BROKEN"):
        monkeypatch.setattr(ui, n, tmp_path / n)
    monkeypatch.setattr(cards, "FEED", tmp_path / "feed.json")
    monkeypatch.setattr(verdict, "FILMS", tmp_path / "films.json")
    monkeypatch.setattr(B, "get_settings", lambda uid: dict(B.DEFAULTS))
    monkeypatch.setattr(B, "get_camps", lambda uid: {})
    monkeypatch.setattr(cards, "HOLD", {})
    monkeypatch.setattr(cards, "DIRTY", {})
    monkeypatch.setattr(cards, "HOLD_S", 0.05)
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: 0)
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: False)
    monkeypatch.setattr(ui.ytupload, "needs_verify", lambda ch: False)
    monkeypatch.setattr(ui.cfg, "ALLOWED_USERS", {OWNER})
    now = ui.now_local().replace(hour=10, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(ui, "now_local", lambda: now)

    def add(cid, queued=False, **meta):
        (out / f"{cid}.mp4").write_bytes(b"0123456789")
        (out / f"{cid}.json").write_text(json.dumps({"title": cid, "chan": "game", "content": "mlbb", "adult": False,
                                                     "approved": queued, **meta}))
        if queued:
            ui._q_save(ui._q() + [[cid, OWNER]])
    return SimpleNamespace(out=out, glob=glob, add=add, bot=Bot(), ids=lambda: [x[0] for x in ui.chan_queue("game")],
                           meta=lambda c: json.loads((out / f"{c}.json").read_text()))


def web(app, go):
    async def run():
        async with TestClient(TestServer(webapp.make_app(app.bot, TOKEN))) as c:
            return await go(c)
    return asyncio.run(run())


@pytest.mark.parametrize("init", ["", "мусор", "hash=", sign(uid=8), sign(token="2:x"), sign(age=90000), sign(age=-4000),
                                  sign().replace("%3A+7", "%3A+8"), sign() + "&auth_date=1"])
def test_strangers_get_nothing(app, init):
    app.add("secret1")

    async def go(c):
        h = {"X-Init": init.encode("utf-8").decode("latin1")}
        for r in (await c.get("/api/cards", headers=h), await c.get("/api/plan", headers=h),
                  await c.post("/api/act", headers=h, json={"id": "secret1", "do": "no"})):
            assert r.status == 403 and not await r.text()
    web(app, go)
    assert not cards.HOLD


def test_empty_token_lets_nobody_in():
    assert webapp.user_of(sign(token=""), "") == 0


def test_owner_sees_clip_and_video_only_by_signed_link(app):
    app.add("a1")

    async def go(c):
        h = {"X-Init": sign()}
        d = await (await c.get("/api/cards", headers=h)).json()
        url = d["clips"][0]["video"]
        r = await c.get(url, headers={"Range": "bytes=2-4"})
        assert (r.status, await r.read()) == (206, b"234")
        assert (await c.get("/f/a1.mp4")).status == 403
        assert (await c.get(url.replace("a1.mp4", "b2.mp4"))).status == 403
        for bad in ("a1.json", "..%2F..%2F.env", "x.mp4"):
            assert (await c.get(webapp.link(bad))).status in (403, 404)
        exp = int(time.time()) - 1
        assert (await c.get(f"/f/a1.mp4?e={exp}&s={webapp._sig('a1.mp4', exp)}")).status == 403
        page = await c.get("/")
        assert "a1" not in re.sub(r'nonce="[^"]*"', "", await page.text()) and "{{" not in await page.text()
        for body in ({"id": "../x", "do": "no"}, {"id": "a1", "do": "boom"}, {"id": "a1"}, [1]):
            assert (await c.post("/api/act", headers=h, json=body)).status == 400
    web(app, go)


def test_delete_can_be_undone_then_happens(app):
    app.add("a")

    async def go():
        cards.decide(app.bot, "a", "no", OWNER)
        assert not cards.pending() and (app.out / "a.mp4").exists()
        cards.undo("a")
        await asyncio.sleep(0.15)
        assert (app.out / "a.mp4").exists() and [c for c, _ in cards.pending()] == ["a"]
        cards.decide(app.bot, "a", "no", OWNER)
        await asyncio.sleep(0.15)
        with pytest.raises(cards.Refuse):
            cards.undo("a")
    asyncio.run(go())
    assert not list(app.out.iterdir())


def test_yes_puts_in_queue_and_accepts_notes(app):
    app.add("a", qa=["тихо"], rights="claim", expect={"content": "mlbb"})
    exp = ui.qa_need(app.meta("a"))
    app.add("a", qa=["тихо"], rights="claim", expect={"content": "mlbb"}, pre=verdict.pack(exp, {"ok": True, "ai": True}))

    async def go():
        key = verdict.of("a", app.meta("a"))["key"]
        cards.decide(app.bot, "a", "yes", OWNER, key)
        with pytest.raises(cards.Refuse):
            cards.decide(app.bot, "a", "yes", OWNER, key)
        await asyncio.sleep(0.15)
    asyncio.run(go())
    m = app.meta("a")
    assert ui._q() == [["a", OWNER]] and m["approved"] and m["qa_ok"] and m["rights_ok"] and not app.bot.sent


def test_clip_decided_in_chat_meanwhile_is_left_alone(app):
    app.add("a")

    async def go():
        cards.decide(app.bot, "a", "no", OWNER)
        await ui.pub_enqueue(app.bot, "a", OWNER, silent=True)
        await asyncio.sleep(0.15)
    asyncio.run(go())
    assert (app.out / "a.mp4").exists() and app.ids() == ["a"]


@pytest.mark.parametrize("meta", [{"rights": "block"}, {"content": "movie", "chan": "kino", "title": "Сцена | Брат #кино"}])
def test_blocked_clip_cannot_be_published(app, meta):
    app.add("a", **meta)
    assert cards.info("a", app.meta("a"))["stop"]
    with pytest.raises(cards.Refuse):
        cards.decide(app.bot, "a", "yes", OWNER)


def test_maybe_published_clip_is_decided_in_chat(app):
    app.add("a", yt_sent=True)
    assert cards.pending() == []


def test_plan_times_match_schedule_and_show_free_places(app):
    for i, c in enumerate("abc"):
        app.add(c, True, made=100 - i)
    p = cards.plan()
    game = [x for x in p["items"] if x["chan"] == "game"]
    assert [(x["id"], x["time"]) for x in game] == [("a", "12:00"), ("b", "12:20"), ("c", "19:00")]
    assert [ui.eta("game", i) for i in (1, 2, 3)] == ["12:00", "12:20", "19:00"]
    assert (game[0]["up"], game[0]["down"], game[2]["down"]) == (False, True, False)
    assert [(f["day"], f["time"], f["n"]) for f in p["free"] if f["chan"] == "game"] == \
        [("Сегодня", "19:20", 1), ("Завтра", "12:00", 2), ("Завтра", "19:00", 2)]
    app.glob["pause_game"] = "on"
    p = cards.plan()
    assert all(x["why"] == "канал на паузе" and not x["time"] for x in p["items"]) and p["hold"][0]["chan"] == "game"


def test_move_swaps_neighbours_and_keeps_fresh_first(app):
    for i, c in enumerate("abc"):
        app.add(c, True, made=100 - i)
    cards.move("c", -1)
    assert app.ids() == ["a", "c", "b"]
    cards.move("c", -1)
    assert app.ids() == ["c", "a", "b"]
    app.add("new", True, made=200)   # свежий клип по-прежнему выходит первым
    assert app.ids() == ["new", "c", "a", "b"]
    cards.move("c", 1)
    assert app.ids() == ["new", "a", "c", "b"]
    with pytest.raises(cards.Refuse):
        cards.move("b", 1)


def test_scene_parts_keep_their_order(app):
    app.add("p1", True, made=100, series="s", part=1)
    app.add("p2", True, made=99, series="s", part=2)
    with pytest.raises(cards.Refuse, match="по порядку"):
        cards.move("p2", -1)
    assert not next(x for x in cards.plan()["items"] if x["id"] == "p2")["up"]


def test_take_off_returns_clip_to_decisions(app):
    app.add("a", True, made=1)
    cards.take_off("a")
    assert ui._q() == [] and [c for c, _ in cards.pending()] == ["a"] and (app.out / "a.mp4").exists()
    app.add("b", True)
    ui.PUBLISHING["cid"] = "b"
    try:
        for f in (lambda: cards.take_off("b"), lambda: cards.move("b", 1)):
            with pytest.raises(cards.Refuse, match="выкладывается"):
                f()
    finally:
        ui.PUBLISHING["cid"] = None


def test_new_clip_is_still_checked_before_publishing(app):
    app.add("a", expect={"label": "x"})   # проверка идёт перед выкладкой, замечаний владелец ещё не видел

    async def go():
        cards.decide(app.bot, "a", "yes", OWNER)
        await asyncio.sleep(0.15)
    asyncio.run(go())
    assert app.meta("a")["approved"] and "qa_ok" not in app.meta("a")


def test_scene_order_survives_moves_around_it(app):
    app.add("s1", True, made=100, series="s", part=1)
    app.add("s2", True, made=100, series="s", part=2)
    app.add("a", True, made=50)
    cards.move("a", -1)
    app.add("s3", True, made=100, series="s", part=3)
    got = app.ids()
    assert [c for c in got if c[0] == "s"] == ["s1", "s2", "s3"]
    cards.move("s2", -1) if got.index("s2") - got.index("s1") > 1 else None
    cards.take_off("s1")
    m = app.meta("s1")
    app.add("s1", True, **{k: v for k, v in m.items() if k not in ("title", "chan", "content", "adult", "approved")})
    assert [c for c in app.ids() if c[0] == "s"] == ["s1", "s2", "s3"]


def test_every_move_moves(app):
    for c in "abc":
        app.add(c, True, made=100)   # одинаковое время: порядок держался только на очереди
    for c, step, want in (("c", -1, "acb"), ("c", -1, "cab"), ("a", 1, "cba"), ("c", 1, "bca")):
        cards.move(c, step)
        assert "".join(app.ids()) == want
    cards.take_off("c")
    ui._q_save(ui._q() + [["c", OWNER]])
    before = app.ids()
    cards.move(before[-1], -1)
    assert app.ids() == [before[0], before[2], before[1]]


def test_bulk_button_does_not_cancel_fresh_delete(app, monkeypatch):
    app.add("a")
    monkeypatch.setitem(cards.HOLD, "a", {"act": "no"})
    put = []

    async def enq(bot, cid, *a, **k):
        put.append(cid)

    async def none(*a, **k):
        pass
    monkeypatch.setattr(ui, "pub_enqueue", enq)
    monkeypatch.setattr(ui, "show", none)
    c = SimpleNamespace(data="ui:q_pub", answer=none, from_user=SimpleNamespace(id=OWNER),
                        message=SimpleNamespace(chat=SimpleNamespace(id=OWNER), message_id=1))
    asyncio.run(ui.on_ui(c, app.bot))
    assert put == []


def test_later_in_chat_goes_on_from_the_same_place(app):
    for i, n in enumerate("abc"):
        app.add(n)
    ids = [c for c, _ in cards.pending()]

    async def none(*a, **k):
        pass

    async def go():
        for act, cid in (("next", ids[0]), ("yes", ids[1])):
            await cards.on_card(SimpleNamespace(answer=none, message=SimpleNamespace(
                chat=SimpleNamespace(id=OWNER), message_id=1)), app.bot, ["ui", "card", act, cid])
        assert ids[2] in app.bot.sent[-1]
        cards.undo(ids[1])
    asyncio.run(go())


def test_limit_is_named_in_plan(app, monkeypatch):
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: time.time() + 3600 if ch == "game" else 0)
    assert [h["chan"] for h in cards.plan()["hold"]] == ["game"]


def test_vanished_address_counts_as_dead(monkeypatch):
    import aiohttp

    class S:
        def get(self, *a, **k):
            raise aiohttp.ClientConnectorDNSError(SimpleNamespace(ssl=None, host="x", port=443, is_ssl=True), OSError("x"))
    seen = []

    async def vis(s, host):
        seen.append(host)
        return False
    monkeypatch.setattr(tunnel, "_visible", vis)
    assert asyncio.run(tunnel._ping(S(), "https://a-b.trycloudflare.com")) is False and seen == ["a-b.trycloudflare.com"]


def test_guest_without_chat_does_not_break_menu_button(monkeypatch):
    got = []

    class M:
        async def set_chat_menu_button(self, chat_id, menu_button):
            got.append(chat_id)
            if chat_id == 1:
                raise RuntimeError("chat not found")

    async def stop(_):
        if len(got) > 3 or got.count("tick") > 2:
            raise asyncio.CancelledError
        got.append("tick")
    monkeypatch.setattr(webapp.cfg, "ALLOWED_USERS", [1, 2])
    monkeypatch.setattr(webapp.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(webapp._menu(M()))
    assert [x for x in got if x != "tick"] == [1, 2]


def test_old_order_without_manual_moves_is_unchanged():
    m = {"a": {"camp": "x"}, "b": {}, "c": {}}
    made = {"a": 1, "b": 2, "c": 3}
    assert [x[0] for x in pubsched.order([["b"], ["c"], ["a"]], m.get, made.get)] == ["a", "c", "b"]


def test_one_message_instead_of_a_pile(app):
    for c in "abc":
        app.add(c)
        cards.new_clip(OWNER)

    async def go():
        B.STATE["job"] = {"x": 1}
        await cards.feed_once(app.bot)
        assert not app.bot.sent   # нарезка ещё идёт
        B.STATE["job"] = None
        await cards.feed_once(app.bot)
        await cards.feed_once(app.bot)
        assert app.bot.sent == ["🎬 <b>Ждут решения: 3</b>\n⚪ 3"] and not app.bot.edits
        (app.out / "a.json").unlink()
        await cards.feed_once(app.bot)
        assert app.bot.edits == ["🎬 <b>Ждут решения: 2</b>\n⚪ 2"]
        app.add("d")
        cards.new_clip(OWNER)
        await cards.feed_once(app.bot)
        assert len(app.bot.sent) == 2 and app.bot.gone == [1]
        for c in "bcd":
            (app.out / f"{c}.json").unlink()
        await cards.feed_once(app.bot)
        assert app.bot.gone == [1, 2]
    asyncio.run(go())


def test_old_view_and_groups_get_every_clip(app):
    assert cards.for_chat(OWNER) and not cards.for_chat(-100) and not cards.for_chat(8)
    app.glob["cards"] = "off"
    assert not cards.for_chat(OWNER)


def test_without_tunnel_clips_are_decided_in_chat(app):
    app.add("a")
    app.add("b", rights="block")

    async def go():
        await cards.chat_card(app.bot, OWNER)
        assert "Осталось: 2" in app.bot.sent[-1]
        await cards.chat_card(app.bot, OWNER, 1, cards.pending()[1][0])
        assert "Осталось: 1" in app.bot.sent[-1] and app.bot.gone == [1]
    asyncio.run(go())
    assert cards.app_btn() is None


def test_button_follows_new_address_and_is_hidden_in_groups(app, monkeypatch):
    monkeypatch.setitem(tunnel.STATE, "url", "https://a-b.trycloudflare.com")
    one = cards.feed_view(1)
    monkeypatch.setitem(tunnel.STATE, "url", "https://c-d.trycloudflare.com")
    two = cards.feed_view(1)
    assert one[0] == two[0] and panel.sig(*one) != panel.sig(*two)
    assert two[1].inline_keyboard[0][0].web_app.url == "https://c-d.trycloudflare.com/"
    left = panel.for_chat(-5, two[1]).inline_keyboard
    assert len(left) == 1 and left[0][0].callback_data == "ui:card"


def test_wrong_program_is_deleted_not_started(monkeypatch, tmp_path):
    import io
    exe = tmp_path / "cloudflared.exe"
    exe.write_bytes(b"bad")
    monkeypatch.setattr(tunnel, "EXE", exe)
    monkeypatch.setattr(tunnel.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"evil"))
    with pytest.raises(RuntimeError, match="сумма"):
        tunnel.ensure()
    assert not list(tmp_path.iterdir())


def test_tunnel_address_is_recognised():
    assert tunnel.URL_RE.search("|  https://one-two-three.trycloudflare.com  |")
    assert not tunnel.URL_RE.search("https://api.trycloudflare.com/tunnel")


def test_streamer_question_is_answered_in_the_app(app, monkeypatch, tmp_path):
    monkeypatch.setattr(B, "ASK_HOLD", tmp_path / "ask.json")
    monkeypatch.setattr(B, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(B, "queue", asyncio.Queue())
    monkeypatch.setattr(B, "get_camps", lambda uid: {"sme": {"name": "Smetanduck"}})
    job = {"type": "new", "src": "url", "url": "https://x/1", "chat_id": OWNER, "uid": OWNER, "status_id": 1}
    key = B._ask_save(job, "camp", 600, "Канал")
    alien = B._ask_save({**job, "uid": 8}, "camp", 600, "Чужое")

    async def go(c):
        h = {"X-Init": sign()}
        (q,) = (await (await c.get("/api/cards", headers=h)).json())["asks"]
        assert q["who"] == "Канал" and [o[0] for o in q["opts"]] == ["sme", "-"]
        assert (await c.post("/api/answer", headers={"X-Init": sign(uid=8)}, json={"id": key, "arg": "sme"})).status == 403
        for bad in ({"id": alien, "arg": "sme"}, {"id": key, "arg": "чужой"}):
            assert (await c.post("/api/answer", headers=h, json=bad)).status == 409
        assert (await c.post("/api/answer", headers=h, json={"id": key, "arg": "sme"})).status == 200
        assert (await c.post("/api/answer", headers=h, json={"id": key, "arg": "sme"})).status == 409
    web(app, go)
    assert [j["over"]["camp_force"] for j in B.queue._queue] == ["sme"]
