"""Качество клипов: длина и границы, субтитры, писк, тизер, поворот, сбой ИИ."""
import re
import subprocess
import sys
import time

import numpy as np
import pytest

from app import ai, media, pipeline, srccache, subs


def _w(s, e, w="да"):
    return {"s": s, "e": e, "w": w}


def _seg(*ws):
    return {"s": ws[0]["s"], "e": ws[-1]["e"], "t": " ".join(w["w"] for w in ws), "words": list(ws)}


def _clip(s, e, score=5, type="kill", **k):
    return {"start": s, "end": e, "score": score, "type": type, **k}


# ---------- моменты игр ----------

def test_game_short_moment_is_padded_and_long_one_trimmed():
    got = ai.snap_game([_clip(100, 106, 9), _clip(200, 260, 8), _clip(300, 360, 7, "tip")], [], 1000, 15, 30)
    a, b, c = got
    assert a["end"] - a["start"] == pytest.approx(15) and a["start"] < 100 and a["end"] > 106
    assert (b["start"], b["end"]) == (230, 260)   # финал серии килов
    assert (c["start"], c["end"]) == (300, 330)


def test_game_moments_do_not_overlap_or_enter_busy():
    got = ai.snap_game([_clip(100, 120, 9), _clip(118, 140, 8), _clip(105, 115, 7), _clip(142, 146, 6)],
                       [], 1000, 15, 30, busy=[(160, 200)])
    spans = sorted((c["start"], c["end"]) for c in got)
    assert spans[0] == (100, 120) and spans[1] == (120, 140) and len(spans) == 3
    assert spans[2][0] >= 140 and spans[2][1] <= 160 and spans[2][1] - spans[2][0] == pytest.approx(15)
    assert ai.snap_game([_clip(205, 209)], [], 214, 15, 30, busy=[(160, 200)]) == []   # места на 15 с нет


def test_game_edges_leave_words_whole():
    segs = [_seg(_w(99.5, 100.5, "погнали")), _seg(_w(119.8, 120.6, "красавчик"))]
    c, = ai.snap_game([_clip(100, 120)], segs, 1000, 15, 30)
    assert c["start"] <= 99.5 and c["end"] >= 120.6
    word = [_seg(_w(129.5, 130.6, "красавчик"))]
    full, = ai.snap_game([_clip(100, 130, type="tip")], word, 1000, 15, 30)
    assert full["end"] <= 129.5   # до конца слова не влезает — режем перед ним
    kill, = ai.snap_game([_clip(100, 130)], word, 1000, 15, 30)
    assert kill["end"] >= 130.6 and kill["end"] - kill["start"] <= 30   # у кила жертвуем началом
    shout, = ai.snap_game([_clip(100, 130)], [_seg(_w(123, 131.6, "аааа"))], 1000, 15, 30)
    assert (shout["start"], shout["end"]) == (100, 130)   # растянутая метка не съедает кил


def test_game_moment_at_video_edge_and_tiny_video():
    c, = ai.snap_game([_clip(0, 4)], [], 1000, 15, 30)
    assert c["start"] == 0 and c["end"] == 15
    c, = ai.snap_game([_clip(3, 7)], [], 9.0, 15, 30)
    assert (c["start"], c["end"]) == (0, 9)
    assert ai.snap_game([_clip(50, 40), _clip(2000, 2020)], [], 1000, 15, 30) == []


def test_choose_checks_ai_moments(monkeypatch):
    monkeypatch.setattr(pipeline.cfg, "LLM_ON", True)
    monkeypatch.setattr(ai, "pick_llm", lambda *a: [_clip(100.0, 104.0, 9), _clip(102.0, 125.0, 8)])
    A = {"dur": 600.0, "segments": [], "cuts": [], "events": [], "score": np.zeros(600), "lang": "ru",
         "content": "mlbb", "loud": np.zeros(600)}
    got = pipeline.choose(A, {"content": "mlbb"}, 5)
    assert got and all(c["end"] - c["start"] >= 15 for c in got)
    assert all(a["end"] <= b["start"] for a, b in zip(got, got[1:]))


# ---------- фильмы ----------

def test_film_limit_keeps_best_scenes_in_film_order():
    clips = [_clip(0, 150, 3), _clip(1000, 1150, 9), _clip(2000, 2150, 5), _clip(3000, 3140, 8)]
    got = pipeline.cap_film(clips, {"kino_cap": 5})
    assert [c["start"] for c in got] == [1000, 3000]
    assert len(pipeline.cap_film(clips, {"kino_cap": 1})) == 1


def test_film_limit_keeps_parts_without_holes():
    parts = [_clip(k * 60, k * 60 + 60, 9, series="s", part=k + 1, parts=3) for k in range(3)]
    got = pipeline.cap_film([_clip(900, 960, 1)] + parts, {"kino_cap": 2})
    assert [(c["part"], c["parts"]) for c in got] == [(1, 2), (2, 2)]


