"""🧹 Дубли: какую копию оставить, общие названия не трогать."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import earn  # noqa: E402

TAGS = ["#oneshotmlbb", "#ваншотмлбб"]


def test_keeps_more_views():
    plan = earn.plan_dupes([{"id": "a", "title": "Смешная история #shorts", "views": 270},
                            {"id": "b", "title": "Смешная история", "views": 0}], TAGS)
    assert len(plan) == 1 and plan[0]["keep"]["id"] == "a" and [x["id"] for x in plan[0]["drop"]] == ["b"]


def test_campaign_tags_win_over_views():
    plan = earn.plan_dupes([{"id": "a", "title": "Смешная история", "views": 270},
                            {"id": "b", "title": "Смешная история #oneshotmlbb", "views": 3}], TAGS)
    assert plan[0]["keep"]["id"] == "b" and plan[0]["keep"]["tagged"]
    assert plan[0]["drop"][0]["views"] == 270   # такой удаляется только отдельной кнопкой


def test_generic_titles_skipped():
    vids = [{"id": str(i), "title": t, "views": 0} for i, t in enumerate(
        ["Момент со стрима", "Момент со стрима #shorts", "Часть 2", "Часть 2", "Топ-5 моментов", "Топ 5 моментов",
         "Клип 1", "Клип 1"])]
    assert earn.plan_dupes(vids, TAGS) == []


def test_unique_titles_no_plan():
    assert earn.plan_dupes([{"id": "a", "title": "Первый клип тут", "views": 1},
                            {"id": "b", "title": "Второй клип тут", "views": 1}], TAGS) == []


def test_unknown_views_not_zero():
    plan = earn.plan_dupes([{"id": "a", "title": "Смешная история", "views": None},
                            {"id": "b", "title": "Смешная история", "views": 5}], TAGS)
    assert plan[0]["keep"]["id"] == "b" and plan[0]["drop"][0]["views"] is None and plan[0]["drop"][0]["extra"]


def test_extra_confirm_rules():
    plan = earn.plan_dupes([{"id": "a", "title": "Смешная история", "views": 270},
                            {"id": "b", "title": "Смешная история", "views": 0},
                            {"id": "c", "title": "Смешная история", "views": 2}], TAGS)
    assert {x["id"]: x["extra"] for x in plan[0]["drop"]} == {"b": False, "c": True}
    plan = earn.plan_dupes([{"id": "a", "title": "Смешная история", "views": None},
                            {"id": "b", "title": "Смешная история", "views": None}], TAGS)
    assert plan[0]["drop"][0]["extra"]   # про оставляемую ничего не знаем — только отдельной кнопкой
