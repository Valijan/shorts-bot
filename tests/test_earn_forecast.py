"""Скорость роста засчитанной суммы стримера и прогноз следующей ставки (openspec: earn-progress-forecast)."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import earn  # noqa: E402

D = 86400
NOW = 1_800_000_000.0


def test_hist_collapses_hour_and_drops_old():
    h = {"s": [[NOW - 40 * D, 1], [NOW - 2 * D, 15000], [NOW - 600, 18000]]}
    earn.hist_add(h, "s", NOW, 19000)
    assert h["s"] == [[NOW - 2 * D, 15000], [NOW - 600, 19000]]   # старше 30 дн ушла, тот же час — обновлён
    for k in range(1, 30):   # открывают каждые 40 минут — история всё равно копится
        earn.hist_add(h, "s", NOW + k * 2400, 19000 + k)
    assert len(h["s"]) > 10


def test_speed_window():
    assert earn.speed([[NOW - 2 * D, 15000], [NOW, 19000]], NOW) == 2000
    assert earn.speed([[NOW - 3600, 15000], [NOW, 19000]], NOW) is None   # моложе суток
    assert earn.speed([[NOW - 5 * D, 1000], [NOW, 19000]], NOW) is None   # старше 3 суток
    assert earn.speed([], NOW) is None


def test_forecast_texts():
    t = earn.forecast(19000, 50000, 2000, NOW)
    assert "2 000 просм./сутки" in t and "через 16 дн." in t
    assert "через сутки" in earn.forecast(19000, 50000, None, NOW)
    assert "не растёт" in earn.forecast(19000, 50000, 0, NOW)
    assert "не растёт" in earn.forecast(19000, 50000, -300, NOW)
    assert earn.forecast(600000, 0, 2000, NOW) == ""   # все ставки набраны
    assert "не растёт" in earn.forecast(19000, 50000, 0.3, NOW)
    assert "больше года" in earn.forecast(0, 1_000_000, 2, NOW)


def test_report_writes_history_and_shows_speed(monkeypatch, tmp_path):
    now = time.time()
    monkeypatch.setattr(earn, "SNAP", tmp_path / "snap.json")
    monkeypatch.setattr(earn, "HIST", tmp_path / "hist.json")
    monkeypatch.setattr(earn.cfg, "DATA_DIR", tmp_path)
    (tmp_path / "hist.json").write_text(json.dumps({"s": [[now - 2 * D, 10000]]}))
    monkeypatch.setattr(earn, "channel_shorts", lambda *a, **k: ["v"])
    monkeypatch.setattr(earn, "owners", lambda: {})
    monkeypatch.setattr(earn, "_info", lambda vid: {"title": "Клип #SmetanaMlbb #СметанаМлбб #shorts",
                                                    "desc": "#SmetanaMlbb #СметанаМлбб", "views": 20000,
                                                    "dur": 30.0, "ts": now - 3 * D})
    camps = {"s": {"name": "Smetanduck", "tags": "#SmetanaMlbb #СметанаМлбб", "window": "14 дней",
                   "rates": "50 000 просмотров → 1 000 ₽", "sum_views": True}}
    text, _ = earn.report(camps)
    h = json.loads((tmp_path / "hist.json").read_text())
    assert h["s"][-1][1] == 20000 and len(h["s"]) == 2
    assert "растёт ≈ 5 000 просм./сутки" in text and ("через 6 дн." in text or "через 7 дн." in text)
