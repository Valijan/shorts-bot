"""Кэш анализа рядом с исходником и учёт уже нарезанных моментов."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import pipeline, srccache  # noqa: E402


def _src(tmp_path, monkeypatch):
    monkeypatch.setattr(srccache, "ROOT", tmp_path / "sources")
    monkeypatch.setattr(srccache, "KEEP_DAYS", 3)
    f = srccache.dir_for("abc") / "source.mp4"
    f.write_bytes(b"x" * 100)
    return f


def test_analysis_roundtrip_and_invalidation(tmp_path, monkeypatch):
    src = _src(tmp_path, monkeypatch)
    A = {"dur": 60.0, "loud": np.arange(3.0), "score": np.ones(2), "motion": np.zeros(1), "letterbox": (0, 10, 100, 80),
         "segments": [{"s": 1.0, "e": 2.0, "t": "привет"}], "content": "movie"}
    extra = {"content": "movie", "subs": "ru"}
    srccache.save_analysis(src, extra, A)
    got = srccache.load_analysis(src, extra)
    assert got["dur"] == 60 and list(got["loud"]) == [0, 1, 2] and got["letterbox"] == (0, 10, 100, 80)
    assert srccache.load_analysis(src, {**extra, "subs": "en"}) is None    # другие настройки — заново
    src.write_bytes(b"y" * 200)
    assert srccache.load_analysis(src, extra) is None                       # другой файл — заново


def test_analyze_uses_cache(tmp_path, monkeypatch):
    src = _src(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(pipeline, "_analyze", lambda s, st, p: calls.append(1) or {"dur": 5.0, "loud": np.zeros(1)})
    st = {"content": "movie"}
    pipeline.analyze(src, st, lambda m: None)
    pipeline.analyze(src, st, lambda m: None)
    assert calls == [1]


def test_not_cached_outside_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(srccache, "ROOT", tmp_path / "sources")
    f = tmp_path / "job" / "source.mp4"
    f.parent.mkdir()
    f.write_bytes(b"x")
    srccache.save_analysis(f, {}, {"dur": 1})
    assert not (f.parent / srccache.ANALYSIS).exists() and srccache.used_spans(f) == []


def test_used_spans_and_fresh(tmp_path, monkeypatch):
    src = _src(tmp_path, monkeypatch)
    srccache.add_used(src, [(10, 40), (100, 130)])
    srccache.add_used(src, [(10, 40)])
    prev = srccache.used_spans(src)
    assert prev == [(10.0, 40.0), (100.0, 130.0)]
    clips = [{"start": 20, "end": 50}, {"start": 35, "end": 65}, {"start": 200, "end": 230},
             {"start": 0, "end": 1, "beats": [(105, 125, "scene"), (0, 1, "hook")]}]
    got = pipeline.fresh(clips, prev)
    assert [c["start"] for c in got] == [35, 200]   # 20–50 занят на 2/3, 35–65 — на 1/6


def test_overlap_share():
    assert srccache.overlap_share(0, 10, [(0, 5), (3, 8)]) == 0.8
    assert srccache.overlap_share(0, 10, []) == 0


def test_listing_and_remove(tmp_path, monkeypatch):
    src = _src(tmp_path, monkeypatch)
    srccache.mark_done("abc", src, {"url": "https://youtu.be/x"})
    (src.parent / "title.txt").write_text("Фильм", encoding="utf-8")
    srccache.add_used(src, [(1, 5)])
    items = srccache.listing()
    assert items[0]["title"] == "Фильм" and items[0]["used"] == 1 and items[0]["origin"]["url"]
    srccache.IN_USE.add("abc")
    assert not srccache.remove("abc")
    srccache.IN_USE.discard("abc")
    assert srccache.remove("abc") and srccache.listing() == []
    assert not srccache.remove("../x")
