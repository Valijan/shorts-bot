"""Сезон одним файлом: части по часу, лимит минут на час, выбор героя, длинный звук кусками."""
import asyncio
import json

import numpy as np
import pytest

from app import ai, bot, pipeline, season

H = 3600


@pytest.mark.parametrize("text,n", [
    ("сезон", 10), ("сезон 5", 5), ("2 сезон 10", 10), ("1-й сезон", 10), ("весь сезон 7", 7), ("сериал сезон", 10),
    ("Менталист 2 сезон 5 серия", None), ("2 сезон 5 серия", None), ("новый сезон pubg", None), ("сериал 10", None),
    ("сезон 55", 10), ("", None), ("сезон охоты", None), ("сезон охоты 2", None), ("сезон закончился", None),
    ("сезон 8 серий", None), ("сезон 34 обзор обновления", None), ("сезон 10 с часа", 10), ("сезон по 5 клипов", 5)])
def test_parse(text, n):
    assert season.parse(text) == n


def test_overrides():
    o = bot.parse_overrides("сезон 6 https://vk.com/video1_2")
    assert o["per_hour"] == 6 and o["content"] == "movie" and "clips" not in o and o["pick"] == "best"
    assert "per_hour" not in bot.parse_overrides("mlbb сезон 3 https://youtu.be/x")
    assert bot.parse_overrides("сериал 10 https://vk.com/video1_2")["clips"] == 10
    assert "с каждого часа" in bot.describe_over(o)


def test_parts():
    p = season.parts(6 * H + 34 * 60)
    assert len(p) == 7 and p[0][0] == 0 and p[-1][1] == pytest.approx(6 * H + 34 * 60)
    assert all(a[1] == b[0] for a, b in zip(p, p[1:])) and len(season.parts(600)) == 1


def _A(dur=2 * H, **kw):
    sc = np.arange(dur, dtype=float)
    seg = [{"s": float(t), "e": t + 5.0, "t": f"реплика {t}", "words": [{"s": float(t), "e": t + 1.0, "w": "да"}]}
           for t in range(0, dur, 10)]
    return {"dur": float(dur), "score": sc, "loud": sc, "motion": sc, "cuts": [10.0, 3700.0], "lang": "ru",
            "events": [{"t": 3650.0, "kind": "x", "w": 1, "label": ""}], "segments": seg, "content": "movie", **kw}


def test_slice_is_zero_based():
    s = season.slice_analysis(_A(hero_t=[5, 3610]), 3600, 7200)
    assert s["dur"] == 3600 and s["cuts"] == [100.0] and s["events"][0]["t"] == 50 and s["hero_t"] == [10]
    assert s["segments"][0]["s"] == 0 and s["segments"][0]["words"][0]["e"] == 1 and s["score"][0] == 3600


def _fake_choose(calls, clips):
    def f(A, st, n, used=(), lengths=None, prev=()):
        calls.append({"n": n, "used": list(used), "prev": list(prev), "t0": A["t0"]})
        return [dict(c) for c in clips][:n]
    return f


def test_choose_shifts_back_and_caps_each_hour(monkeypatch):
    calls = []
    clips = [{"start": 100.0, "end": 220.0, "score": 5}, {"start": 400.0, "end": 520.0, "score": 9,
             "beats": [(400.0, 460.0, "setup"), (500.0, 560.0, "climax")], "climax": (505.0, 510.0)},
             {"start": 900.0, "end": 1020.0, "score": 7}]
    monkeypatch.setattr(pipeline, "choose", _fake_choose(calls, clips))
    got = season.choose(_A(), {"kino_cap": 5}, 10)
    assert [c["start"] for c in got] == [400, 900, 3910, 4410]   # по две сильнейшие с часа, слабая не влезла
    assert got[2]["beats"][1][0] == 4010 and got[2]["climax"] == (4015, 4020)
    assert len(season.choose(_A(), {"kino_cap": 0}, 10)) == 6
    assert len(season.choose(_A(), {"kino_cap": 0}, 1)) == 2


def test_choose_resume_and_neighbours(monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "choose", _fake_choose(calls, [{"start": 3550.0, "end": 3660.0, "score": 5}]))
    season.choose(_A(), {"kino_cap": 0}, 3, sent=[(200.0, 300.0)], prev=[(5000.0, 5100.0)])
    assert [c["n"] for c in calls] == [2, 3]
    assert calls[0]["used"] == [(200, 300)] and calls[0]["prev"] == []
    assert calls[1]["used"] == [(40, 150)] and calls[1]["prev"] == [(1490, 1590)]   # сцена с границы уже занята
    calls.clear()
    season.choose(_A(), {"kino_cap": 3}, 10, sent=[(200.0, 240.0)], sent_len=[150.0])
    assert [c["t0"] for c in calls] == [3510]   # минуты первого часа почти кончились
    calls.clear()
    got = season.choose(_A(), {"kino_cap": 5}, 10, sent=[(200.0, 240.0)], sent_len=[200.0])
    assert [c["start"] for c in got] == [7060]   # 110 с в оставшиеся 100 не влезли: лимит важнее «хотя бы одной»


