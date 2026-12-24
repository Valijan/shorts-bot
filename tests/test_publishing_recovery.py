"""Публикация: слоты YouTube не тратятся на клипы «только Instagram», сломанная площадка пробуется снова сама."""
import asyncio
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, media, selfupdate, social, ui  # noqa: E402
from app import bot as B  # noqa: E402

IG = {"only": ["ig"], "done": ["yt"]}


@pytest.fixture
def box(monkeypatch, tmp_path):
    """Канал игр в полдень (начало волны): add(cid, мета) кладёт клип в очередь; put — что ушло в публикацию."""
    q, put, sent, glob = [], [], [], {"sched": "waves"}

    class Q:
        _queue: list = []

        async def put(self, x):
            put.append(x[0])

    class Bot:
        async def send_message(self, chat, text, **k):
            assert text.strip()
            sent.append(text)
            return SimpleNamespace(message_id=len(sent))

        async def edit_message_text(self, text, **k):
            sent.append(text)

    def add(cid, meta=None, file=True):
        q.append([cid, 1])
        if file:
            (tmp_path / f"{cid}.mp4").write_bytes(b"x")
        (tmp_path / f"{cid}.json").write_text(json.dumps({"title": cid, "desc": "", "adult": False, **(meta or {})}))
    monkeypatch.setattr(ui, "_q", lambda: list(q))
    monkeypatch.setattr(ui, "_q_save", lambda v: q.__setitem__(slice(None), list(v)))
    for name in ("SCHED_NEXT", "BROKEN", "PUBLOG"):
        monkeypatch.setattr(ui, name, tmp_path / name)
    monkeypatch.setattr(ui.panel, "DAY", tmp_path / "day.json")
    monkeypatch.setattr(ui, "now_local", lambda: datetime(2026, 12, 22, 12, 0, tzinfo=timezone(timedelta(hours=5))))
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: 0)
    monkeypatch.setattr(ui.srccache, "save_recut", lambda *a: None)
    monkeypatch.setattr(ui, "PUBLISHING", {"cid": None})
    monkeypatch.setattr(ui, "DISPATCHED", {})
    chan = {"game": "🎮 Игры"}

    def kino():
        """Тот же ящик, но киноканал: Instagram есть только у него."""
        chan.clear()
        chan["kino"] = "🎥 Кино"
        glob["kino_day"] = "0"
    monkeypatch.setattr(ui, "B", SimpleNamespace(
        OUTBOX=tmp_path, YTQ=Q(), get_global=lambda: glob, yt_chan=lambda c: next(iter(chan)),
        meta_chan=lambda m: next(iter(chan)), CHAN_ICON=chan, note_published=lambda *a: None, recutting=lambda m, cid="": False))
    return SimpleNamespace(q=q, put=put, sent=sent, glob=glob, add=add, bot=Bot(), dir=tmp_path, kino=kino)


def _break(hours_ago, n=0, key="ig.game"):
    ui.store.write_json(ui.BROKEN, {key: {"t": time.time() - hours_ago * 3600, "why": "x", "n": n}})


def test_instagram_only_clip_has_its_own_slot(box):
    box.kino()
    box.add("ig1", IG)
    box.add("yt1")
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1"]
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1", "ig1"]
    st = ui._next_load()
    assert st["kino"]["sent"] == 1 and st["kino_side"]["sent"] == 1


def test_waits_while_instagram_is_off_then_probes(box):
    box.kino()
    box.add("ig1", IG)
    _break(1, key="ig.kino")
    asyncio.run(ui._dispatch())
    assert not box.put and len(box.q) == 1
    _break(4, key="ig.kino")
    asyncio.run(ui._dispatch())
    assert box.put == ["ig1"]


def test_now_mode_keeps_waiting_clip(box):
    box.kino()
    box.glob["sched"] = "now"
    box.add("ig1", IG)
    box.add("yt1")
    _break(1, key="ig.kino")
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1"] and box.q == [["ig1", 1]]


