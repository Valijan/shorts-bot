"""📜 Истории: куски, разбор ответа ИИ, фильтры, кампании (openspec stream-stories). Без сети."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import stories  # noqa: E402


def test_vod_detect_and_key():
    assert stories.is_vod("https://www.twitch.tv/videos/2345678901")
    assert not stories.is_vod("https://www.twitch.tv/smetanduck")
    assert stories.vod_key("https://www.twitch.tv/videos/123") == "tw:123"
    assert stories.vod_key("https://youtu.be/abcdefghijk") == "yt:abcdefghijk"


def test_chunks_cover_with_overlap():
    ch = stories.chunks(4 * 3600)
    assert len(ch) == 8 and ch[0] == (0.0, 1830.0) and ch[-1][1] == 4 * 3600


def test_parse_stories_tolerant():
    text = 'вот:\n[{"start": 10, "end": 70, "title": "Пешая Фанни", "summary": "x", "streamer_focus": true},' \
           ' {"start": "bad"}, {"start": 100, "end": 140, "title": "y", "streamer_focus": false}]'
    got = stories.parse_stories(text)
    assert [s["title"] for s in got] == ["Пешая Фанни", "y"] and got[1]["streamer_focus"] is False
    assert stories.parse_stories("не json") == []


def test_filter_length_used_focus_bounds():
    items = [{"start": 0, "end": 10, "title": "short", "summary": "", "streamer_focus": True},
             {"start": 20, "end": 80, "title": "ok", "summary": "", "streamer_focus": True},
             {"start": 30, "end": 90, "title": "dup", "summary": "", "streamer_focus": True},
             {"start": 100, "end": 160, "title": "used", "summary": "", "streamer_focus": True},
             {"start": 200, "end": 260, "title": "no focus", "summary": "", "streamer_focus": False},
             {"start": 300, "end": 700, "title": "long", "summary": "", "streamer_focus": True}]
    got = stories.filter_stories(items, used=[(95, 170)], lmin=15, lmax=180)
    assert [s["title"] for s in got] == ["ok"] and got[0]["on"] is True


def test_camp_for_by_nick():
    camps = {"o": {"name": "Oneshot", "req": {"nick": "oneshotmlbb"}},
             "s": {"name": "Smetanduck", "req": {"nick": "smetanduck"}}}
    assert stories.camp_for(camps, "smetanduck")["name"] == "Smetanduck"
    assert stories.camp_for(camps, "someone") == {}


def test_plan_text(tmp_path):
    st = {"nick": "smetanduck", "chunks": [{"range": [0, 1830], "stories": [
        {"start": 60, "end": 120, "title": "Валир", "summary": "слил катку", "on": True}]}]}
    t = stories.plan_text(st, 0)
    assert "✅ 1." in t and "Валир" in t and "60 с" in t
