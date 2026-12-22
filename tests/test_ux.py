"""Главный экран, экран нарезки и кнопки под «Принял!»."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ui  # noqa: E402


def _fake(monkeypatch, tmp_path, wait=0):
    g = {"auto_on": "on", "sched": "waves", "yt_mode": "button"}
    q = SimpleNamespace(qsize=lambda: 2, _queue=[{"label": "Брат 3"}, {"url": "x"}])
    ui.B = SimpleNamespace(get_global=lambda: g, STATE={"job": {"label": "Брат 2"}, "stage": "📝 Распознаю речь"},
                           queue=q, LIVE={}, CHAN_ICON={"game": "🎮 игры", "kino": "🎥 кино"}, yt_chan=lambda c: "game",
                           get_settings=lambda uid: {"confirm": "off"}, YT_LABELS={"button": "на проверку"})
    monkeypatch.setattr(ui, "_q", lambda: [["a", 1]])
    monkeypatch.setattr(ui, "PUBLOG", tmp_path / "publog.jsonl")
    monkeypatch.setattr(ui, "EARN_LAST", tmp_path / "earn.json")
    monkeypatch.setattr(ui, "SCHED_NEXT", tmp_path / "next.json")
    monkeypatch.setattr(ui, "ready_clips", lambda: [("c%d" % i, {}, "wait") for i in range(wait)])
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: 0)
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: False)
    monkeypatch.setattr(ui.ytupload, "CHANNELS", {})


def _buttons(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_home_view(monkeypatch, tmp_path):
    _fake(monkeypatch, tmp_path, wait=3)
    text, markup = ui.home_view()
    print(text)
    assert "Режу:" in text and "Брат 2" in text and "Брат 3, видео" in text and "Скоро выйдут" in text and "волна" in text and "Нужно твоё решение" in text
    btns = _buttons(markup)
    assert "✅ Выложить все 3" in btns and "✂️ Нарезать" in btns and "🚀 Автопилот" in btns


def test_cut_and_auto_views(monkeypatch, tmp_path):
    _fake(monkeypatch, tmp_path)
    text, markup = ui.cut_view(1)
    assert "1." in text and "✅ ⚡ Сам, сразу монтаж" in _buttons(markup)
    text, _ = ui.auto_view()
    assert "включён" in text and "на проверку" in text


def test_job_kb_and_dupes(monkeypatch):
    from app import bot
    m = bot.job_kb("q1", {"content": "movie", "confirm": "on"})
    btns = _buttons(m)
    assert "✅ 🎥 Фильм" in btns and "✅ 👀 Моменты выберу сам" in btns
    q = asyncio.Queue()
    q.put_nowait({"url": "https://youtu.be/dQw4w9WgXcQ", "over": {}})
    monkeypatch.setattr(bot, "queue", q)
    monkeypatch.setattr(bot, "STATE", {"job": None})
    assert bot.queued_same({"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "over": {}})
    assert not bot.queued_same({"url": "https://youtu.be/aaaaaaaaaaa", "over": {}})
