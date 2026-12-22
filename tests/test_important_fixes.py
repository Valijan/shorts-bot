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
        return {"segments": [], "asr_clips": st.get("_windows_for")}
    monkeypatch.setattr(pipeline, "_analyze", fake)
    return lambda **st: (pipeline.analyze(src, st, lambda t: None), len(calls))[1]


def test_analysis_cache_depends_on_ranges(analyzed):
    assert analyzed(ranges=[(10, 40)]) == 1
    assert analyzed(ranges=[[10.0, 40.0]]) == 1   # та же пара после JSON — из кэша
    assert analyzed(ranges=[(900, 940)]) == 2


def test_full_speech_analysis_reused_for_any_ranges(analyzed):
    assert analyzed(asr="full", ranges=[(10, 40)]) == 1
    assert analyzed(asr="full", ranges=[(900, 940)]) == 1   # речь распознана вся


def test_more_clips_need_new_speech(analyzed):
    assert analyzed(clips=3, _windows_for=3) == 1
    assert analyzed(clips=1) == 1    # меньше — уже хватает
    assert analyzed(clips=10, _windows_for=10) == 2
    assert analyzed(clips=0) == 3    # «все клипы» — нужна вся речь
    assert analyzed(clips=20) == 3   # распознано всё — число клипов не важно


@pytest.mark.parametrize("st,expected", [({"clips": 2}, 2), ({"clips": 0}, None), ({"clips": 2, "asr": "full"}, None),
                                         ({"clips": 1, "ranges": [(10, 40)]}, None)])
def test_analyze_remembers_clip_count(monkeypatch, tmp_path, st, expected):
    """Настоящий _analyze на «часовом» видео: помнит число клипов, только если речь взята из ярких мест."""
    tr = {"segments": [], "lang": "ru"}
    monkeypatch.setattr(pipeline.cfg, "LLM_ON", False)
    monkeypatch.setattr(pipeline.media, "probe", lambda s: {"duration": 3600.0, "audio": True, "w": 1280, "h": 720})
    monkeypatch.setattr(pipeline.media, "scan_video", lambda *a: (np.random.rand(3600), []))
    monkeypatch.setattr(pipeline.media, "loudness_per_sec", lambda s: np.random.rand(3600))
    monkeypatch.setattr(pipeline, "transcribe_windows", lambda *a: tr)
    monkeypatch.setattr(pipeline.ai, "transcribe", lambda *a: tr)
    A = pipeline._analyze(tmp_path / "v.mp4", {"content": "mlbb", "content_lock": 1, **st}, lambda t: None)
    assert A["asr_clips"] == expected


def test_render_passes_cover_text(monkeypatch, tmp_path):
    """Монтаж отдаёт и картинку обложки, и её текст: по тексту проверяется упаковка."""
    src = tmp_path / "s.mp4"
    pipeline.media.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=4", "-f", "lavfi",
                        "-i", "sine=d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)])

    def cov(s, d, *a):
        (d / "c.jpg").write_bytes(b"x")
        return d / "c.jpg"
    monkeypatch.setattr(pipeline, "_cover", cov)
    monkeypatch.setattr(pipeline.cfg, "LLM_ON", False)
    n = np.zeros(5)
    A = {"info": pipeline.media.probe(src), "dur": 4.0, "segments": [], "lang": "ru", "cuts": [], "loud": n, "motion": n,
         "events": [], "score": n, "letterbox": None, "src_title": "", "content": "auto"}
    st = {**B.DEFAULTS, "content": "auto", "subs": "none", "quality": "fast", "_uid": 1}
    got = []
    pipeline.render(src, tmp_path, st, A, [{"start": 0.0, "end": 4.0, "title": "Т", "cover": "ОН ВСЁ ЗНАЛ", "score": 1}],
                    lambda t: None, lambda r: got.append((r["cover"].name, r["cover_text"])))
    assert got == [("c.jpg", "ОН ВСЁ ЗНАЛ")]


def _batch(monkeypatch, urls, queued=(), guests=(), text="", test=None):
    q = asyncio.Queue()
    for j in queued:
        q.put_nowait({"over": {}, **j} if isinstance(j, dict) else {"url": j, "over": {}})
    monkeypatch.setattr(B, "queue", q)
    monkeypatch.setattr(B, "GUESTS", set(guests))
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B.testrun, "take", lambda uid: test)
    monkeypatch.setattr(B, "STATE", {**B.STATE, "job": None})
    sent = []

    async def answer(text, **k):
        sent.append(text)
        return SimpleNamespace(message_id=1)
    m = SimpleNamespace(text=text or "\n".join(urls), from_user=SimpleNamespace(id=7), chat=SimpleNamespace(id=7), answer=answer)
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


def test_guest_and_owner_do_not_block_each_other(monkeypatch):
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "uid": 7}], guests=[7])[0] == 1   # тот же гость — дубль
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "uid": 1}], guests=[7])[0] == 2   # гость после владельца
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "uid": 8}], guests=[8])[0] == 2   # владелец после гостя
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "uid": 1}])[0] == 1   # два владельца — каналы общие


def test_probe_does_not_replace_real_job(monkeypatch):
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "over": {"test": 1}}])[0] == 2
    assert _batch(monkeypatch, [A1, A2], test={"test": 1})[0] == 2   # проба первой ссылки + настоящая нарезка


def test_same_ranges_after_restart(monkeypatch):
    text = f"1:20-2:05 {A1}\n{C1}"
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "over": {"ranges": [[80, 125]]}}], text=text)[0] == 1
    assert _batch(monkeypatch, [A1, C1], queued=[{"url": A2, "over": {"ranges": [[5, 9]]}}], text=text)[0] == 2


def test_single_link_uses_sender(monkeypatch):
    """enqueue сравнивает и отправителя: видео гостя не мешает владельцу."""
    q = asyncio.Queue()
    q.put_nowait({"url": A2, "over": {}, "uid": 8})
    monkeypatch.setattr(B, "queue", q)
    monkeypatch.setattr(B, "GUESTS", {8})
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B, "STATE", {**B.STATE, "job": None, "busy": False})

    async def answer(text, **k):
        return SimpleNamespace(message_id=1)
    for uid, size in ((7, 2), (7, 2), (8, 2)):
        m = SimpleNamespace(from_user=SimpleNamespace(id=uid), chat=SimpleNamespace(id=uid), answer=answer)
        asyncio.run(B.enqueue(m, {"type": "new", "src": "url", "url": A1, "over": {}}))
        assert q.qsize() == size
