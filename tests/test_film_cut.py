"""Фильмы: склейки в тёмных сценах, лицо в каждом плане, свет (OpenSpec film-cut)."""
import subprocess

import pytest

from app import media, outro, pipeline, reframe


def _film(path, *colors, sec=1.0):
    ins = [x for c in colors for x in ("-f", "lavfi", "-t", str(sec), "-i", f"color=c={c}:s=320x144:r=30")]
    n = len(colors)
    subprocess.run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex",
                    "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0", "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    return path


def test_dark_cuts_are_found(tmp_path):
    f = _film(tmp_path / "f.mp4", "0x080808", "0x181818", "0x0a0a14", "0x202018")
    got = media.cut_points(f)
    assert got == pytest.approx([1.0, 2.0, 3.0], abs=0.02) and all(x < k for x, k in zip(got, (1, 2, 3)))
    assert media.cut_points(f, 1.5, 1.0) == pytest.approx([0.5], abs=0.05)
    assert media.cut_points(f, 0.1, 0.8) == []


def _plan(monkeypatch, samples, cuts, dur, **kw):
    monkeypatch.setattr(reframe, "_analyze", lambda c: (samples, 0.25))
    return reframe.plan("x", cuts, dur, 1920, 862, "crop", **kw)


def _s(t, x=None, lum=0.4):
    return {"t": t, "faces": [(x, 60, 0.9)] if x else [], "mx": None, "mc": 0.0, "lum": lum}


def test_short_shot_stays_on_its_own_face(monkeypatch):
    ss = [_s(i / 5, 100) for i in range(10)] + [_s(2.0, 400), _s(2.2, 400)] + [_s(2.4 + i / 5, 100) for i in range(8)]
    film = _plan(monkeypatch, ss, [2.0, 2.4], 4.0, film=True)
    assert film[1]["keys"][0][1] > film[0]["keys"][0][1] + 500
    old = _plan(monkeypatch, ss, [2.0, 2.4], 4.0)
    assert old[1]["keys"][0][1] == old[0]["keys"][0][1] and "gamma" not in old[0]


def test_short_shot_without_face_keeps_neighbour(monkeypatch):
    ss = [_s(i / 5, 100) for i in range(10)] + [_s(2.0), _s(2.2)] + [_s(2.4 + i / 5, 400) for i in range(8)]
    film = _plan(monkeypatch, ss, [2.0, 2.4], 4.0, film=True)
    assert film[1]["keys"][0][1] == film[0]["keys"][0][1]


def test_only_dark_shots_are_lifted(monkeypatch):
    ss = [_s(i / 5, 100, 0.1) for i in range(10)] + [_s(2 + i / 5, 100, 0.6) for i in range(10)]
    dark, light = _plan(monkeypatch, ss, [2.0], 4.0, film=True)
    assert dark["gamma"] > 1.4 and light["gamma"] == 1.0


@pytest.mark.parametrize("exact,want", [([1.0, 2.0], [1.0, 2.0, 5.0 - 1 / 60]), (None, [1.05, 5.0])])
def test_exact_cuts_join_known_ones(monkeypatch, tmp_path, exact, want):
    """Стык кусков истории остаётся, даже если картинки похожи; поиск упал — работаем по разбору фильма."""
    seen = []

    def cuts(p):
        if exact is None:
            raise RuntimeError("нет кадров")
        return list(exact)
    monkeypatch.setattr(media, "cut_points", cuts)
    monkeypatch.setattr(reframe, "plan", lambda raw, c, *a, **k: seen.append(c) or [])
    monkeypatch.setattr(reframe, "render", lambda *a, **k: None)
    pipeline._frame_movie("r", tmp_path, [1.05, 5.0], 8.0, {"w": 1920, "h": 862})
    assert seen == [pytest.approx(want)]


def test_edit_skips_shot_with_hidden_cut(monkeypatch, tmp_path):
    scene = [{"t": 10.0, "w": 0.5, "x": 0.5, "feat": None}, {"t": 30.0, "w": 0.3, "x": 0.4, "feat": None}]
    monkeypatch.setattr(outro, "_scene_faces", lambda *a: scene)
    monkeypatch.setattr(outro, "_recognizer", lambda: None)
    monkeypatch.setattr(media, "cut_points", lambda p, t, d: [1.0] if t < 15 else [])
    got = outro.find_hero_shots("f", 0, 60, [], tmp_path, 2.0, {"w": 1920, "h": 862, "duration": 60.0}, {})
    assert [round(p[0]) for p in got] == [29]


def test_flash_is_not_a_cut(tmp_path):
    f = tmp_path / "f.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "3", "-i", "color=c=0x101010:s=320x144:r=30",
                    "-vf", "drawbox=color=0x808080:t=fill:enable='between(n,40,45)'", "-pix_fmt", "yuv420p", str(f)],
                   check=True)
    assert media.cut_points(f) == []


def test_unreadable_clip_is_an_error(tmp_path, monkeypatch):
    (tmp_path / "f.mp4").write_bytes(b"x")
    monkeypatch.setattr(media, "probe", lambda p: {"fps": 30.0})
    with pytest.raises(RuntimeError):
        media.cut_points(tmp_path / "f.mp4")


def test_lift_keeps_black(tmp_path):
    """Тёмная середина светлее, чёрное остаётся чёрным."""
    f = _film(tmp_path / "f.mp4", "black", "0x303030")
    (tmp_path / "s.ass").write_text(
        "[Script Info]\nPlayResX: 108\n[V4+ Styles]\nFormat: Name,Fontname\nStyle: D,Arial\n"
        "[Events]\nFormat: Layer,Start,End,Style,Text\n")
    reframe.render(f, tmp_path / "o.mp4", "s.ass", [{"s": 0.0, "e": 2.0, "kind": "track", "keys": [(0.0, 0)],
                                                    "gamma": 1.5}], 320, 144, out_w=108, out_h=192)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "o.mp4"), "-vf", "fps=1,scale=1:1",
                          "-pix_fmt", "gray", "-f", "rawvideo", "-"], capture_output=True).stdout
    assert raw[0] <= 2 and raw[-1] > 0x48