def _talk(a, b, step=5.0):
    return [_seg(_w(t, t + step - 1, f"r{t}")) for t in np.arange(a, b, step)]


def test_short_story_grows_to_minimum():
    c = _clip(300, 700, beats=[(700.0, 703.0, "hook"), (300.0, 320.0, "setup"), (690.0, 715.0, "climax")])
    got, = ai.snap_story([c], _talk(100, 1000), [], 2000, 120, 168)
    body = [b for b in got["beats"] if b[2] != "hook"]
    assert 120 <= pipeline.clip_len(got) <= 168
    assert [b[2] for b in got["beats"]] == ["hook", "setup", "climax"] and body[0][1] <= body[1][0]


def test_story_pieces_do_not_grow_into_each_other():
    beats = [(100.0, 110.0, "setup"), (112.0, 125.0, "climax")]
    got = ai._grow(beats, _talk(90, 140), [], 145, 120, 168)
    assert got[0][1] <= got[1][0] and got[0][0] >= 89 and got[1][1] <= 145


@pytest.mark.parametrize("gap", [0.0, 0.1, 0.3])
def test_talk_clip_ends_with_its_phrase(gap):
    segs = [_seg(*[_w(t + k / 2, t + k / 2 + 0.5) for k in range(8)]) for t in np.arange(0, 100, 4 + gap)]
    c, = ai.snap([_clip(segs[2]["s"], segs[9]["e"] - 0.3)], segs, [], 200, 15, 59)
    assert 0 <= c["end"] - segs[9]["e"] <= min(gap, 0.25) + 0.001


def _story(a, score):
    return _clip(a, a + 25, score, beats=[(a, a + 24.0, "setup"), (a + 30.0, a + 54.0, "climax")])


def test_growing_story_does_not_push_out_neighbours_or_enter_used():
    segs = _talk(0, 1000)
    got = ai.snap_story([_story(100.0, 9), _story(165.0, 8), _story(400.0, 7)], segs, [], 1000, 120, 168)
    assert len(got) == 3
    spans = sorted((s, e) for c in got for s, e, _ in c["beats"])
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))
    c, = ai.snap_story([_story(165.0, 8)], segs, [], 1000, 120, 168, busy=[(100, 160)])
    assert min(b[0] for b in c["beats"]) >= 160 and pipeline.clip_len(c) >= 120


# ---------- субтитры ----------

def test_words_never_share_the_screen():
    ws = [_w(1, 2, "привет"), _w(1.1, 2.0, "Привет,"), _w(1.6, 2.4, "друг"), _w(1.6, 2.6, "мой"), _w(3, 3.3, "да"),
          _w(3.4, 3.7, "да")]
    got = subs.one_line(ws)
    assert [w["w"] for w in got] == ["привет", "друг", "мой", "да", "да"]
    assert all(a["e"] <= b["s"] and a["e"] > a["s"] for a, b in zip(got, got[1:]))


@pytest.mark.parametrize("movie", [True, False])
def test_story_subtitles_do_not_overlap(tmp_path, movie):
    segs = [_seg(_w(5, 5.8, "второй"), _w(5.9, 7, "кусок")), _seg(_w(4, 5.4, "первый"), _w(5.5, 6.2, "кусок"))]
    subs.build_ass(tmp_path / "a.ass", segs, 0, 10, style={"movie": movie, "words": 1})
    rx = re.compile(r"Dialogue: \d,(\d+):(\d+):([\d.]+),(\d+):(\d+):([\d.]+),(?:Movie|Sub),")
    spans = sorted({(float(m[3]), float(m[6])) for m in rx.finditer((tmp_path / "a.ass").read_text(encoding="utf-8"))})
    assert len(spans) >= 3 and all(a[1] <= b[0] + 0.011 for a, b in zip(spans, spans[1:]))


# ---------- ИИ ----------

def test_broken_ai_answer_is_saved_or_asked_again(monkeypatch):
    cut = '{"clips":[{"start":1,"end":20,"title":"a"},{"start":30,"end":50,"title":"b"},{"start":60,"en'
    calls = []

    def answer(*texts):
        it = iter(texts)
        monkeypatch.setattr(ai, "_claude", lambda *a, **k: calls.append(1) or next(it))
    answer(cut)
    assert [c["start"] for c in ai.pick_llm([], 5, 15, 30, "ru", "mlbb")] == [1, 30] and len(calls) == 1
    answer("извините, {не вышло}", '```json\n{"clips":[{"start":1,"end":20}]}\n```')
    assert len(ai.pick_llm([], 5, 15, 30, "ru", "mlbb")) == 1 and len(calls) == 3
    answer('{"clips":[]}')
    assert ai.pick_llm([], 5, 15, 30, "ru", "mlbb") == []
    answer("нет", "нет")
    with pytest.raises(ValueError):
        ai.pick_llm([], 5, 15, 30, "ru", "mlbb")


