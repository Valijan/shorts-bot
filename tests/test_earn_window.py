"""Заработок по условиям стримеров: просмотры на конец окна (14 дн), порог 50к, идёт учёт отдельно."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import earn  # noqa: E402

D = 86400
RATES = ("50 000 просмотров → 1 000 ₽\n100 000 просмотров → 3 000 ₽\n250 000 просмотров → 8 000 ₽\n"
         "500 000+ просмотров → 30 000 ₽")


def test_views_at():
    assert earn.views_at([[10 * D, 40000], [14 * D - 3600, 60000]], 14 * D) == (60000, "exact")
    v, how = earn.views_at([[13 * D, 40000], [15 * D, 80000]], 14 * D)
    assert how == "exact" and v == 60000          # между замерами — по прямой
    assert earn.views_at([[5 * D, 40000]], 14 * D) == (40000, "low")
    assert earn.views_at([], 14 * D, 90000) == (90000, "high")


def test_payout_tiers():
    r = earn.parse_rates(RATES)
    assert [earn.payout(v, r) for v in (49999, 50000, 120000, 260000, 600000)] == [0, 1000, 3000, 8000, 30000]


def _run(monkeypatch, tmp_path, age_days, views, snaps, **camp):
    now = time.time()
    monkeypatch.setattr(earn, "SNAP", tmp_path / "snap.json")
    monkeypatch.setattr(earn, "HIST", tmp_path / "hist.json")
    (tmp_path / "snap.json").write_text(__import__("json").dumps({"v": snaps(now)}))
    monkeypatch.setattr(earn, "channel_shorts", lambda *a, **k: ["v"])
    monkeypatch.setattr(earn, "owners", lambda: {})
    monkeypatch.setattr(earn, "_info", lambda vid: {"title": "Клип #SmetanaMlbb #СметанаМлбб #shorts",
                                                    "desc": "#SmetanaMlbb #СметанаМлбб", "views": views,
                                                    "dur": 30.0, "ts": now - age_days * D})
    camps = {"s": {"name": "Smetanduck", "tags": "#SmetanaMlbb #СметанаМлбб", "rates": RATES, "window": "14 дней",
                   "label": "TWITCH: Smetanduck", **camp}}
    return earn.report(camps)


def test_closed_window_uses_day14_views(monkeypatch, tmp_path):
    # сейчас 300к, но на 14-й день было 60к → платят 1000, а не 8000
    text, total = _run(monkeypatch, tmp_path, 30, 300000, lambda now: [[now - 16.2 * D, 60000]])
    assert total == 1000   # на 14-й день было 60к, хоть сейчас и 300к


def test_open_window_counted(monkeypatch, tmp_path):   # всё считается: и ролики, у которых учёт идёт
    text, total = _run(monkeypatch, tmp_path, 5, 120000, lambda now: [])
    assert total == 3000 and "срок учёта идёт" in text
    text, total = _run(monkeypatch, tmp_path, 5, 120000, lambda now: [], sum_views=True)
    assert total == 3000 and "⏳" in text


def test_below_threshold_is_exact_zero(monkeypatch, tmp_path):
    text, total = _run(monkeypatch, tmp_path, 30, 20000, lambda now: [])
    assert total == 0


def test_no_snapshot_counts_current_views(monkeypatch, tmp_path):
    text, total = _run(monkeypatch, tmp_path, 30, 120000, lambda now: [], sum_views=True)
    assert total == 3000 and "без замера" in text
    text, total = _run(monkeypatch, tmp_path, 30, 120000, lambda now: [])   # за ролик: точно не знаем — не обещаем
    assert total == 0 and "возможно, ещё до 3 000 ₽" in text


def test_views_are_summed_only_when_camp_says_so(monkeypatch, tmp_path):
    # два закрытых ролика по 30к: по отдельности 0 ₽, в сумме 60к → 1 000 ₽
    now = time.time()
    monkeypatch.setattr(earn, "SNAP", tmp_path / "snap.json")
    monkeypatch.setattr(earn, "HIST", tmp_path / "hist.json")
    (tmp_path / "snap.json").write_text(__import__("json").dumps(
        {"a": [[now - 16.1 * D, 30000]], "b": [[now - 16.1 * D, 30000]]}))
    monkeypatch.setattr(earn, "channel_shorts", lambda *a, **k: ["a", "b"])
    monkeypatch.setattr(earn, "owners", lambda: {})
    monkeypatch.setattr(earn.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(earn, "_info", lambda vid: {"title": f"Клип {vid} #SmetanaMlbb #СметанаМлбб #shorts",
                                                    "desc": "#SmetanaMlbb #СметанаМлбб", "views": 30000,
                                                    "dur": 30.0, "ts": now - 30 * D})
    camps = {"s": {"name": "Smetanduck", "tags": "#SmetanaMlbb #СметанаМлбб", "rates": RATES, "window": "14 дней"}}
    text, total = earn.report(camps)
    assert total == 0 and "за каждый ролик отдельно" in text and "0 ₽" in text
    camps["s"]["sum_views"] = True
    text, total = earn.report(camps)
    assert total == 1000 and "60 000 просм. → 1 000 ₽" in text


def test_per_clip_shows_what_campfix_returns(monkeypatch, tmp_path):
    monkeypatch.setattr(earn.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(earn, "check", lambda *a, **k: {"fix": ["нет тега"], "manual": [], "hand": [], "closed": False})
    text, total = _run(monkeypatch, tmp_path, 5, 120000, lambda now: [])
    assert total == 0 and "ещё 3 000 ₽" in text


def test_per_clip_shows_closest(monkeypatch, tmp_path):
    monkeypatch.setattr(earn.cfg, "DATA_DIR", tmp_path)
    text, total = _run(monkeypatch, tmp_path, 5, 6235, lambda now: [])
    assert total == 0 and "ближе всех к ставке" in text and "не хватает 43 765" in text
