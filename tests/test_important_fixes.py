"""Фильм с обложкой, видео короче 12 с, кэш анализа по таймкодам, повторы в пачке ссылок."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, bot as B, pipeline, srccache  # noqa: E402


def test_film_caption_with_cover_file(monkeypatch):
    """r['cover'] — путь к картинке; в проверку упаковки идёт текст обложки."""
    monkeypatch.setattr(B, "pub_text", lambda *a, **k: {"title": "Брат узнал правду", "desc": "Описание", "tags": "#кино"})
    r = {"title": "Брат", "start": 0, "end": 30, "index": 1, "content": "movie",
         "cover": Path("cover_1.jpg"), "cover_text": "ОН ВСЁ ЗНАЛ"}
    assert "обложка 3 сл." in B.caption_for(r, {"pubtext": "on"}, [], "ru")
    assert "обложка" not in B.caption_for({**r, "cover": None, "cover_text": ""}, {"pubtext": "on"}, [], "ru")


@pytest.mark.parametrize("dur", [0.5, 3, 5, 11, 12, 13, 60])
def test_activity_any_length(dur):
    n = int(dur) + 1
    score = ai.activity(dur, np.arange(n), np.arange(n), [{"t": 0, "w": 5}])
    assert len(score) == n


def test_activity_event_peak_stays_in_place():
    for dur in (8, 40):
        score = ai.activity(dur, [], [], [{"t": 6, "w": 5}])
        assert int(np.argmax(score)) == 6


@pytest.fixture
def analyzed(tmp_path, monkeypatch):
    src = tmp_path / "source.mp4"
    src.write_bytes(b"x" * 10)
    monkeypatch.setattr(srccache, "cached_dir", lambda s: tmp_path)
    calls = []

    def fake(src, st, progress):
        calls.append(st.get("ranges"))
        return {"segments": []}
    monkeypatch.setattr(pipeline, "_analyze", fake)
    return lambda **st: (pipeline.analyze(src, st, lambda t: None), len(calls))[1]


def test_analysis_cache_depends_on_ranges(analyzed):
    assert analyzed(ranges=[(10, 40)]) == 1
    assert analyzed(ranges=[[10.0, 40.0]]) == 1   # та же пара после JSON — из кэша
    assert analyzed(ranges=[(900, 940)]) == 2


def test_full_speech_analysis_reused_for_any_ranges(analyzed):
    assert analyzed(asr="full", ranges=[(10, 40)]) == 1
    assert analyzed(asr="full", ranges=[(900, 940)]) == 1   # речь распознана вся


def _batch(monkeypatch, urls, queued=(), guests=()):
    q = asyncio.Queue()
    for u in queued:
        q.put_nowait({"url": u, "over": {}})
    monkeypatch.setattr(B, "queue", q)
    monkeypatch.setattr(B, "GUESTS", set(guests))
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B.testrun, "take", lambda uid: None)
    monkeypatch.setattr(B, "STATE", {**B.STATE, "job": None})
    sent = []

    async def answer(text, **k):
        sent.append(text)
        return SimpleNamespace(message_id=1)
    m = SimpleNamespace(text="\n".join(urls), from_user=SimpleNamespace(id=7), chat=SimpleNamespace(id=7), answer=answer)
    asyncio.run(B.on_many_links(m, urls))
    return q.qsize() - len(queued), sent


A1, A2 = "https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
C1 = "https://youtu.be/aaaaaaaaaaa"


def test_batch_skips_same_video_in_other_form(monkeypatch):
    added, sent = _batch(monkeypatch, [A1, A2, C1])
    assert added == 2 and "Принял 2" in sent[-1] and "второй раз не ставлю: 1" in sent[-1]


def test_batch_all_already_queued(monkeypatch):
    added, sent = _batch(monkeypatch, [A2, C1], queued=[A1, C1])
    assert added == 0 and len(sent) == 1 and "Принял" not in sent[0] and "не ставлю: 2" in sent[0]


def test_guest_dupes_do_not_take_slots(monkeypatch):
    others = [f"https://youtu.be/bbbbbbbbbb{i}" for i in range(B.guest.MAX_JOBS - 1)]
    added, sent = _batch(monkeypatch, [A1, A2, *others], guests=[7])
    assert added == B.guest.MAX_JOBS and "не поставил" not in sent[-1]