def test_clip_without_file_does_not_take_slot(box):
    box.add("lost", file=False)
    box.add("yt1")
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1"] and not box.q
    assert not (box.dir / "lost.json").exists()


def test_probe_gets_rarer(box):
    now = time.time()
    for n, h in ((0, 3), (1, 6), (2, 12), (3, 24), (9, 24)):
        _break(0, n)
        assert ui.next_probe("ig", "game") - now == pytest.approx(h * 3600, abs=60)
    ui.unbreak("ig", "game")
    assert ui.next_probe("ig", "game") == 0 and ui.plat_ready("ig", "game")
    assert not ui.plat_ready("tt")   # TikTok выключен настройкой


def _publish(box, monkeypatch, cid, ig_ok, unsure=False):
    calls = []
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: calls.append("yt") or
                        {"ok": True, "url": "https://youtube.com/shorts/x", "thumb": True})
    monkeypatch.setattr(ui.social, "upload", lambda p, *a: calls.append(p) or
                        {"ok": ig_ok, "url": "", "unsure": unsure,
                         "error": "" if ig_ok else "Instagram не подтвердил публикацию" if unsure
                         else "не нашёл кнопку «Создать»"})
    asyncio.run(ui._publish(box.bot, cid, 1))
    return calls


def test_instagram_only_never_goes_to_youtube(box, monkeypatch):
    box.kino()
    box.add("r1", {"only": ["ig"]})
    _break(1, key="ig.kino")
    assert _publish(box, monkeypatch, "r1", True) == []
    assert box.q == [["r1", 1]] and (box.dir / "r1.mp4").exists()


def test_failed_probe_keeps_clip(box, monkeypatch):
    box.kino()
    box.add("r1", {"only": ["ig"]})
    _break(4, key="ig.kino")
    assert _publish(box, monkeypatch, "r1", False) == ["ig"]
    assert box.q == [["r1", 1]] and (box.dir / "r1.mp4").exists()
    assert ui.broken()["ig.kino"]["n"] == 1 and not ui.plat_ready("ig", "kino")


def test_successful_probe_turns_instagram_on(box, monkeypatch):
    box.kino()
    box.glob["platforms_kino"] = ["yt", "ig"]
    box.add("c1")
    _break(4, key="ig.kino")
    assert _publish(box, monkeypatch, "c1", True) == ["yt", "ig"]
    assert not ui.broken() and "снова работает" in box.sent[-1]


def test_broken_instagram_does_not_stop_youtube(box, monkeypatch):
    box.kino()
    box.glob["platforms_kino"] = ["yt", "ig"]
    box.add("c1")
    _break(1, key="ig.kino")
    assert _publish(box, monkeypatch, "c1", True) == ["yt"]
    m = json.loads((box.dir / "c1.json").read_text())   # YouTube вышел, Instagram клип подождёт в очереди
    assert m["only"] == ["ig"] and [x[0] for x in box.q] == ["c1"]


def test_unconfirmed_post_is_never_repeated(box, monkeypatch):
    """«Поделиться» нажато, подтверждения нет: клип мог выйти — в очередь он не возвращается."""
    box.kino()
    box.add("r1", {"only": ["ig"]})
    box.q.clear()   # _dispatch вынимает клип из очереди до выкладки
    assert _publish(box, monkeypatch, "r1", False, unsure=True) == ["ig"]
    assert box.q == [] and not (box.dir / "r1.mp4").exists()
    assert "проверь профиль" in box.sent[-1] and not ui.plat_ready("ig", "kino")


def test_error_after_share_is_unconfirmed(monkeypatch):
    def steps(page, path, caption, st):
        st["shared"] = shared
        raise Exception("Target closed")
    monkeypatch.setattr(social, "_instagram_steps", steps)
    shared = True
    with pytest.raises(social.Unconfirmed):
        social._instagram(None, None, "")
    shared = False
    with pytest.raises(RuntimeError) as e:
        social._instagram(None, None, "")
    assert not isinstance(e.value, social.Unconfirmed)


