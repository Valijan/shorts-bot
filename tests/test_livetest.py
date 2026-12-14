"""/livetest: тестовый ролик 15 с и отчёт (без YouTube)."""
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import livetest, media  # noqa: E402


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")
def test_make_clip(tmp_path):
    clip, thumb = livetest.make_clip(tmp_path)
    info = media.probe(clip)
    assert 14 <= info["duration"] <= 16 and info["audio"] and info["h"] > info["w"]
    assert thumb.stat().st_size > 1000


def test_report():
    text = livetest.report([("Загрузка", True, "https://youtu.be/x"), ("Обложка <b>", False, "нет")])
    assert "1 из 2" in text and "✅ Загрузка" in text and "❌ Обложка &lt;b&gt;" in text
