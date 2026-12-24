"""OpenSpec editor-cut: чей стрим, молчащий ИИ, истории и попытки, новая раскладка, субтитры фразами."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from app import ai, cards, editor, gamecam, pipeline, subs
from app import bot as B
from test_queue_reliability import Bot, _env, _job, _worker  # noqa: F401

CAMPS = {"sme": {"name": "Smetanduck", "label": "TWITCH: Smetanduck", "tags": "#SmetanaMlbb #СметанаМлбб"},
         "one": {"name": "Oneshot", "label": "TWITCH: ONESHOTMLBB", "tags": "#mlbb #oneshot_mlbb"}}


def _w(s, e, w="да"):
    return {"s": s, "e": e, "w": w}


def _seg(*ws):
    return {"s": ws[0]["s"], "e": ws[-1]["e"], "t": " ".join(w["w"] for w in ws), "words": list(ws)}


# ---------- 1.1 стример по тегам ----------

@pytest.mark.parametrize("owner,want", [("SMETANA", "sme"), ("Сметана", "sme"), ("Smetanina kuhnya", ""),
                                        ("Mobile Legends", ""), ("Кто-то ещё", "")])
def test_channel_is_known_by_campaign_tags(owner, want):
    st = {"content": "mlbb", "_camps": CAMPS}
    assert (pipeline._with_detected(st, {"content": "mlbb", "src_owner": owner}).get("camp_id") or "") == want


def test_tag_word_in_video_title_means_nothing():
    A = {"content": "mlbb", "src_owner": "Кулинар", "src_title": "Сметана или майонез"}
    assert not pipeline._with_detected({"content": "mlbb", "_camps": CAMPS}, A).get("camp_id")


def test_question_only_when_streamer_is_unknown():
    A = {"content": "mlbb", "src_owner": "Кто-то"}
    st = {"content": "mlbb", "_camps": CAMPS}
    assert pipeline.needs_camp(st, A)
    assert not pipeline.needs_camp(st, {**A, "src_owner": "SMETANA"})
    assert not pipeline.needs_camp({**st, "camp_force": "-"}, A)
    assert not pipeline.needs_camp({**st, "_camps": {}}, A)
    assert not pipeline.needs_camp({**st, "content": "movie"}, {**A, "content": "movie"})


# ---------- 1.2–1.3 вопросы до нарезки ----------

@pytest.fixture
def cut(monkeypatch, tmp_path):
    x = SimpleNamespace(bot=Bot(), alive=True, owner="Кто-то", analyzed=0, fetched=0, rendered=[])
    src = tmp_path / "v.mp4"
    src.write_bytes(b"x")

    async def fetch(*a):
        x.fetched += 1
        return src

    def analyze(*a):
        x.analyzed += 1
        return {"info": {"w": 1920, "h": 1080}, "dur": 900.0, "segments": [], "content": "mlbb", "lang": "ru",
                "src_owner": x.owner}

    async def render(s, sid, clips, *a):
        x.rendered.append(s["st"].get("camp_force"))
    monkeypatch.setattr(B, "ASK_HOLD", tmp_path / "ask.json")
    monkeypatch.setattr(B, "get_settings", lambda u: {**B.DEFAULTS, "content": "mlbb"})
    monkeypatch.setattr(B, "get_global", lambda: {"yt_mode": "off"})
    monkeypatch.setattr(B, "get_camps", lambda u: CAMPS)
    monkeypatch.setattr(B, "is_guest", lambda u: u == 7)
    monkeypatch.setattr(B.srccache, "used_spans", lambda s: [])
    monkeypatch.setattr(B.cfg, "LLM_ON", True)
    monkeypatch.setattr(ai, "alive", lambda: x.alive)
    monkeypatch.setattr(pipeline, "analyze", analyze)
    monkeypatch.setattr(pipeline, "choose", lambda *a, **k: [{"start": 1.0, "end": 20.0, "title": "т"}])
    monkeypatch.setattr(B, "_do_render", render)
    x.run = lambda **kw: _worker(monkeypatch, x.bot, [_job(1, **{"uid": 1, **kw})], fetch)
    x.held = lambda: json.loads(B.ASK_HOLD.read_text(encoding="utf-8")) if B.ASK_HOLD.exists() else {}
    return x


def test_unknown_stream_waits_for_owner(cut):
    cut.run()
    (rec,) = cut.held().values()
    assert rec["kind"] == "camp" and not cut.rendered


def test_known_stream_guest_and_answered_are_not_asked(cut):
    cut.owner = "SMETANA"
    cut.run()
    cut.owner = "Кто-то"
    cut.run(uid=7)
    cut.run(over={"camp_force": "-"})
    assert len(cut.rendered) == 3 and not cut.held()


def test_silent_ai_stops_before_download(cut):
    cut.alive = False
    cut.run()
    (rec,) = cut.held().values()
    assert rec["kind"] == "ai" and not cut.fetched
    cut.run(over={"no_ai_ok": 1, "camp_force": "sme"})   # «Резать без ИИ»
    assert cut.rendered == ["sme"]


def _press(data, bot):
    said = []

    async def answer(text="", **k):
        said.append(text)
    asyncio.run(B.on_ask(SimpleNamespace(data=data, bot=bot, answer=answer)))
    return said


def _hold(monkeypatch, tmp_path, kind="camp", wait=600.0):
    monkeypatch.setattr(B, "ASK_HOLD", tmp_path / "ask.json")
    monkeypatch.setattr(B, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(B, "queue", asyncio.Queue())
    monkeypatch.setattr(B, "get_camps", lambda u: CAMPS)
    return B._ask_save({"type": "new", "src": "url", "url": "https://x/1", "chat_id": 1, "uid": 1, "status_id": 5,
                        "over": {"clips": 3}}, kind, wait)


def test_answer_returns_video_once(monkeypatch, tmp_path):
    key = _hold(monkeypatch, tmp_path)
    _press(f"ask:{key}:c:sme", Bot())
    assert "в работе" in _press(f"ask:{key}:c:one", Bot())[0]
    (job,) = B.queue._queue
    assert job["over"] == {"clips": 3, "camp_force": "sme"} and job["status_id"] == 5


def test_no_answer_cuts_without_streamer(monkeypatch, tmp_path):
    _hold(monkeypatch, tmp_path, wait=-1)
    asyncio.run(B.ask_tick(Bot()))
    asyncio.run(B.ask_tick(Bot()))
    (job,) = B.queue._queue
    assert job["over"]["camp_force"] == "-" and job["over"]["camp_late"]


def test_ai_is_rechecked_until_it_answers(monkeypatch, tmp_path):
    key = _hold(monkeypatch, tmp_path, "ai", -1)
    monkeypatch.setattr(ai, "alive", lambda: False)
    asyncio.run(B.ask_tick(Bot()))
    rec = json.loads(B.ASK_HOLD.read_text(encoding="utf-8"))[key]
    assert not B.queue.qsize() and rec["until"] > B.time.time() + 1000
    rec["until"] = 0
    B.ASK_HOLD.write_text(json.dumps({key: rec}), encoding="utf-8")
    monkeypatch.setattr(ai, "alive", lambda: True)
    asyncio.run(B.ask_tick(Bot()))
    assert B.queue.qsize() == 1


def test_wait_button_keeps_video_waiting(monkeypatch, tmp_path):
    key = _hold(monkeypatch, tmp_path, "ai")
    _press(f"ask:{key}:a:wait", Bot())
    assert key in json.loads(B.ASK_HOLD.read_text(encoding="utf-8")) and not B.queue.qsize()


def test_alive_uses_a_real_request(monkeypatch):
    def broken(*a):
        raise RuntimeError("429")
    monkeypatch.setattr(ai, "_llm", broken)
    assert not ai.alive() and ai.down()
    monkeypatch.setattr(ai, "_llm", lambda *a: "да")
    assert ai.alive() and not ai.down()


def test_card_warns_when_ai_was_lost(monkeypatch):
    monkeypatch.setattr(cards.verdict, "of", lambda c, m: {"level": "ok", "why": [], "hints": ["х"], "key": ""})
    monkeypatch.setattr(cards.verdict, "fixable", lambda m, c: False)
    monkeypatch.setattr(cards.ui, "_q", lambda: [])
    monkeypatch.setattr(cards.ui, "chan_queue", lambda c, q: [])
    got = cards.info("a", {"title": "т", "content": "mlbb", "chan": "game", "ai_lost": True})
    assert "проверь название" in got["hints"][0] and got["hints"][1] == "х"


# ---------- 2. истории ----------

def test_clip_ends_with_the_phrase_not_inside_it():
    segs = [_seg(_w(98.0, 98.6), _w(98.7, 100.5), _w(100.6, 101.2, "вот.")),
            _seg(_w(118.0, 119.0), _w(119.1, 120.6), _w(120.7, 121.4, "ужас!"), _w(121.5, 126.0, "донат"))]
    (c,) = ai.snap_game([{"start": 100.0, "end": 120.0, "score": 9, "type": "kill"}], segs, 1000, 15, 45)
    assert c["start"] == pytest.approx(97.92) and 121.4 <= c["end"] < 121.5


def test_repeated_attempts_become_one_clip():
    c = {"start": 300, "end": 120, "score": 9, "type": "kill", "beats": [(300, 312, "setup"), (100, 112, "setup")]}
    other = {"start": 105, "end": 125, "score": 5, "type": "kill"}
    got = ai.snap_game([c, other], [], 1000, 15, 45)
    assert [tuple(b[:2]) for b in got[0]["beats"]] == [(100, 112), (300, 312)]
    assert (got[0]["start"], got[0]["end"]) == (100, 312)
    assert all(g["start"] >= 112 or g["end"] <= 100 for g in got[1:])


def test_attempts_that_do_not_fit_leave_the_longest_piece():
    c = {"start": 100, "end": 340, "score": 9, "type": "kill", "beats": [(100, 120, "setup"), (300, 340, "setup")]}
    (got,) = ai.snap_game([c], [], 1000, 15, 45)
    assert "beats" not in got and (got["start"], got["end"]) == (300, 340)


def test_kills_of_attempts_are_on_clip_time():
    A = {"content": "mlbb", "events": [{"t": 305.0, "w": 5, "kind": "kill"}, {"t": 200.0, "w": 5, "kind": "kill"}],
         "score": np.zeros(400), "motion": np.zeros(400), "loud": np.zeros(400), "segments": []}
    (c,) = pipeline._attach([{"start": 100, "end": 312, "beats": [(100, 112, "setup"), (300, 312, "setup")]}], A)
    assert c["fx_t"] == [17.0]


def test_recut_keeps_attempts(monkeypatch):
    over = B.recut_over({"key": "v|mlbb|100|312", "spans": [[100, 112], [300, 312]]}, "mlbb")
    assert over["beats"] == [[100, 112], [300, 312]]


# ---------- 3. раскладка ----------

def _ff(*a):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *a], check=True)


def test_active_drops_black_bars():
    img = np.full((108, 192, 3), 120, np.uint8)
    img[:7] = img[-10:] = 0
    x0, y0, x1, y1 = editor.active(img)
    assert (x0, x1) == (0, 192) and 6 <= y0 <= 9 and 96 <= y1 <= 99


def test_video_without_cam_keeps_old_layout(tmp_path):
    p = tmp_path / "a.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=2", "-pix_fmt", "yuv420p", str(p))
    assert editor.plan(p, 1280, 720, "mlbb") is None


def test_broken_editor_falls_back_with_new_subtitles(monkeypatch, tmp_path):
    seen = []

    def fail(*a):
        raise RuntimeError("нет памяти")
    monkeypatch.setattr(editor, "render", fail)
    monkeypatch.setattr(gamecam, "render", lambda *a: seen.append(a[3]["layout"]))
    pipeline._frame("raw", tmp_path, [], 5.0, {"w": 1920, "h": 1080}, {}, {"layout": "editor"},
                    lambda: seen.append("subs") or {"layout": "stream"})
    assert seen == ["subs", "stream"]


def test_editor_error_uses_old_plan(monkeypatch):
    def fail(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(editor, "plan", fail)
    monkeypatch.setattr(gamecam, "plan", lambda *a, **k: {"layout": "stream", "ai": False, "shots": []})
    lay = pipeline._game_layout("raw", {"start": 0, "end": 5}, {"w": 1920, "h": 1080}, {"mode": "game", "content": "mlbb"})
    assert lay["layout"] == "stream"


# ---------- 4. субтитры ----------

def _ass(tmp_path, ws, text="", **style):
    p = tmp_path / "s.ass"
    subs.build_ass(p, [_seg(*ws)], 0, 20, text, True, style=style)
    return [x for x in p.read_text(encoding="utf-8").splitlines() if x.startswith("Dialogue")]


def test_phrases_are_short_and_on_one_line(tmp_path):
    ws = [_w(5 + i * 0.3, 5.28 + i * 0.3, w) for i, w in enumerate("Вот поэтому не надо собирать криты".split())]
    rows = [x for x in _ass(tmp_path, ws, phrases=True) if ",Sub" in x or "КРИТЫ" in x.upper()]
    assert rows and not any(r"\N" in r for r in rows)
    groups = subs._chunks_from_words(ws, 3, 18, 0.35)
    assert all(len(g) <= 3 for g in groups) and len(groups) >= 2


def test_strip_follows_the_cam_and_hook_leaves_it_visible(tmp_path):
    lay = {"layout": "editor", "bars": [(0, 6.0, 608), (6.0, 9.0, 1000), (9.0, 20, 608)], "cam_h": 608, "bar_h": 92}
    st = {"content": "mlbb", "title": "hook", "camp_label": "TWITCH: Smetanduck", "camp_id": "sme"}
    style = pipeline.style_of(st, lay)
    rows = _ass(tmp_path, [_w(1, 2)], "Забрал *Лорда* один", **style)
    bars = [r for r in rows if ",Bar," in r]
    assert len(bars) == 3 and "654" in bars[0] and "1046" in bars[1]
    hook = [r for r in rows if ",HookBox," in r]
    assert hook and all("*" not in r and "0:00:03.00" in r for r in hook) and style["hook_y"] > 700


def test_attempt_labels_wait_for_the_hook(tmp_path):
    rows = _ass(tmp_path, [_w(1, 2)], "Вышел", phrases=True, hook_y=800, title="hook",
                tags=[(0, 6.2, "Попытка №1"), (12.0, 15.4, "Попытка №2")])
    tags = [r for r in rows if ",Tag," in r]
    assert len(tags) == 2 and "0:00:03.20" in tags[0] and "ПОПЫТКА №2" in tags[1]


def test_subtitle_settings_move_once(monkeypatch, tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"1": {"sub_words": "1", "subs": "en"}, "2": {"subs": "none"},
                             "3": {"content": "movie", "subs": "ru"}, "7": {"subs": "en"}}), encoding="utf-8")
    monkeypatch.setattr(B, "SETTINGS_FILE", f)
    monkeypatch.setattr(B, "is_guest", lambda u: u == 7)
    monkeypatch.setattr(B, "load_all", lambda: json.loads(f.read_text(encoding="utf-8")))
    B._migrate_game_subs()
    d = B.load_all()
    assert d["1"] == {"sub_words": "auto", "subs": "orig"} and d["2"]["subs"] == "none"
    assert d["3"]["subs"] == "ru" and d["7"]["subs"] == "en"   # фильмы и гости
    d["1"]["subs"] = "en"   # выбрал перевод уже после обновления — остаётся
    f.write_text(json.dumps(d), encoding="utf-8")
    B._migrate_game_subs()
    assert B.load_all()["1"]["subs"] == "en"


def test_no_room_beside_the_cam_moves_the_game_away_from_it():
    v, cam = (0.0, 0.0, 1000.0, 700.0), (0.0, 400.0, 560.0, 700.0)
    r = editor._place(v, cam, 1.0, (400.0, 350.0))
    assert editor._area(editor._cross(r, cam)) < editor._area(editor._cross(editor._fit(v, 1.0, (400.0, 350.0)), cam))
    assert r[2] <= 1000 and r[3] - r[1] == r[2] - r[0]


def test_speech_model_gets_no_hero_list(monkeypatch):
    seen = {}

    class Model:
        def transcribe(self, audio, **kw):
            seen.update(kw)
            return [], SimpleNamespace(language="ru", duration=1.0)
    monkeypatch.setattr(ai, "_whisper", Model())
    monkeypatch.setattr(ai, "_load_audio", lambda p: np.zeros(16000, np.float32))
    monkeypatch.setenv("ASR_BATCHED", "0")
    ai._transcribe("x", None, "mlbb")
    assert "initial_prompt" not in seen and "hotwords" not in seen


def test_silent_fight_stays_in_the_clip():
    segs = [_seg(*[_w(i * 0.5, i * 0.5 + 0.45) for i in range(30)]), _seg(*[_w(25 + i * 0.5, 25.45 + i * 0.5) for i in range(20)])]
    c = {"start": 0.0, "end": 35.0}
    st = {"content": "mlbb", "jumpcut": "auto"}
    assert pipeline._keep_intervals(c, segs, st, {"audio": True}) is None
    assert pipeline._keep_intervals(c, segs, {**st, "jumpcut": "on"}, {"audio": True})


# ---------- после ревью ----------
def test_recut_and_files_are_never_held(cut):
    for kw in ({"over": {"_replace": {"key": "k"}}}, {"over": {"ranges": [[1, 20]]}}, {"swap": "c1"}):
        assert not B._ask_owner(_job(1, uid=1, **kw))
    assert not B._ask_owner({**_job(1, uid=1), "src": "tg"}) and B._ask_owner(_job(1, uid=1))


def test_held_video_is_seen_by_queue_and_cancel(monkeypatch, tmp_path):
    key = _hold(monkeypatch, tmp_path)
    job = json.loads(B.ASK_HOLD.read_text(encoding="utf-8"))[key]["job"]
    assert B.queued_same(dict(job))
    assert not B.asks_drop(job["uid"] + 1) and len(B.asks_drop(job["uid"])) == 1
    assert not B.queued_same(dict(job))


def test_speech_between_attempts_is_not_judged(monkeypatch):
    seen = []
    monkeypatch.setattr(B.safety, "check", lambda s, *a: seen.append(s) or {"adult": False, "reasons": []})
    A = {"segments": [{"s": 1, "e": 2, "t": "раз"}, {"s": 50, "e": 51, "t": "мимо"}, {"s": 101, "e": 102, "t": "два"}]}
    B.clip_safety({"start": 0, "end": 110, "spans": [(0, 10), (100, 110)]}, A)
    assert seen == ["раз два"]


def test_common_word_tag_is_not_a_streamer():
    c = {"x": {"name": "Neko", "label": "TWITCH: Neko", "tags": "#highlights #NekoMlbb"}}
    A = {"content": "mlbb", "src_owner": "MLBB Highlights"}
    assert not pipeline._with_detected({"content": "mlbb", "_camps": c}, A).get("camp_id")


def test_ai_mark_belongs_to_its_own_thread(monkeypatch):
    import threading

    def boom(*a):
        raise RuntimeError("лимит")
    monkeypatch.setattr(ai, "_llm", boom)
    ai.down(reset=True)
    t = threading.Thread(target=ai.alive)
    t.start()
    t.join()
    assert not ai.down()
    assert not ai.alive() and ai.down()
