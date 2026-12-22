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
    return {"t": "12:00", "icon": "🎮", "title": f"Клип <{i}>", "url": f"https://y/{i}", "plats": ["YouTube"],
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