def test_claude_has_a_time_limit(monkeypatch):
    seen = {}

    class Client:
        def __init__(self, **k):
            seen.update(k)
            self.messages = self

        def create(self, **k):
            return type("M", (), {"content": []})()
    monkeypatch.setattr("anthropic.Anthropic", Client)
    ai._anthropic([], 10)
    assert seen["timeout"] * (seen["max_retries"] + 1) < 30 * 60   # раньше сторожа


def test_analysis_made_without_ai_expires(monkeypatch, tmp_path):
    saved = {}
    monkeypatch.setattr(srccache, "save_analysis", lambda s, e, A: saved.update(A=A))
    monkeypatch.setattr(srccache, "load_analysis", lambda s, e: saved.get("A"))
    runs = []

    def fake(src, st, progress):
        runs.append(1)
        if len(runs) == 1:
            ai._failed()
        return {"dur": 1}
    monkeypatch.setattr(pipeline, "_analyze", fake)
    go = lambda: pipeline.analyze(tmp_path / "v.mp4", {}, lambda s: None)
    go(), go()
    assert len(runs) == 1   # сразу же (перезапуск, «ещё клипы») — тот же разбор
    saved["A"]["ai_failed"] = time.time() - 3600
    go(), go()
    assert len(runs) == 2 and "ai_failed" not in saved["A"]


# ---------- видео ----------

def _video(path, d=8, size="320x180", fps=30):
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:d={d}:r={fps}",
               "-f", "lavfi", "-i", f"sine=d={d}", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-shortest", str(path)])


def test_phone_video_size_follows_rotation(tmp_path):
    _video(tmp_path / "a.mp4", 1)
    media.run(["ffmpeg", "-y", "-v", "error", "-display_rotation", "90", "-i", str(tmp_path / "a.mp4"),
               "-c", "copy", str(tmp_path / "r.mp4")])
    info = media.probe(tmp_path / "r.mp4")
    assert (info["w"], info["h"]) == (180, 320)
    media.extract(tmp_path / "r.mp4", 0, 0.5, tmp_path / "x.mp4")
    out = media.probe(tmp_path / "x.mp4")
    assert (out["w"], out["h"]) == (180, 320)
    assert media._rotation({"tags": {"rotate": "270"}}) % 180 == 90 and media._rotation({}) == 0


def test_teaser_reads_only_the_bright_moment(tmp_path, monkeypatch):
    _video(tmp_path / "a.mp4")
    cmds, real = [], media.run
    monkeypatch.setattr(media, "run", lambda cmd, *a, **k: cmds.append(cmd) or real(cmd, *a, **k))
    media.teaser(tmp_path / "a.mp4", 6.0, tmp_path / "t.mp4")
    assert media.probe(tmp_path / "t.mp4")["duration"] == pytest.approx(9.5, abs=0.15)
    assert "trim=start" not in " ".join(cmds[0]) and cmds[0].count("-i") == 2


def test_hung_tools_are_stopped():
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    t = time.time()
    r = media.quiet(sleeper, 1, text=True)
    assert r.returncode == 124 and r.stdout == ""
    p = subprocess.Popen(sleeper, stdout=subprocess.PIPE)
    g = media.StallGuard(p, 1)
    assert p.stdout.read(10) == b"" and time.time() - t < 12
    p.wait()
    with pytest.raises(RuntimeError, match="завис"):
        g.check("просмотр видео")


@pytest.mark.parametrize("sub", ["none", "en"])
def test_swearing_is_beeped_whatever_the_subtitles(tmp_path, monkeypatch, sub):
    src = tmp_path / "s.mp4"
    _video(src, 6)
    beeps = []
    monkeypatch.setattr(media, "beep", lambda a, b, spans: beeps.append(spans) or (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(pipeline.cfg, "LLM_ON", True)
    monkeypatch.setattr(ai, "translate", lambda segs, t: [{**s, "t": "damn", "words": []} for s in segs])
    A = {"info": media.probe(src), "dur": 6.0, "lang": "ru", "cuts": [], "events": [], "content": "auto",
         "score": np.zeros(6), "segments": [_seg(_w(1.0, 1.4, "ну"), _w(2.0, 2.5, "блядь"))]}
    st = {"content": "auto", "subs": sub, "censor": "on", "cover": "off", "quality": "fast", "fx": "off",
          "jumpcut": "off", "music": "off", "loop": "off", "pbar": "off", "teaser": "off"}
    out = pipeline.render(src, tmp_path, st, A, [_clip(0.0, 5.0, title="т", type="best")], lambda s: None)
    assert out and beeps == [[(2.0, 2.5)]]
