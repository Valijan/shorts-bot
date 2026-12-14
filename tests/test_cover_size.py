"""Обложка — 1080×1920 с текстом, и с замазкой логотипа тоже."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import cover, media  # noqa: E402


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")
@pytest.mark.parametrize("logos", [None, [(560, 4, 60, 30)]])
def test_cover_is_full_size(tmp_path, logos):
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:d=4",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    out = cover.make(src, media.probe(src), 2.0, 0.5, 0.45, "ТЕСТ ОБЛОЖКИ", tmp_path / "c.jpg", logos=logos)
    assert out and out.exists()
    info = media.probe(out)
    assert (info["w"], info["h"]) == (cover.W, cover.H) == (1080, 1920)
