"""Живая Главная обновляется сама и не затирает открытый раздел; вышедшие клипы — одним сообщением за день."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram.exceptions import TelegramBadRequest  # noqa: E402

from app import panel  # noqa: E402


class Bot:
    def __init__(self):
        self.msgs, self.log, self.fail, self.n = {}, [], {}, 100

    async def send_message(self, chat, text, **k):
        self.n += 1
        self.msgs[self.n] = text
        self.log.append(("send", self.n))
        return SimpleNamespace(message_id=self.n, chat=SimpleNamespace(id=chat))

    async def edit_message_text(self, text, chat_id, message_id, **k):
        self.log.append(("edit", message_id))
        if message_id in self.fail or message_id not in self.msgs:
            raise TelegramBadRequest(method=None, message=self.fail.get(message_id, "message to edit not found"))
        self.msgs[message_id] = text

    async def pin_chat_message(self, chat, mid, **k):
        self.log.append(("pin", mid))

    async def delete_message(self, chat, mid):
        if "delete" in self.fail:
            raise RuntimeError
        self.msgs.pop(mid, None)


@pytest.fixture
def p(monkeypatch, tmp_path):
    monkeypatch.setattr(panel, "PANEL", tmp_path / "panel.json")
    monkeypatch.setattr(panel, "DAY", tmp_path / "day.json")
    monkeypatch.setattr(panel.cfg, "ALLOWED_USERS", {7})
    monkeypatch.setattr(panel, "INFLIGHT", set())
    for n in ("AWAY", "LAST", "RETRY_PIN"):
        monkeypatch.setattr(panel, n, {})
    bot, s = Bot(), {"text": "режу 10%"}
    return SimpleNamespace(bot=bot, s=s, view=lambda: (s["text"], None),
                           go=lambda: asyncio.run(panel.refresh(bot, lambda: (s["text"], None), 7)))


def _press(mid, data):
    async def handler(event, d):
        return "ok"
    ev = SimpleNamespace(data=data, message=SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=7)))
    assert asyncio.run(panel.nav(handler, ev, {})) == "ok"


def _open(p):
    async def answer(text, **k):
        return await p.bot.send_message(7, text)
    asyncio.run(panel.open_home(SimpleNamespace(answer=answer, bot=p.bot), p.view))


def test_pins_once_and_edits_only_on_change(p):
    p.go()
    p.go()
    assert p.bot.log == [("send", 101), ("pin", 101)]
    p.s["text"] = "режу 50%"
    p.go()
    assert p.bot.msgs == {101: "режу 50%"}


def test_open_section_is_not_overwritten(p):
    p.go()
    _press(101, "ui:queue")
    p.bot.msgs[101] = "очередь"
    p.s["text"] = "режу 60%"
    p.go()
    assert p.bot.msgs[101] == "очередь"
    panel.AWAY[(7, 101)] -= panel.AWAY_BACK
    p.go()
    assert p.bot.msgs[101] == "режу 60%"
    _press(101, "ui:queue")
    _press(101, "ui:home")
    p.s["text"] = "готово"
    p.go()
    assert p.bot.msgs[101] == "готово"
    _press(555, "ui:queue")   # чужое сообщение нас не касается
    assert not panel.AWAY


def test_home_button_keeps_pin_and_drops_previous(p):
    p.go()
    _open(p)
    _open(p)
    assert set(p.bot.msgs) == {101, 103}
    p.s["text"] = "новое"
    p.go()
    assert p.bot.msgs == {101: "новое", 103: "новое"}
    p.bot.fail["delete"] = True   # старше 48 часов: удалить нельзя
    _open(p)
    assert "ниже" in p.bot.msgs[103] and p.bot.msgs[104] == "новое"


def test_deleted_pin_comes_back_other_errors_do_not_spam(p):
    p.go()
    p.bot.msgs.pop(101)
    p.s["text"] = "x"
    p.go()   # заметили пропажу
    p.go()
    assert p.bot.msgs == {102: "x"}
    p.bot.fail[102] = "Bad Request: message is not modified"
    p.s["text"] = "y"
    p.go()
    p.go()
    assert p.bot.n == 102 and p.bot.log.count(("edit", 102)) == 1


def test_blocked_chat_is_not_hammered(p):
    async def boom(*a, **k):
        p.bot.log.append("try")
        raise RuntimeError("bot was blocked")
    p.bot.send_message = boom
    p.go()
    p.go()
    assert p.bot.log == ["try"]


def _item(i, **k):
    return {"id": f"c{i}", "t": "12:00", "icon": "🎮", "title": f"Клип <{i}>", "url": f"https://y/{i}", "plats": ["YouTube"],
            "marks": [], **k}


def test_one_message_per_day(p):
    async def run():
        await panel.published(p.bot, 7, "d1", _item(1), ["⚠️ Обложки: x"])
        await panel.published(p.bot, 7, "d1", _item(2, marks=["без обложки"]), ["⚠️ Обложки: x"])
        await panel.published(p.bot, 7, "d2", _item(3))
    asyncio.run(run())
    assert len(p.bot.msgs) == 2
    t = p.bot.msgs[101]
    assert "Вышло сегодня: 2" in t and "Клип &lt;1&gt;" in t and "⚠️ без обложки" in t and t.count("Обложки: x") == 1
    assert "Вышло сегодня: 1" in p.bot.msgs[102]
    p.bot.msgs.pop(102)   # удалили — придёт заново, со всем списком
    asyncio.run(panel.published(p.bot, 7, "d2", _item(4)))
    assert "Вышло сегодня: 2" in p.bot.msgs[103]


def test_same_clip_on_second_platform_is_one_row(p):
    async def run():
        await panel.published(p.bot, 7, "d1", _item(1, plats=["Instagram"], url=""))
        await panel.published(p.bot, 7, "d1", _item(1))
    asyncio.run(run())
    t = p.bot.msgs[101]
    assert "Вышло сегодня: 1" in t and "Instagram, YouTube" in t and "https://y/1" in t


def test_only_owners_private_chat_is_live(p, monkeypatch):
    """Группа и человек, у которого забрали доступ, живую Главную не получают."""
    panel.store.write_json(panel.PANEL, {"7": {"pin": 1}, "8": {"top": 2}, "-5": {"top": 3}})
    p.bot.msgs = {1: "", 2: "", 3: ""}
    p.go()
    assert p.bot.msgs == {1: "режу 10%", 2: "", 3: ""} and set(panel._load(panel.PANEL)) == {"7"}

    async def answer(text, **k):
        return await p.bot.send_message(-5, text)
    asyncio.run(panel.open_home(SimpleNamespace(answer=answer, bot=p.bot), p.view))
    assert "-5" not in panel._load(panel.PANEL)
    asyncio.run(panel.refresh(p.bot, p.view, -5))
    assert p.bot.log.count(("pin", 102)) == 0


def test_one_bad_chat_does_not_stop_others(p, monkeypatch):
    monkeypatch.setattr(panel.cfg, "ALLOWED_USERS", {6, 7})
    panel.store.write_json(panel.PANEL, {"6": {"top": 1}, "7": {"pin": 2}})
    p.bot.msgs = {1: "", 2: ""}
    real = p.bot.edit_message_text

    async def edit(text, chat_id, **k):
        if chat_id == 6:
            raise panel.TelegramForbiddenError(method=None, message="bot was blocked by the user")
        await real(text, chat_id, **k)
    p.bot.edit_message_text = edit
    p.go()
    assert p.bot.msgs[2] == "режу 10%" and set(panel._load(panel.PANEL)) == {"7"}


def test_full_disk_does_not_repeat_home(p, monkeypatch):
    def full(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(panel.store, "write_json", full)
    for _ in range(3):
        try:
            p.go()
        except OSError:
            pass
    assert len(p.bot.msgs) == 1


def test_section_opened_during_refresh_wins(p):
    p.go()
    p.s["text"] = "новое"
    real = p.bot.edit_message_text

    async def slow(*a, **k):
        await asyncio.sleep(0.2)
        await real(*a, **k)
    p.bot.edit_message_text = slow

    async def handler(event, d):
        p.bot.msgs[101] = "очередь"

    async def run():
        t = asyncio.create_task(panel.refresh(p.bot, p.view, 7))
        await asyncio.sleep(0.05)
        await panel.nav(handler, SimpleNamespace(data="ui:queue", message=SimpleNamespace(
            message_id=101, chat=SimpleNamespace(id=7))), {})
        await t
    asyncio.run(run())
    assert p.bot.msgs[101] == "очередь" and (7, 101) not in panel.LAST
    panel.AWAY[(7, 101)] -= panel.AWAY_BACK
    p.go()
    assert p.bot.msgs[101] == "новое"


def test_back_to_home_in_another_message_makes_it_live(p):
    p.go()
    p.bot.msgs[55] = "режу 10%"

    async def handler(event, d):
        pass
    ev = SimpleNamespace(data="ui:home", bot=p.bot, message=SimpleNamespace(message_id=55, chat=SimpleNamespace(id=7)))
    asyncio.run(panel.nav(handler, ev, {}))
    p.s["text"] = "режу 90%"
    p.go()
    assert p.bot.msgs == {101: "режу 90%", 55: "режу 90%"}


def test_publish_crash_names_the_clip(p, monkeypatch, tmp_path):
    from app import bot as B
    kb = []

    async def crash(*a):
        raise RuntimeError("браузер занят")

    async def send(chat, text, reply_markup=None, **k):
        kb.append(reply_markup)
        p.bot.msgs[len(kb)] = text
        raise RuntimeError("telegram")   # и сообщение не ушло — очередь публикаций всё равно живёт

    async def run():
        q = asyncio.Queue()
        monkeypatch.setattr(B, "YTQ", q)
        q.put_nowait(("a", 7))
        q.put_nowait(("a", 7))
        t = asyncio.create_task(B.yt_worker(p.bot))
        await asyncio.wait_for(q.join(), 10)
        t.cancel()
    (tmp_path / "a.json").write_text('{"title": "Bitva"}')
    (tmp_path / "a.mp4").write_bytes(b"x")
    monkeypatch.setattr(B, "OUTBOX", tmp_path)
    monkeypatch.setattr(B, "yt_kb", lambda *a: "повтор")
    monkeypatch.setattr(B.ui, "publish", crash)
    p.bot.send_message = send
    asyncio.run(run())
    assert len(kb) == 2 and kb[0] == "повтор" and "Bitva" in p.bot.msgs[1] and "браузер занят" in p.bot.msgs[1]


def test_long_day_fits_into_message():
    x = {"items": [_item(i, title="Ж" * 60) for i in range(80)], "warn": ["⚠️ y" * 20]}
    t = panel.day_text(x)
    assert len(t) <= 4096 and "Вышло сегодня: 80" in t and "https://y/79" in t and "https://y/0\"" not in t
    shown = t.count("<a href")
    assert f"…и ещё {80 - shown} раньше" in t


def test_notes_stay_in_the_video_message(p, monkeypatch, tmp_path):
    """Заметка о качестве — под ходом работы и в итоге, отдельного сообщения нет."""
    from app import bot as B
    src = tmp_path / "v" / "source.mp4"
    src.parent.mkdir()
    src.write_bytes(b"x")

    async def fetch(*a):
        return src

    async def run():
        q = asyncio.Queue()
        monkeypatch.setattr(B, "queue", q)
        p.bot.msgs[1] = "Принял"
        q.put_nowait({"type": "new", "src": "url", "url": "https://x/1", "uid": 5, "chat_id": 7, "status_id": 1,
                      "label": "видео", "over": {}})
        t = asyncio.create_task(B.worker(p.bot))
        await asyncio.wait_for(q.join(), 20)
        t.cancel()
    monkeypatch.setattr(B, "_fetch_url", fetch)
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B, "get_settings", lambda uid: {"content": "game", "clips": 1})
    monkeypatch.setattr(B, "get_camps", lambda uid: {})
    monkeypatch.setattr(B.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(B.pipeline, "_with_detected", lambda st, A: st)
    monkeypatch.setattr(B.pipeline, "analyze", lambda *a: {"info": {"w": 640, "h": 360}, "dur": 60, "segments": []})
    monkeypatch.setattr(B.pipeline, "choose", lambda *a: [])
    monkeypatch.setattr(B.srccache, "used_spans", lambda *a: [])
    asyncio.run(run())
    assert set(p.bot.msgs) == {1}
    assert p.bot.msgs[1].startswith("❌") and "360p" in p.bot.msgs[1]
