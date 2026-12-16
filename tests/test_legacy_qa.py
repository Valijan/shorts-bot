"""Старые клипы из очереди (нарезаны до проверки): требования к надписи, перерезка пачкой, страйк в Studio."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B  # noqa: E402,F401  (ui импортируется через bot)
from app import qa, ui, ytupload  # noqa: E402


def test_legacy_game_needs_own_label(monkeypatch):
    monkeypatch.setattr(B, "get_settings", lambda uid: {**B.DEFAULTS, "mark": ""})
    monkeypatch.setattr(B, "get_camps", lambda uid: {})
    exp = ui._legacy_expect({"content": "mlbb", "chan": "game", "uid": 1})
    assert exp["label"]
    # старый неправильный знак на игре — проверка его не пропустит
    assert not qa.has_label(exp["label"], ["▶ KINO CHRONOGATETV"])


def test_legacy_game_with_camp(monkeypatch):
    camps = {"s": {"name": "Smetanduck", "label": "Twitch — Smetanduck", "tags": "#SmetanaMlbb"}}
    monkeypatch.setattr(B, "get_settings", lambda uid: dict(B.DEFAULTS))
    monkeypatch.setattr(B, "get_camps", lambda uid: camps)
    exp = ui._legacy_expect({"content": "mlbb", "camp": "s", "uid": 1})
    assert exp["label"] == "Twitch — Smetanduck"
    assert exp["tags"] == "#SmetanaMlbb"


def test_legacy_movie_keeps_old_kino_mark(monkeypatch):
    monkeypatch.setattr(B, "get_settings", lambda uid: dict(B.DEFAULTS))
    monkeypatch.setattr(B, "get_camps", lambda uid: {})
    exp = ui._legacy_expect({"content": "movie", "uid": 1})
    assert exp["label"] == ""   # старый знак кино-канала на фильмах — не ошибка


def test_legacy_groups_one_job_per_source():
    metas = {
        "a": {"content": "mlbb", "src_url": "u1", "key": "u1|mlbb|41|54"},
        "b": {"content": "mlbb", "src_url": "u1", "key": "u1|mlbb|1173|1191"},
        "c": {"content": "movie", "src_url": "u2", "key": "u2|movie|10|70"},
        "d": {"content": "mlbb", "title": "без ссылки"},
    }
    groups, bad = ui.legacy_groups(metas)
    assert sorted(bad) == ["c", "d"]   # фильм по общему промежутку не перерезаем
    assert groups[("u1", "mlbb")]["ranges"] == [[41.0, 54.0], [1173.0, 1191.0]]
    assert sorted(groups[("u1", "mlbb")]["cids"]) == ["a", "b"]
    assert ("u2", "movie") not in groups


def test_strike_line_ignores_help_cards():
    help_card = ["Главная\nКак избежать предупреждений о нарушении авторских прав\nПодробнее"]
    assert ytupload.strike_line(help_card) == ""
    assert ytupload.strike_line(["Предупреждения о нарушении авторских прав: нет"]) == ""
    real = ["Ограничения\nПредупреждение о нарушении авторских прав\nИстекает 12 марта"]
    assert ytupload.strike_line(real) == "Предупреждение о нарушении авторских прав"


def test_strike_banner_with_more_link():
    assert ytupload.strike_line(["Вы получили предупреждение о нарушении авторских прав. Подробнее"])


def test_digest_never_mixes_movies_and_games():
    from app import digest
    items = [{"content": "movie"}] * 2 + [{"content": "mlbb"}] * 3
    assert {i["content"] for i in digest.one_kind(items)} == {"mlbb"}
    items = [{"content": "movie"}] * 4 + [{"content": "mlbb"}] * 1
    assert {i["content"] for i in digest.one_kind(items)} == {"movie"}
