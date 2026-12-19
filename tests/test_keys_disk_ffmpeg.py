"""Ключи ИИ только явно, ограничение времени ffmpeg, место на диске перед скачиванием."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B  # noqa: E402
from app import disk, media  # noqa: E402

GB = disk.GB


def test_key_regex_strict_and_loose():
    other = "sk-proj-" + "a" * 40
    assert not B.KEY_RE.search(other) and B.LOOSE_KEY_RE.search(other)
    assert B.KEY_RE.search("sk-ant-api03-" + "b" * 40)
    assert B.KEY_RE.search("AIza" + "c" * 35)
    assert not B.KEY_RE.search("sk-abc" + "d" * 30 + " https://api.mwapi.dev")
    assert not B.LOOSE_KEY_RE.search("https://site/watch?v=1&t=sk-" + "h" * 25)   # ссылка, а не ключ


def test_parse_key_arg_needs_explicit_https_base():
    mid = "sk-" + "e" * 30
    assert B.parse_key_arg(mid)[2]   # без адреса и без сохранённого — ошибка, ключ не уходит
    assert "https://" in B.parse_key_arg(mid + " http://api.example.com")[2]
    assert B.parse_key_arg(mid + " https://api.mwapi.dev/") == (mid, "https://api.mwapi.dev", "")
    assert B.parse_key_arg(mid, "https://api.mwapi.dev") == (mid, "https://api.mwapi.dev", "")
    assert B.parse_key_arg(mid, "http://api.mwapi.dev")[2]   # сохранённый адрес без https — ключ не отправляем
    ant = "sk-ant-" + "f" * 30
    assert B.parse_key_arg(ant) == (ant, "", "")
    gem = "AIza" + "g" * 35
    assert B.parse_key_arg(gem + " https://x.io") == (gem, "", "")


def test_ffmpeg_timeout_stops_hung_process():
    with pytest.raises(RuntimeError, match="завис: не закончил за 1 с"):
        media.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
    assert "ffmpeg завис" in B.friendly_error(RuntimeError("ffmpeg завис: x не закончил за 25 мин"))


def test_disk_shortage_math():
    assert disk.need(0, 5) == 5 * GB
    assert disk.need(2 * GB, 5) == 11 * GB
    assert disk.shortage(50 * GB, 1 * GB, 5) == 0
    assert disk.shortage(3 * GB, 2 * GB, 5) == 8 * GB
    assert disk.need(2 * GB, 5, disk.FACTOR_HAVE) == 9 * GB   # файл уже на диске: только монтаж и клипы


def test_disk_ensure_cleans_then_refuses(tmp_path):
    calls = []
    free = iter([3 * GB, 3 * GB])
    with pytest.raises(RuntimeError, match="Мало места"):
        disk.ensure(tmp_path, 2 * GB, cleanup=lambda: calls.append(1), free_fn=lambda p: next(free))
    assert calls == [1]
    freed = iter([3 * GB, 20 * GB])   # после чистки кэша места хватило
    disk.ensure(tmp_path, 2 * GB, cleanup=lambda: None, free_fn=lambda p: next(freed))
    msg = B.friendly_error(RuntimeError("Мало места на диске: свободно 3.0 ГБ, а нужно 11.0 ГБ."))
    assert msg.startswith("Мало места")


def test_run_uses_timeout(monkeypatch):
    seen = {}

    def fake(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(media.subprocess, "run", fake)
    media.run(["ffmpeg", "-version"])
    assert seen["timeout"] == media.FFMPEG_TIMEOUT


def test_ytdl_checks_disk_before_download(monkeypatch, tmp_path):
    import yt_dlp
    order = []

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, *a, **k):
            return {"title": "t", "requested_formats": [{"filesize": 3 * GB}, {"filesize_approx": GB}]}

        def process_ie_result(self, *a, **k):
            order.append("download")
            raise RuntimeError("stop")

    def ensure(path, size, cleanup=None):
        order.append(("disk", size))
        raise RuntimeError("Мало места на диске: тест")
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(B.disk, "ensure", ensure)
    with pytest.raises(RuntimeError, match="Мало места"):
        B.ytdl("https://youtu.be/abc123", tmp_path)
    assert order == [("disk", 4 * GB)]