def test_tiktok_crash_after_publish_is_unconfirmed(monkeypatch):
    from unittest.mock import MagicMock
    page = MagicMock(url="https://www.tiktok.com/tiktokstudio/upload")
    btn = page.locator.return_value.first
    btn.is_enabled.return_value, btn.get_attribute.return_value = True, "false"
    monkeypatch.setattr(social, "_tiktok_confirm", lambda p: (_ for _ in ()).throw(Exception("Target closed")))
    with pytest.raises(social.Unconfirmed):
        social._tiktok(page, Path("x.mp4"), "")
    btn.click.side_effect = Exception("не нажалась")
    with pytest.raises(Exception) as e:
        social._tiktok(page, Path("x.mp4"), "")
    assert not isinstance(e.value, social.Unconfirmed)


def test_busy_browser_is_an_ordinary_failure(monkeypatch):
    """Браузер не открылся — обычная ошибка, а не исключение: клип останется в очереди."""
    from contextlib import nullcontext

    from playwright import sync_api
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: nullcontext())
    monkeypatch.setattr(social, "_context", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("браузер занят")))
    monkeypatch.setattr(social, "_fail", lambda page, res, e, key: res.update(error=str(e)))
    res = social.upload("ig", Path("x.mp4"), "")
    assert not res["ok"] and not res["unsure"] and res["error"] == "браузер занят"


def test_slot_returns_when_social_fails(box, monkeypatch):
    for ready, hours in ((True, 4), (False, 1)):   # проба не удалась; площадка выключилась, пока клип ждал
        box.q.clear()
        box.add("r1", {"only": ["ig"]})
        _break(hours)
        ui.store.write_json(ui.SCHED_NEXT, {"game_side": {"wave": "w", "sent": 1, "last": 5}})
        ui.DISPATCHED["r1"] = "game_side"
        _publish(box, monkeypatch, "r1", False)
        assert ui._next_load()["game_side"]["sent"] == 0 and not ui.DISPATCHED


def test_accounts_break_separately(box):
    ui.mark_broken("ig", "x", "game")
    assert not ui.plat_ready("ig", "game") and ui.plat_ready("ig", "kino")
    ui.unbreak("ig", "kino")
    assert not ui.plat_ready("ig", "game")
    _break(1, key="ig")   # старая запись без канала — про оба аккаунта
    assert not ui.plat_ready("ig", "game") and not ui.plat_ready("ig", "kino")
    assert ui.mark_broken("ig", "x", "game") is False
    ui.unbreak("ig")   # старая кнопка включает оба
    assert not ui.broken()


def test_now_mode_probes_with_one_clip_and_quietly(box):
    box.kino()
    box.glob["sched"] = "now"
    for i in range(4):
        box.add(f"ig{i}", IG)
    _break(4, key="ig.kino")
    asyncio.run(ui._dispatch())
    assert box.put == ["ig0"] and len(box.q) == 3 and not box.sent
    ui.PUBLISHING["cid"] = "ig0"   # проба ещё идёт
    asyncio.run(ui._dispatch())
    assert box.put == ["ig0"]


def test_side_clips_per_wave_and_queue_line(box, monkeypatch):
    box.kino()
    for i in range(4):
        box.add(f"ig{i}", IG)
    now = {"m": 0}
    monkeypatch.setattr(ui, "now_local", lambda: datetime(2026, 12, 22, 12, 0, tzinfo=timezone(timedelta(hours=5)))
                        + timedelta(minutes=now["m"]))
    for now["m"] in range(0, 200, 5):
        asyncio.run(ui._dispatch())
    assert len(box.put) == ui.SIDE_PER_WAVE
    assert ui.side_line("kino", box.q) == "   📲 только в соцсети: 2"
    _break(1, key="ig.kino")
    assert "Instagram не работает, проба" in ui.side_line("kino", box.q)


