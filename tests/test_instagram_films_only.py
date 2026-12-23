"""Правило владельца: в Instagram идут только фильмы, игры — никогда."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import cards, ui  # noqa: E402
from app import bot as B  # noqa: E402
from test_card_fix import SRC, TAGS, desk  # noqa: E402,F401
from test_mini_app import OWNER, app  # noqa: E402,F401

GAME = {"content": "mlbb", "chan": "game"}
FILM = {"content": "movie", "chan": "kino"}


@pytest.fixture(autouse=True)
def _no_upload(monkeypatch):
    monkeypatch.setattr(ui, "B", B)   # другие тесты подменяют его и не возвращают
    monkeypatch.setattr(ui.social, "upload", lambda *a, **k: pytest.fail("игра ушла в соцсеть"))
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: pytest.fail("игра ушла на YouTube"))


def _glob(monkeypatch, **g):
    monkeypatch.setattr(B, "get_global", lambda: {"sched": "waves", "yt_mode": "button", **g})


@pytest.mark.parametrize("only,plats,want", [
    (None, ["yt", "ig"], ["yt"]), (None, ["ig"], ["yt"]), (["ig"], ["yt"], []), (["ig", "tt"], ["yt"], ["tt"]),
    (["yt", "ig"], ["yt"], ["yt"])])
def test_game_never_wants_instagram(monkeypatch, only, plats, want):
    _glob(monkeypatch, platforms=plats, platforms_kino=["yt", "ig"])
    m = {**GAME, **({"only": only} if only else {})}
    assert ui._want(m, "game") == want and "ig" not in ui._plats(m, "game") + ui._side_left(m)
    assert not ui.can_ig(m, "game")
    assert ui._want(FILM, "kino") == ["yt", "ig"] and ui.can_ig(FILM, "kino")


def test_copy_for_instagram_goes_nowhere(desk):  # noqa: F811
    """Копия уже выходила на YouTube: второй раз туда не идёт, а файл остаётся."""
    desk.put("a", [], only=["ig"], approved=True, qa_ok=True)
    ui._q_save([["a", OWNER]])
    asyncio.run(ui._publish(desk.bot, "a", OWNER))
    assert ui._q() == [] and (desk.out / "a.mp4").exists() and (desk.out / "a.json").exists()
    ui._q_save([["a", OWNER]])
    asyncio.run(ui._dispatch())
    assert ui._q() == [] and (desk.out / "a.mp4").exists()
    asyncio.run(ui.pub_enqueue(desk.bot, "a", OWNER, silent=True))
    assert ui._q() == []


@pytest.mark.parametrize("where", ["done", "skip"])
@pytest.mark.parametrize("tt", ["on", ""])
def test_tiktok_is_done_and_youtube_is_not_allowed(desk, monkeypatch, where, tt):
    """Кампания «Instagram и TikTok»: в TikTok клип вышел, Instagram не для игр — на YouTube он не уходит."""
    _glob(monkeypatch, tt_on=tt)
    desk.put("a", [], only=["ig", "tt"], camp="one", approved=True, qa_ok=True, **{where: ["tt"]})
    assert ui.nowhere(desk.meta("a")) and not ui.to_yt(desk.meta("a"), "game")
    ui._q_save([["a", OWNER]])
    asyncio.run(ui._publish(desk.bot, "a", OWNER))
    assert ui._q() == [] and (desk.out / "a.mp4").exists()


def test_copy_does_not_ask_for_a_decision(desk):  # noqa: F811
    desk.put("a", TAGS, only=["ig"])
    desk.put("c", TAGS, only=["ig"], camp="one")                              # копия с кампанией
    desk.put("d", [], only=["ig"], camp="one", done=["yt"], key="k", approved=True)   # ждал Instagram после YouTube
    desk.put("b", TAGS)
    assert [c for c, _, _ in ui.ready_clips()] == ["b"] and [c for c, _ in cards.pending()] == ["b"]


def test_instagram_only_campaign_is_explained(desk):  # noqa: F811
    desk.put("a", [["label", "x"]], only=["ig"], camp="one", **SRC)
    assert [(c, s) for c, _, s in ui.ready_clips()] == [("a", "ask")]
    info = cards.info("a", desk.meta("a"))
    assert "только Instagram" in info["stop"] and not info["fix"]
    with pytest.raises(cards.Refuse):
        cards.decide(desk.bot, "a", "yes", OWNER, desk.of("a")["key"])


def test_buttons_are_gone_and_old_ones_refuse(desk, monkeypatch):  # noqa: F811
    desk.put("a", [], **SRC)
    _glob(monkeypatch, platforms=["yt", "ig"], platforms_kino=["yt", "ig"])
    assert "игры → YouTube\n" in ui.pub_view()[0]
    data = [b.callback_data for v in (ui.repost_view(), ui.pub_view()) for r in v[1].inline_keyboard for b in r]
    assert {"ui:repost_go:kino:ig", "ui:repost_go:game:tt", "ui:platk:ig", "ui:plat:tt"} <= set(data)
    assert not {"ui:repost_go:game:ig", "ui:plat:ig"} & set(data)
    assert all("ig:" not in b.callback_data for b in B.details_row("a"))
    assert asyncio.run(ui.repost_old(desk.bot, OWNER, "game", "ig")) == 0
    said, saved = [], []
    monkeypatch.setattr(B, "set_setting", lambda *a: saved.append(a))

    async def answer(text="", **k):
        said.append(text)

    async def show(*a, **k):
        pass
    monkeypatch.setattr(ui, "show", show)
    for d in ("ui:ig:a", "ui:plat:ig", "ui:repost_go:game:ig"):
        c = SimpleNamespace(data=d, from_user=SimpleNamespace(id=OWNER), answer=answer,
                            message=SimpleNamespace(chat=SimpleNamespace(id=OWNER)))
        asyncio.run(ui.on_ui(c, desk.bot))
    assert said == [ui.NO_GAME_IG] * 3 and not saved
    assert json.loads((desk.out / "a.json").read_text()).get("skip") is None and len(list(desk.out.glob("*.mp4"))) == 1
