"""Короткая версия ролика фильма до 59 с при блокировке по заявке Content ID."""
import json

from app import shortfix


def test_plan_keeps_edit_and_cuts_after_a_line():
    speech = [(0.2, 10.0), (10.5, 40.0), (41.0, 49.5), (50.5, 62.0), (63.0, 150.0)]
    keep = shortfix.plan(dur=176.0, body_end=168.0, speech=speech)
    assert keep[-1] == (168.0, 176.0)                      # эдит про героя на месте
    assert keep[0] == (0.0, 49.75)                          # конец реплики, а не середина следующей
    assert sum(b - a for a, b in keep) <= 59.0


def test_plan_without_edit_and_long_silence():
    keep = shortfix.plan(dur=150.0, body_end=None, speech=[(0.0, 20.0)])
    assert keep == [(0.0, 58.8)]                            # после реплики тишина/драка — до предела
    keep = shortfix.plan(dur=150.0, body_end=None, speech=[(0.0, 150.0)])
    assert keep == [(0.0, 58.8)]                            # одна длинная реплика — режем по пределу


def test_blocked_world():
    assert shortfix.blocked_world({"allowed": []})
    assert shortfix.blocked_world({"blocked": ["X%d" % i for i in range(200)]})
    assert not shortfix.blocked_world({"blocked": ["RU", "BY", "KZ", "UZ", "US", "GB", "DE", "FR"]})   # 8 стран
    assert not shortfix.blocked_world({})


def test_stash_build_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(shortfix, "DIR", tmp_path / "sf")
    made = []
    monkeypatch.setattr(shortfix, "make", lambda src, dst, keep: (made.append(keep), dst.write_bytes(b"x"))[1])
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"v")
    meta = {"chan": "kino", "dur": 170.0, "body_end": 162.0, "speech": [(0, 40), (41, 52)], "title": "T", "key": "k"}
    assert not shortfix.stash("g1", mp4, {**meta, "chan": "game"}, "https://youtube.com/shorts/abcdefghijk", 1)
    assert not shortfix.stash("s1", mp4, {**meta, "dur": 55.0}, "https://youtube.com/shorts/abcdefghijk", 1)
    assert shortfix.stash("c1", mp4, meta, "https://youtube.com/shorts/abcdefghijk", 7)
    assert not mp4.exists() and [cid for cid, _ in shortfix.items()] == ["c1"]
    out = tmp_path / "outbox"
    new = shortfix.build("c1", out)
    assert new == "c1s" and (out / "c1s.mp4").exists()
    m = json.loads((out / "c1s.json").read_text())
    assert m["key"] == "k|short" and m["short_of"].endswith("abcdefghijk") and m["dur"] <= 59
    assert made[0][-1] == (162.0, 170.0)
    assert shortfix.build("c1", out) is None                 # второй раз не делаем


def test_make_real_file(tmp_path):
    import subprocess
    src = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=12:r=30", "-f", "lavfi",
                    "-i", "sine=d=12", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(src)], check=True)
    dst = shortfix.make(src, tmp_path / "out.mp4", [(0.0, 4.0), (9.0, 12.0)])
    from app import media
    assert abs(media.probe(dst)["duration"] - 7.0) < 0.2