def test_hero_filter_in_choose(monkeypatch):
    seen, st = {}, {"content": "movie", "_rights": "clean"}

    def llm(segs, n, lmin, lmax, lang, content, signals, extra="", parts=False, sub=False):
        seen["extra"] = extra
        return [{"start": 100.0, "end": 200.0, "title": "", "score": 9, "type": "best"},
                {"start": 600.0, "end": 700.0, "title": "", "score": 5, "type": "best"}]
    monkeypatch.setattr(pipeline, "_use_llm", lambda: True)
    monkeypatch.setattr(ai, "pick_llm", llm)
    monkeypatch.setattr(ai, "snap_story", lambda clips, *a: clips)
    A = _A(3600, hero_t=[600.0, 620.0, 640.0, 660.0], hero_step=10)
    assert [c["start"] for c in pipeline.choose(A, st, 5)] == [600]
    assert "600-663" in seen["extra"]
    assert len(pipeline.choose({**A, "hero_t": None}, st, 5)) == 2 and seen["extra"] == ""
    assert pipeline.choose({**A, "hero_t": []}, st, 5) == []
    monkeypatch.setattr(ai, "pick_llm", lambda *a, **k: [])
    monkeypatch.setattr(ai, "pick_heuristic", lambda *a: pytest.fail("слабыми сценами не добиваем"))
    assert pipeline.choose(A, st, 5) == []


def test_mood_batches_keep_order(monkeypatch):
    seen = []

    def llm(prompt, *a):
        k = prompt.count("СЦЕНА ")
        seen.append(k)
        if len(seen) == 2:
            raise RuntimeError("обрыв")
        return json.dumps({"scenes": [{"mood": "sad", "hooks": ["x"]}] * k})
    monkeypatch.setattr(ai, "llm", llm)
    out = ai.movie_parts_meta([{"title": str(i), "parts": ["т"]} for i in range(30)])
    assert seen == [12, 12, 6] and len(out) == 30
    assert out[0]["mood"] == out[24]["mood"] == "sad" and out[12] == {}


class _C:
    """Кнопка, нажатая при выключенном боте: Telegram отвергает и ответ, и правку сообщения."""
    message = None

    def __init__(self, data):
        self.data, self.bot = data, self

    async def answer(self, *a, **k):
        raise RuntimeError("query is too old")

    async def send_message(self, chat, text):
        return type("M", (), {"message_id": 77})()


def test_hero_button_survives_telegram_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(season, "ROOT", tmp_path / "heroes")
    monkeypatch.setattr(bot, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(bot, "queue", asyncio.Queue())
    key = season.hold({"type": "new", "url": "u", "chat_id": 5, "over": {"per_hour": 10}},
                      [{"feat": np.array([1.0]), "t": [1.0]}], 10.0)
    asyncio.run(bot.on_hero(_C(f"hero:{key}:0")))
    asyncio.run(bot.on_hero(_C(f"hero:{key}:0")))
    assert bot.queue.qsize() == 1
    j = bot.queue.get_nowait()
    assert j["over"]["hero"] == [key, 0] and j["status_id"] == 77 and bot.jobs_load()[0]["url"] == "u"


def _face(v, t, w=0.2):
    v = np.array(v, dtype=float)
    return {"feat": v / np.linalg.norm(v), "t": float(t), "w": w, "h": w, "x": 0.5, "y": 0.5}


def test_find_heroes():
    main = [_face([1, 0.05, 0], t) for t in range(0, 3000, 10)]
    second = [_face([0, 1, 0], t, 0.3) for t in range(0, 1200, 10)]
    extra = [_face([0, 0, 1], t, 0.9) for t in range(100, 130, 2)]   # крупно, но одна минута
    heroes, step = season.find_heroes(second + extra + main + [{"feat": None, "t": 1.0, "w": 0.5}])
    assert [len(h["t"]) for h in heroes] == [300, 120] and 10 <= step <= 30
    assert season.find_heroes([]) == ([], 10.0)


def test_hold_take_apply(monkeypatch, tmp_path):
    monkeypatch.setattr(season, "ROOT", tmp_path / "heroes")
    key = season.hold({"type": "new", "url": "u", "over": {"per_hour": 10}},
                      [{"feat": np.array([1.0, 0.0]), "t": [1.0, 2.0]}], 12.0)
    assert season.take(key)["url"] == "u" and season.take(key) is None   # второе нажатие — мимо
    A = {}
    assert season.apply_hero(A, [key, 0]) and A["hero_t"] == [1.0, 2.0] and A["hero_step"] == 12
    assert not season.apply_hero(A, [key, 5]) and not season.apply_hero(A, ["../../x", 0])
    json.dumps(A)


def test_long_audio_keeps_time(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline.media, "run", lambda *a, **k: None)
    monkeypatch.setattr(ai, "transcribe", lambda p, prog, c, m: prog(0.5) or {
        "lang": "ru", "segments": [{"s": 10.0, "e": 12.0, "t": "привет", "words": [{"s": 10.0, "e": 11.0, "w": "привет"}]}]})
    seen = []
    tr = pipeline.transcribe_long(tmp_path / "v.mp4", 3 * H, seen.append, "movie")
    assert [s["s"] for s in tr["segments"]] == [10, 3610, 7210] and tr["segments"][1]["words"][0]["e"] == 3611
    assert tr["lang"] == "ru" and seen == [pytest.approx(x / 6) for x in (1, 3, 5)]
    assert not list(tmp_path.iterdir())


def test_long_render_keeps_its_folder(monkeypatch, tmp_path):
    busy, idle = tmp_path / "busy", tmp_path / "idle"
    busy.mkdir(), idle.mkdir()
    monkeypatch.setattr(bot, "SESSIONS", {"a": {"workdir": busy, "ts": 0}, "b": {"workdir": idle, "ts": 0}})
    monkeypatch.setattr(bot, "ACTIVE_WORKDIRS", {str(busy.resolve())})
    bot.drop_old_sessions()
    assert busy.is_dir() and not idle.exists() and list(bot.SESSIONS) == ["a"]
    bot.ACTIVE_WORKDIRS.clear()
    bot.drop_old_sessions()
    assert busy.is_dir()   # после монтажа «ещё» доступно обычные 3 часа
