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
