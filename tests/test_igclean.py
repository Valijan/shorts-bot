from app.social import pick_zero

NOW = 1_800_000_000


def reel(code, views, age_h, kind=2, key="play_count"):
    it = {"code": code, "pk": code + "1", "media_type": kind, "taken_at": NOW - age_h * 3600,
          "caption": {"text": f"Клип {code}\n#tags"}}
    if views is not None:
        it[key] = views
    return it


def test_only_old_zero_videos():
    items = [reel("a", 0, 30), reel("b", 5, 30), reel("c", 0, 2), reel("d", 0, 30, kind=1),
             reel("e", None, 30), reel("f", 0, 30, key="ig_play_count")]
    got = pick_zero(items, NOW)
    assert [i["code"] for i in got] == ["a", "f"]
    assert got[0]["title"] == "Клип a" and got[0]["id"] == "a1"


def test_empty():
    assert pick_zero([], NOW) == [] and pick_zero(None, NOW) == []


def test_parse_count():
    from app.social import parse_count
    assert parse_count("0") == 0 and parse_count("1 234") == 1234 and parse_count("12,5 тыс.") == 12500
    assert parse_count("1.2M") == 1200000 and parse_count("") is None and parse_count("Reels") is None


def test_grid_zero_skips_two_newest():
    from app.social import grid_zero
    tiles = [("n1", "0"), ("n2", "0"), ("a", "0\n♥ 2"), ("a", "0"), ("b", "15"), ("c", ""), ("d", "0")]
    assert [i["code"] for i in grid_zero(tiles)] == ["a", "d"]


def test_items_from_json_api_and_graphql():
    from app.social import items_from_json, pick_zero
    api = {"data": {"xdt_api__v1__clips__user__connection_v2": {"edges": [
        {"node": {"media": {"code": "A1", "pk": "11", "play_count": 0, "taken_at": NOW - 86400,
                            "caption": {"text": "Фильм"}}}},
        {"node": {"media": {"code": "B2", "pk": "22", "play_count": 140, "taken_at": NOW - 86400}}}]}}}
    gql = {"user": {"edge_owner_to_timeline_media": {"edges": [
        {"node": {"shortcode": "C3", "id": "33", "video_view_count": 0, "taken_at_timestamp": NOW - 3600 * 30,
                  "edge_media_to_caption": {"edges": [{"node": {"text": "Сцена"}}]}}},
        {"node": {"shortcode": "D4", "id": "44", "like_count": 3}}]}}}
    got = items_from_json(gql, items_from_json(api))
    assert set(got) == {"A1", "B2", "C3"}
    zero = pick_zero(list(got.values()), NOW)
    assert sorted(i["code"] for i in zero) == ["A1", "C3"]
    assert {i["code"]: i["title"] for i in zero} == {"A1": "Фильм", "C3": "Сцена"}
