"""Тихая лента: теги не больше 5, ошибки простым языком, сломанная площадка выключается один раз."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, ui  # noqa: E402


def test_fit_tags_keeps_campaign_first_and_limits():
    out = ai.fit_tags("#mlbb #mobilelegends #layla #mia #SmetanaMlbb #shorts #extra",
                      "#SmetanaMlbb #СметанаМлбб").split()
    assert out[:2] == ["#SmetanaMlbb", "#СметанаМлбб"]
    assert len(out) == ai.MAX_TAGS
    assert len({t.lower() for t in out}) == len(out)   # без повторов


def test_plain_error_translates():
    ig = ui.plain_error("ig", "Instagram: не нашёл кнопку «Создать» — Instagram сменил вёрстку, нужен скрин")
    assert "поменял вид" in ig and "Claude" in ig
    tt = ui.plain_error("tt", "Page.goto: net::ERR_CONNECTION_RESET at https://www.tiktok.com/tiktokstudio/upload")
    assert "не открылся" in tt and "VPN" in tt and "Page.goto" not in tt


def test_mark_broken_only_once(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "BROKEN", tmp_path / "b.json")
    assert ui.mark_broken("ig", "не нашёл кнопку «Создать»") is True
    assert ui.mark_broken("ig", "не нашёл кнопку «Создать»") is False   # второй клип — без нового сообщения
    assert "ig" in ui.broken()
    ui.unbreak("ig")
    assert ui.broken() == {}


def test_night_controls(tmp_path):
    from app import night
    run = night.NightRun(["a"], 5, tmp_path, lambda *a: None, lambda *a: None, lambda: 0)
    assert run.change_per(-1) == 4 and run.change_per(+100) == 50 and run.change_per(-100) == 1
    assert run.toggle_pause() is True and "паузе" in run.status()
    assert run.toggle_pause() is False
    run.toggle_pause()
    run.stop()                      # отмена снимает паузу — поток не висит
    assert not run.pause_ev.is_set()


def test_daily_summary(monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(ui, "BROKEN", tmp_path / "b.json")
    monkeypatch.setattr(ui, "EARN_LAST", tmp_path / "e.json")
    monkeypatch.setattr(ui, "PUBLOG", tmp_path / "p.jsonl")
    monkeypatch.setattr(ui, "_q", lambda: [])
    monkeypatch.setattr(ui, "_chan_line", lambda ch, q: f"{ch}: пусто")
    monkeypatch.setattr(ui, "B", SimpleNamespace())
    ui.mark_broken("ig", "кнопка «Создать»")
    t = ui.daily_summary()
    assert "Итог дня" in t and "Instagram" in t