def test_enqueue_says_why_clip_waits(box):
    box.add("t1", {"only": ["tt"]})
    box.q.clear()
    asyncio.run(ui.pub_enqueue(box.bot, "t1", 1))
    assert "TikTok выключен в настройках" in box.sent[-1] and box.q == [["t1", 1]]


def test_cleanup_ignores_social_only_and_keeps_publishing(box):
    box.add("ig1", IG)
    for i in range(3):
        box.add(f"c{i}")
    assert ui.keep_fresh(2) == 1 and ["ig1", 1] in box.q
    box.add("busy", file=False)
    ui.PUBLISHING["cid"] = "busy"
    asyncio.run(ui._dispatch())
    assert (box.dir / "busy.json").exists()


def _yt(box, monkeypatch, cid, **res):
    monkeypatch.setattr(ui.B, "yt_kb", lambda *a: ui.kb(), raising=False)
    monkeypatch.setattr(ui.ytupload, "needs_verify", lambda ch: False)
    monkeypatch.setattr(ui.ytapi, "available", lambda ch: False)
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: {"ok": True, "error": "", "url": "https://y/" + cid, **res})
    asyncio.run(ui._publish(box.bot, cid, 1))


def test_success_goes_to_day_message_and_failure_speaks(box, monkeypatch):
    for c in ("a", "b", "c"):
        box.add(c)
    _yt(box, monkeypatch, "a", thumb=True)
    _yt(box, monkeypatch, "b", thumb_why="нет доступа")
    assert len(box.sent) == 2 and "Вышло сегодня: 2" in box.sent[-1]
    assert "без обложки" in box.sent[-1] and "нет доступа" in box.sent[-1]
    _yt(box, monkeypatch, "c", ok=False, error="сбой")
    assert "<b>c</b>" in box.sent[-1] and "Вернул в очередь" in box.sent[-1] and (box.dir / "c.mp4").exists()


def test_retries_do_not_repeat_the_clip_in_day_message(box, monkeypatch):
    """Instagram принял, TikTok нет: клип пробуется снова, но в списке дня он один и без ложного «вышло»."""
    box.kino()
    box.glob["tt_on"] = True
    box.add("r1", {"only": ["ig", "tt"]})
    box.q.clear()
    monkeypatch.setattr(ui, "plat_ready", lambda p, chan="": True)
    monkeypatch.setattr(ui.social, "upload", lambda p, *a: {"ok": p == "ig", "url": "", "shot": None, "error": "x"})
    for _ in range(3):
        asyncio.run(ui._publish(box.bot, "r1", 1))
    day = [t for t in box.sent if "Вышло сегодня" in t]
    assert len(day) == 1 and "Вышло сегодня: 1" in day[0] and "TikTok" not in day[0]
    box.add("r2", {"only": ["ig", "tt"], "done": ["ig"]})   # ig не подтвердил публикацию — вышедшим не считаем
    asyncio.run(ui._publish(box.bot, "r2", 1))
    assert len([t for t in box.sent if "Вышло сегодня" in t]) == 1


def test_clip_being_published_needs_no_decision(box):
    box.add("a")
    box.q.clear()
    assert [s for _, _, s in ui.ready_clips()] == ["wait"]
    ui.PUBLISHING["cid"] = "a"
    assert [s for _, _, s in ui.ready_clips()] == ["busy"]


def test_telegram_failure_after_upload_is_not_a_publish_failure(box, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("telegram")
    box.add("a")
    monkeypatch.setattr(ui.panel, "published", boom)
    _yt(box, monkeypatch, "a", thumb=True)
    assert not (box.dir / "a.mp4").exists()


def test_home_shows_soon_clips(box, monkeypatch):
    box.add("a", {"title": "Первый <клип>", "made": 9})
    box.add("b", {"title": "Второй #mlbb #shorts", "made": 5})
    box.add("s", {"title": "Только инста", **IG})
    monkeypatch.setattr(ui.ytupload, "paused", lambda ch: False)
    soon = ui._soon(box.q)
    assert len(soon) == 2 and "Первый &lt;клип&gt;" in soon[0] and soon[1] == "12:20 🎮 Второй"
    box.glob["pause_game"] = "on"
    assert ui._soon(box.q) == []


def test_youtube_limit_names_real_place(box, monkeypatch):
    for i in range(2):
        box.add(f"camp{i}", {"camp": "s", "made": 100})
    box.add("c1", {"made": 50})
    box.q.pop()
    monkeypatch.setattr(ui.B, "get_camps", lambda o: {}, raising=False)
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: {"ok": False, "error": "лимит", "limit": time.time() + 3600})
    asyncio.run(ui._publish(box.bot, "c1", 1))
    assert "3-й" in box.sent[-1]


