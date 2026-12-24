"""Twitch вырезает в записи звук под чужой музыкой: такие моменты не берём и не выкладываем."""
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import backfill, media, night, qa  # noqa: E402

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")
LIST = """#EXTM3U
#EXT-X-TARGETDURATION:10
#EXTINF:10.000,
0.ts
#EXTINF:10.000,
1-muted.ts
#EXTINF:10.000,
2-muted.ts
#EXTINF:10.000,
3.ts
#EXTINF:5.500,
4-muted.mp4
#EXT-X-ENDLIST
"""


def _video(path, volume, dur=20):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=180x320:d={dur}", "-f", "lavfi",
                    "-i", f"sine=d={dur},volume='{volume}':eval=frame", "-shortest", "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    return path


def test_muted_parts_are_read_from_the_playlist():
    assert backfill.parse_muted(LIST) == [(10.0, 30.0), (40.0, 45.5)]
    assert backfill.parse_muted("#EXTM3U\n#EXTINF:10,\n0.ts\n") == []


def test_moments_touching_muted_parts_are_skipped():
    m = [{"start": 0, "end": 10}, {"start": 5, "end": 12}, {"start": 15, "end": 20}, {"start": 30, "end": 40}]
    assert backfill.with_sound(m, [(10.0, 30.0)]) == [m[0], m[3]]


def test_unknown_playlist_does_not_stop_the_run(monkeypatch):
    def run(*a, **k):
        raise FileNotFoundError("streamlink")
    monkeypatch.setattr(backfill.subprocess, "run", run)
    assert backfill.muted_spans("1") == []


def _night(monkeypatch, tmp_path, spans, grab=lambda *a: True):
    got, said, marks = [], [], []
    run = night.NightRun(["a"], 1, tmp_path / "n", lambda p, m, login: got.append(m["at"]), said.append, lambda: 0,
                         on_vod=lambda *a: marks.append(a),
                         vods={"a": {"id": "v1", "dur": 4000, "live": False, "ago": 10}})
    monkeypatch.setattr(night, "vod_chat", lambda *a, **k: ["x"])
    monkeypatch.setattr(night, "muted_spans", lambda vid: spans)
    monkeypatch.setattr(night, "grab", grab)
    monkeypatch.setattr(night, "find_moments", lambda *a, **k: [{"start": 100, "end": 140}, {"start": 500, "end": 540}])
    monkeypatch.setattr("app.chatmood.rank", lambda m: -m["start"])   # самый яркий — первый
    run.run()
    return got, " ".join(said), marks


def test_night_takes_the_next_moment_instead_of_a_muted_one(monkeypatch, tmp_path):
    got, said, _ = _night(monkeypatch, tmp_path, [(120.0, 300.0)])
    assert got == [500] and "пропускаю моментов: 1" in said


def test_silent_piece_does_not_take_a_place(monkeypatch, tmp_path):
    got, _, _ = _night(monkeypatch, tmp_path, [], grab=lambda vid, a, b, out, span: a + span[0] != 100)
    assert got == [500]


def test_fully_muted_recording_is_marked_as_done(monkeypatch, tmp_path):
    got, _, marks = _night(monkeypatch, tmp_path, [(0.0, 4000.0)])
    assert got == [] and marks == [("a", "v1")]


@ffmpeg
def test_silence_is_measured(tmp_path):
    assert media.silence(_video(tmp_path / "a.mp4", "1")) == 0
    assert media.silence(_video(tmp_path / "d.mp4", "if(lt(t,12),0.0003,1)")) == pytest.approx(12, abs=0.3)   # −80 дБ
    assert media.silence(_video(tmp_path / "b.mp4", "if(lt(t,12),0,1)")) == pytest.approx(12, abs=0.3)
    assert media.silence(_video(tmp_path / "c.mp4", "0.02")) == 0   # тихо, но звук есть


@ffmpeg
def test_muted_piece_is_not_given_to_editing(monkeypatch, tmp_path):
    real, volume = subprocess.run, "1"

    def run(cmd, **k):
        if cmd[0] == "streamlink":
            _video(Path(cmd[cmd.index("-o") + 1]).with_suffix(".mp4"), volume, 15)
            real(["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path / "m.mp4"), "-c:v", "copy", "-c:a", "aac",
                  "-f", "mpegts", str(tmp_path / "m.ts")], check=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real(cmd, **k)
    monkeypatch.setattr(backfill.subprocess, "run", run)
    out = tmp_path / "m.mp4"
    assert backfill.grab("1", 0, 10, out) and out.exists()
    volume = "0"
    assert not backfill.grab("1", 0, 10, out) and not out.exists()


@ffmpeg
def test_clip_with_cut_out_sound_is_not_published(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.ai, "read_frames", lambda imgs: {})
    exp = {"content": "mlbb", "title": "", "desc": ""}
    bad = qa.check(_video(tmp_path / "a.mp4", "if(lt(t,12),0,1)"), exp)
    assert not bad["ok"] and any("без звука" in p for p in bad["problems"])
    assert qa.check(_video(tmp_path / "b.mp4", "1"), exp)["ok"]


def test_catching_up_takes_a_spare_moment_instead_of_a_silent_one(monkeypatch, tmp_path):
    import threading
    all_m = [{"start": float(t), "end": t + 30.0} for t in (600, 1200, 1800)]
    got = []
    monkeypatch.setattr(backfill, "current_vod", lambda login: {"id": "1", "elapsed": 4000})
    monkeypatch.setattr(backfill, "vod_chat", lambda *a, **k: ["x"])
    monkeypatch.setattr(backfill, "find_moments", lambda *a, **k: all_m)
    monkeypatch.setattr(backfill, "muted_spans", lambda vid: [])
    monkeypatch.setattr(backfill, "strongest", lambda ms, n: ms[:n])
    monkeypatch.setattr(backfill.cfg, "LIVE_BACKFILL_MAX", 2)
    monkeypatch.setattr(backfill, "grab", lambda vid, a, b, out, span: a + span[0] != 600)
    backfill.Backfill("a", "A", tmp_path, threading.Event(), lambda p, m: got.append(m["at"]), lambda t: None)._run()
    assert got == [1200, 1800]


def test_network_failure_does_not_walk_the_whole_recording(monkeypatch, tmp_path):
    tried = []
    monkeypatch.setattr(night, "vod_chat", lambda *a, **k: ["x"])
    monkeypatch.setattr(night, "muted_spans", lambda vid: [])
    monkeypatch.setattr(night, "grab", lambda vid, a, b, out, span: tried.append(a + span[0]))
    monkeypatch.setattr(night, "find_moments", lambda *a, **k: [{"start": i, "end": i + 1} for i in range(40)])
    monkeypatch.setattr("app.chatmood.rank", lambda m: 0)
    night.NightRun(["a"], 10, tmp_path / "n", None, lambda t: None, lambda: 0,
                   vods={"a": {"id": "v", "dur": 4000, "live": False, "ago": 1}}).run()
    assert len(tried) == 5
