"""Тесты кэша исходников (перерезка без повторного скачивания). Запуск: python -m pytest tests"""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import srccache  # noqa: E402


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(srccache, "ROOT", tmp_path / "sources")
    monkeypatch.setattr(srccache, "RECUT", tmp_path / "recut")
    monkeypatch.setattr(srccache, "KEEP_DAYS", 3)
    monkeypatch.setattr(srccache, "MAX_GB", 20)
    srccache.IN_USE.clear()
    yield srccache
    srccache.IN_USE.clear()


def _put(c, key, size=10, age_days=0.0, done=True):
    d = c.dir_for(key)
    src = d / "source.mp4"
    src.write_bytes(b"x" * size)
    if done:
        c.mark_done(key, src)
    t = time.time() - age_days * 86400
    for f in d.iterdir():
        os.utime(f, (t, t))
    os.utime(d, (t, t))
    return src


def test_key_same_for_same_ident():
    assert srccache.key_for("yt", "abc") == srccache.key_for("yt", " abc ")
    assert srccache.key_for("yt", "abc") != srccache.key_for("tg", "abc")


def test_lookup_only_finished(cache):
    assert cache.lookup("k1") is None
    src = _put(cache, "k1")
    assert cache.lookup("k1") == src
    _put(cache, "k2", done=False)            # недокачанное не отдаём
    assert cache.lookup("k2") is None
    _put(cache, "k3", size=0)                 # пустой файл — тоже нет
    assert cache.lookup("k3") is None


def test_lookup_off(cache, monkeypatch):
    _put(cache, "k1")
    monkeypatch.setattr(cache, "KEEP_DAYS", 0)
    assert cache.lookup("k1") is None


def test_cleanup_old_and_partial(cache):
    _put(cache, "fresh", age_days=1)
    _put(cache, "old", age_days=4)
    _put(cache, "part_new", age_days=0.5, done=False)
    _put(cache, "part_old", age_days=2, done=False)
    cache.cleanup()
    left = {d.name for d in cache.ROOT.iterdir()}
    assert left == {"fresh", "part_new"}


def test_lookup_extends_life(cache):
    _put(cache, "k", age_days=2.9)
    cache.lookup("k")                         # использование продлевает срок
    os.utime(cache.ROOT / "k", (0, 0))
    cache.cleanup()
    assert (cache.ROOT / "k").is_dir()


def test_cleanup_keeps_busy(cache):
    _put(cache, "busy", age_days=10)
    _put(cache, "session", age_days=10)
    cache.IN_USE.add("busy")
    cache.cleanup(protect={str((cache.ROOT / "session").resolve())})
    assert (cache.ROOT / "busy").is_dir() and (cache.ROOT / "session").is_dir()


def test_cleanup_size_limit_drops_oldest(cache, monkeypatch):
    monkeypatch.setattr(cache, "MAX_GB", 25 / 2 ** 30)   # лимит 25 байт
    _put(cache, "a", size=10, age_days=2)
    _put(cache, "b", size=10, age_days=1)
    _put(cache, "c", size=10, age_days=0)
    cache.IN_USE.add("a")                     # самый давний, но занят — удаляется следующий
    cache.cleanup()
    left = {d.name for d in cache.ROOT.iterdir()}
    assert left == {"a", "c"}


def test_cleanup_off_removes_all(cache, monkeypatch):
    _put(cache, "k")
    monkeypatch.setattr(cache, "KEEP_DAYS", 0)
    cache.cleanup()
    assert not any(cache.ROOT.iterdir())


def test_recut_roundtrip(cache):
    cache.save_recut("r1", {"src_tg": "FILE", "src_name": "клип.mp4", "title": "Тест"})
    assert cache.load_recut("r1")["src_name"] == "клип.mp4"
    assert cache.load_recut("нет") is None
