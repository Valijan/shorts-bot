"""Теневой бан: по просадке просмотров, поиску и отметкам Studio — вердикт."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import shadow  # noqa: E402


def _setup(monkeypatch, new_views, found, claims=0):
    now = time.time()
    ids = [f"v{i:09d}a" for i in range(30)]
    views = {v: (new_views if i < 12 else 5000) for i, v in enumerate(ids)}
    monkeypatch.setattr(shadow.earn, "channel_shorts", lambda n, chan: ids)
    monkeypatch.setattr(shadow.earn, "_info", lambda v: {"views": views[v], "ts": now - (3 + ids.index(v)) * 86400,
                                                         "title": f"Клип {v} #oneshotmlbb #shorts", "desc": ""})
    monkeypatch.setattr(shadow, "_in_search", lambda q, v, n=30: found)
    monkeypatch.setattr(shadow, "_public", lambda v: {"ok": True, "age": 0})
    monkeypatch.setattr(shadow.ytupload, "copyright_check", lambda chan: {"ok": True, "claims": claims})

    class Y:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, *a, **k): return {"entries": [{"id": ids[0]}] if found else []}
    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Y)


def test_healthy(monkeypatch):
    _setup(monkeypatch, 4800, True)
    assert "🟢" in shadow.check("game", "#oneshotmlbb")


def test_shadowban_signs(monkeypatch):
    _setup(monkeypatch, 3, False, claims=4)
    out = shadow.check("game", "#oneshotmlbb")
    assert "🔴" in out and "Content ID — 4" in out
