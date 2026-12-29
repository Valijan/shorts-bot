"""OpenSpec honest-day-count: правка тегов старого ролика — не выход нового."""
import json
import time
from types import SimpleNamespace

import pytest

from app import ui


@pytest.fixture
def log(monkeypatch, tmp_path):
    for name in ("BROKEN", "EARN_LAST", "PUBLOG", "EXPIRED"):
        monkeypatch.setattr(ui, name, tmp_path / name)
    monkeypatch.setattr(ui, "_q", lambda: [])
    monkeypatch.setattr(ui, "_chan_line", lambda ch, q: ch)

    def add(vid, **x):
        with ui.PUBLOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "plat": "yt", "ok": True, "title": vid, "chan": "game",
                                "url": f"https://youtube.com/shorts/{vid}", **x}) + "\n")
    return add


def test_fixed_clips_are_not_new(log):
    log("new1")
    log("new2")
    for vid in ("old1", "old1", "old2", "new1"):   # old1 правили дважды, new1 вышел и исправлен сегодня
        log(vid, fixed=True)
    t = ui.daily_summary()
    assert "Вышло на YouTube сегодня: 2\n" in t and "Исправлены теги: 3" in t
    assert ui.day_sent("game") == 2


def test_no_fix_line_without_fixes(log):
    log("new1")
    assert "Исправлены" not in ui.daily_summary()


def test_day_limit_survives_fix(log):
    log("old1", fixed=True)
    assert ui.day_sent("game") == 0


def test_stats_skip_fixed(log, monkeypatch):
    monkeypatch.setattr(ui, "digest", SimpleNamespace(_load=lambda: []))
    monkeypatch.setattr(ui, "q_counts", lambda: "0")
    monkeypatch.setattr(ui, "_channel_stats", lambda: "")
    monkeypatch.setattr(ui, "_pattern_stats", lambda pubs: "")
    monkeypatch.setattr(ui.ytupload, "paused", lambda c: "")
    log("new1")
    log("old1", fixed=True)
    assert "1 за сутки · 1 за неделю" in ui.stats_view_sync()[0]


def test_money_has_currency_and_date(log):
    ts = ui.now_local().replace(month=12, day=15, hour=12).timestamp()
    ui.EARN_LAST.write_text(json.dumps({"total": 1000, "ts": ts}), encoding="utf-8")
    assert "1 000 ₽ (посчитано 15.12)" in ui.daily_summary()
