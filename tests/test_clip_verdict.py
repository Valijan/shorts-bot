"""Оценка клипа до решения: уровни, проверка заранее, память о правах по фильмам."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app import bot as B
from app import cards, ui, verdict
from test_mini_app import OWNER, app  # noqa: F401
from test_publishing_recovery import box  # noqa: F401

FILM = {"content": "movie", "chan": "kino", "title": "Сцена | Старый фильм #кино"}
GOOD = {"ok": True, "problems": [], "codes": [], "ai": True}


def bad(code, text="плохо", ai=True):
    return {"ok": False, "problems": [text], "codes": [code], "ai": ai}


@pytest.fixture
def desk(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(verdict.cfg, "LLM_ON", True)

    def add(cid, res=GOOD, **meta):
        app.add(cid, **{"expect": {"content": "mlbb"}, **meta})
        if res:
            app.add(cid, **{"expect": {"content": "mlbb"}, **meta, "pre": verdict.pack(ui.qa_need(app.meta(cid)), res)})
    app.put, app.of = add, lambda c: verdict.of(c, app.meta(c))
    return app


@pytest.mark.parametrize("meta,res,level,text", [
    ({}, GOOD, "green", ""),
    ({}, None, "wait", ""),
    ({}, bad("label"), "red", "плохо"),
    ({}, bad("tag"), "red", "плохо"),
    ({}, bad("forbid"), "red", "плохо"),
    ({}, bad("file", ai=False), "red", "плохо"),
    ({}, bad("mute"), "yellow", "плохо"),
    ({}, bad("mute", ai=False), "wait", "плохо"),
    ({"adult": True, "reasons": ["мат в речи (4)"], "swear": 4}, GOOD, "yellow", "18+"),
    ({"swear": 1}, GOOD, "yellow", "не запикан"),
    ({"music": True}, GOOD, "yellow", "музыку"),
    ({"risk": "high"}, GOOD, "yellow", "часто"),
    ({"rights": "claim", "qa": ["YouTube нашёл чужой контент"]}, GOOD, "yellow", "правообладателю"),
    ({"rights": "block", "qa": ["x"]}, GOOD, "red", "заблокирует"),
    ({"qa": ["старое замечание"]}, None, "wait", "старое"),
    ({"qa": ["старое замечание"]}, GOOD, "green", ""),
    ({"qa": ["«Брат» в списке /banfilm"]}, GOOD, "green", ""),   # запрет уже сняли
    ({**FILM, "title": "Сцена | Брат #кино"}, GOOD, "red", "/banfilm")])
def test_levels(desk, meta, res, level, text):
    desk.put("a", res, **meta)
    v = desk.of("a")
    assert v["level"] == level and text in " ".join(v["why"]) and (level != "green" or not v["why"])
    assert len(v["why"]) <= 1


def test_worst_reason_first(desk):
    desk.put("a", bad("label", "нет надписи"), swear=2)
    v = desk.of("a")
    assert v["level"] == "red" and v["why"][0] == "нет надписи" and len(v["why"]) == 2


def test_film_memory(desk, monkeypatch):
    desk.put("a", **FILM)
    m = desk.meta("a")
    assert desk.of("a")["level"] == "green"
    verdict.note_rights("x1", m, "clean")
    verdict.note_rights("x2", m, "")   # ответа не было
    assert desk.of("a")["level"] == "green"
    verdict.note_rights("x3", m, "claim")
    assert desk.of("a")["level"] == "yellow" and "1 из 2" in desk.of("a")["why"][0]
    for _ in range(2):   # один клип — один ответ
        verdict.note_rights("x4", {**m, "title": "Другая | СТАРЫЙ  фильм #shorts"}, "block")
    assert desk.of("a")["level"] == "red" and "1 из 3" in desk.of("a")["why"][0]
    assert not verdict.of("b", {**m, "title": "Сцена | Старый фильм 2"})["why"]
    d = json.loads(verdict.FILMS.read_text(encoding="utf-8"))
    d["старый фильм"]["x4"][1] -= 200 * 86400
    verdict.FILMS.write_text(json.dumps(d), encoding="utf-8")
    assert desk.of("a")["level"] == "yellow"


def test_red_needs_confirmation(desk):
    desk.put("a", bad("label", "нет надписи"))

    async def go():
        with pytest.raises(cards.Refuse, match="Нельзя"):
            cards.decide(desk.bot, "a", "yes", OWNER)
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"])
        await asyncio.sleep(0.15)
    asyncio.run(go())
    assert desk.meta("a")["qa_ok"] and ui._q()


@pytest.mark.parametrize("res,seen", [(None, True), (GOOD, True), (bad("mute"), False)])
def test_check_is_skipped_only_for_remarks_owner_saw(desk, res, seen):
    desk.put("a", res)

    async def go():
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"] if seen else "old")
        await asyncio.sleep(0.15)
    asyncio.run(go())
    assert desk.meta("a")["approved"] and "qa_ok" not in desk.meta("a")


def test_background_check(desk, monkeypatch):
    seen, res = [], [bad("mute", ai=False)]
    monkeypatch.setattr(verdict.qa, "check", lambda f, e: seen.append(f.stem) or res[0])
    desk.put("a", None)
    B.STATE["job"] = {"x": 1}
    assert not asyncio.run(verdict.scan_once()) and not seen   # нарезке не мешаем
    B.STATE["job"] = None
    assert asyncio.run(verdict.scan_once()) and desk.of("a")["level"] == "wait"
    assert not asyncio.run(verdict.scan_once())   # повтор не сразу
    monkeypatch.setattr(verdict, "PAUSE", -1)
    asyncio.run(verdict.scan_once())
    asyncio.run(verdict.scan_once())
    assert not asyncio.run(verdict.scan_once()) and len(seen) == 3
    v = desk.of("a")
    assert v["level"] == "yellow" and "не удалось" in " ".join(v["why"])


def test_deleted_clip_does_not_come_back(desk, monkeypatch):
    desk.put("a", None)
    monkeypatch.setattr(verdict.qa, "check", lambda f, e: (desk.out / "a.json").unlink() or GOOD)
    asyncio.run(verdict.scan_once())
    assert not (desk.out / "a.json").exists()


def test_new_streamer_tag_means_new_check(desk, monkeypatch):
    tags = ["#old"]
    monkeypatch.setattr(B, "get_camps", lambda uid: {"c": {"tags": tags[0], "label": "X"}})
    desk.put("a", camp="c", title="Камбэк")
    exp = ui.qa_need(desk.meta("a"))
    assert "#old" in exp["title"] and desk.meta("a")["title"] == "Камбэк"   # бот допишет тег сам — это не замечание
    assert desk.of("a")["level"] == "green" and verdict.ready(desk.meta("a"), exp)
    tags[0] = "#new"
    assert desk.of("a")["level"] == "wait" and not verdict.ready(desk.meta("a"), ui.qa_need(desk.meta("a")))


def _publish(box, monkeypatch, meta, res):  # noqa: F811
    checks, ups = [], []
    monkeypatch.setattr(ui.qa, "check", lambda f, e: checks.append(1) or GOOD)
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: ups.append(1) or res)
    monkeypatch.setattr(ui, "_plats", lambda m, c: ["yt"])
    monkeypatch.setattr(ui, "_give_back", lambda c: None)
    monkeypatch.setattr(ui.B, "film_banned", lambda t: "", raising=False)
    ui.B.recut_row = lambda cid: []
    box.add("k", {**FILM, "expect": {"content": "movie"}, "approved": True, **meta})
    asyncio.run(ui._publish(box.bot, "k", 1))
    return len(checks), len(ups)


def test_ready_result_is_not_checked_twice(box, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(verdict, "FILMS", tmp_path / "films.json")
    exp = {"content": "movie", "title": FILM["title"], "desc": ""}
    res = {"ok": False, "error": "x", "rights": "block", "rights_seen": "block"}
    assert _publish(box, monkeypatch, {"pre": verdict.pack(exp, GOOD)}, res) == (0, 1)
    assert json.loads(verdict.FILMS.read_text(encoding="utf-8"))["старый фильм"]["k"][0] == "block"
    assert _publish(box, monkeypatch, {"pre": verdict.pack({**exp, "title": "x"}, GOOD)}, res) == (1, 1)
    assert _publish(box, monkeypatch, {"pre": verdict.pack(exp, bad("label"))}, res) == (0, 0)
    assert _publish(box, monkeypatch, {"pre": verdict.pack(exp, {**GOOD, "ai": False})}, res) == (1, 1)


def test_red_in_chat_asks_first(desk):
    desk.put("a", bad("label"))
    kbs, caps, says = [], [], []

    async def ans(*a, **k):
        says.append(a)

    async def edit(caption, reply_markup):
        caps.append(caption)
        kbs.append([b.callback_data for r in reply_markup.inline_keyboard for b in r])

    async def go():
        x = cards.info("a", dict(cards.pending())["a"])
        assert cards.card_kb("a", x).inline_keyboard[0][0].callback_data.startswith("ui:card:sure:a")
        c = SimpleNamespace(answer=ans, message=SimpleNamespace(chat=SimpleNamespace(id=OWNER), message_id=1, caption="", edit_caption=edit))
        await cards.on_card(c, desk.bot, ["ui", "card", "sure", "a", x["key"]])
        assert not cards.HOLD and kbs[0][0] == f"ui:card:yes:a:{x['key']}" and len(kbs[0][0].encode()) <= 64
        await cards.on_card(c, desk.bot, kbs[0][0].split(":"))
        assert cards.HOLD
        cards.undo("a")
        # оценка сменилась, пока карточка висела: сначала показываем новые причины
        desk.put("a", bad("forbid", "чужая надпись"))
        for act in ("sure", "yes"):
            await cards.on_card(c, desk.bot, ["ui", "card", act, "a", x["key"]])
            assert not cards.HOLD and "чужая надпись" in caps[-1] and kbs[-1][0].startswith("ui:card:sure:a") and says[-1]
    asyncio.run(go())


def test_long_list_of_reasons_fits_caption():
    x = {"title": "Т" * 300, "name": "К", "when": "", "level": "red", "why": ["п" * 300] * 9, "hints": ["ИИ заметил: " + "п" * 400],
         "stop": ""}
    t = cards.card_text(x, 5)
    assert len(t) < 1024 and "и ещё 3" in t


def test_unknown_films_share_no_memory(desk):
    for kind in ("Фильм", "Сериал"):
        desk.put("a", content="movie", chan="kino", title=f"Сцена | {kind} #movies")
        verdict.note_rights("x", desk.meta("a"), "block")
        assert desk.of("a")["level"] == "green"


def test_background_check_keeps_order(desk, monkeypatch):
    monkeypatch.setattr(verdict.qa, "check", lambda f, e: GOOD)
    for i, c in enumerate("abc"):
        desk.put(c, None, made=1000 + i)
    want = [c for c, _ in cards.pending()]
    assert want == ["c", "b", "a"]
    while asyncio.run(verdict.scan_once()):
        assert [c for c, _ in cards.pending()] == want


def test_cards_off_no_background_check(desk, monkeypatch):
    desk.put("a", None)
    monkeypatch.setattr(cards, "on", lambda: False)
    monkeypatch.setattr(verdict.qa, "check", lambda f, e: pytest.fail("лишний запрос к ИИ"))
    assert not asyncio.run(verdict.scan_once())


def test_claim_is_accepted_before_check_ends(desk):
    desk.put("a", None, rights="claim")

    async def go():
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"])
        await asyncio.sleep(0.15)
    asyncio.run(go())
    m = desk.meta("a")
    assert m["rights_ok"] and "rights" not in m and "qa_ok" not in m


def test_red_says_check_is_not_over(desk):
    desk.put("a", bad("tag", ai=False))
    assert desk.of("a")["level"] == "red" and "ещё идёт" in desk.of("a")["why"][-1]


def test_busy_file_is_deleted_later(desk, monkeypatch):
    desk.put("a")
    real, fails, wait = ui.Path.unlink, [], ui.time.sleep

    def unlink(self, missing_ok=False):
        if self.suffix == ".mp4" and not fails:
            fails.append(1)
            raise PermissionError
        real(self, missing_ok=missing_ok)
    monkeypatch.setattr(ui.Path, "unlink", unlink)
    ui.drop_files("a")
    assert not (desk.out / "a.json").exists()
    for _ in range(50):
        if not (desk.out / "a.mp4").exists():
            break
        wait(0.05)
    assert fails and not (desk.out / "a.mp4").exists()


def test_what_cutting_tells_about_clip(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "OUTBOX", tmp_path / "o")
    monkeypatch.setattr(B, "get_global", lambda: {"yt_mode": "button"})
    monkeypatch.setattr(B.ytupload, "available", lambda: True)
    monkeypatch.setattr(B.cfg, "LLM_ON", False)
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")

    def cut(content, censor):
        r = {"path": str(f), "start": 0, "end": 20, "content": content, "text": "Т", "applied": {"music": "к фильму"}}
        A = {"segments": [{"s": 1, "e": 2, "t": "пиздец"}], "film_risk": "medium"}
        cid = B.yt_prepare(r, A, {**B.DEFAULTS, "content": content, "censor": censor})["id"]
        return json.loads((tmp_path / "o" / f"{cid}.json").read_text())
    m = cut("movie", "games")
    assert (m.get("risk"), m.get("swear"), m.get("music")) == ("medium", 1, True)
    m = cut("mlbb", "games")
    assert "risk" not in m and "swear" not in m
    r = {"path": str(f), "start": 0, "end": 20, "content": "movie", "text": "Т", "applied": {"track": "песня"}}
    cid = B.yt_prepare(r, {"segments": []}, {**B.DEFAULTS, "content": "movie"})["id"]
    assert json.loads((tmp_path / "o" / f"{cid}.json").read_text())["music"]   # музыка в эдите про героя
    assert time.time() - m["made"] < 60