def test_new_panel_without_create_button(monkeypatch):
    """«Создать» нет — жмём «Публикация» прямо в панели."""
    page = SimpleNamespace(wait_for_timeout=lambda ms: None)
    page.locator = lambda sel: SimpleNamespace(first=SimpleNamespace(click=lambda timeout: opened.append(sel)))
    opened, asked = [], []
    monkeypatch.setattr(social, "_ig_open_create", lambda p: False)
    monkeypatch.setattr(social, "_mark_ig_post", lambda p, panel_only=False: asked.append(panel_only) or [])
    monkeypatch.setattr(social, "_ig_file_input", lambda p, timeout=0: bool(opened))
    social._ig_open_picker(page)
    assert opened == ["[data-sb-post]"] and asked == [True]


def test_env_is_replaced_whole(monkeypatch, tmp_path):
    (tmp_path / "app").mkdir()
    env = tmp_path / ".env"
    env.write_text("A=1\nSB_T=old\n", encoding="utf-8")
    monkeypatch.setattr(B, "__file__", str(tmp_path / "app" / "bot.py"))
    monkeypatch.setenv("SB_T", "old")
    B._env_set("SB_T", "new")
    assert env.read_text(encoding="utf-8") == "A=1\nSB_T=new\n"
    monkeypatch.setattr(B.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("диск")))
    with pytest.raises(OSError):
        B._env_set("SB_T", "newer")
    assert "SB_T=new\n" in env.read_text(encoding="utf-8") and not (tmp_path / ".env.tmp").exists()


def test_hung_ffmpeg_is_stopped(monkeypatch):
    """Замер громкости и чтение звука не ждут зависший ffmpeg вечно."""
    real = subprocess.Popen
    monkeypatch.setattr(media, "FFMPEG_TIMEOUT", 1)
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    monkeypatch.setattr(media.subprocess, "Popen", lambda cmd, **k: real(sleeper, **k))
    t = time.time()
    with pytest.raises(RuntimeError, match="завис"):
        media.loudness_per_sec(Path("x.mp4"))
    with pytest.raises(RuntimeError, match="завис"):
        ai._load_audio("x.mp4")
    assert time.time() - t < 15


@pytest.mark.skipif(sys.platform != "win32", reason="файл держит открытым cmd только в Windows")
def test_log_is_cut_while_cmd_holds_it(tmp_path):
    log = tmp_path / "bot.log"
    log.write_bytes(b"old line\n" * 700_000)
    code = (f"import sys; sys.path.insert(0, {str(Path(selfupdate.__file__).resolve().parents[1])!r}); "
            f"from pathlib import Path; from app import selfupdate as s; s.ROOT = Path({str(tmp_path)!r}); "
            "s._rotate_log(); print('after')")
    (tmp_path / "r.py").write_text(code, encoding="utf-8")
    bat = tmp_path / "r.bat"
    bat.write_text(f'@"{sys.executable}" "%~dp0r.py" >> "%~dp0bot.log" 2>&1\n@echo next >> "%~dp0bot.log"\n')
    subprocess.run(["cmd", "/c", str(bat)], check=True, timeout=60)
    assert log.read_bytes().split() == [b"after", b"next"]
    assert (tmp_path / "bot.old.log").stat().st_size == 6_300_000
