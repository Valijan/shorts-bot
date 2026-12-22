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
            sent.append(text)

            async def edit_text(t, **k):
                assert t.strip()
                sent.append(t)
            return SimpleNamespace(edit_text=edit_text)

    def add(cid, meta=None, file=True):
        q.append([cid, 1])
        if file:
            (tmp_path / f"{cid}.mp4").write_bytes(b"x")
        (tmp_path / f"{cid}.json").write_text(json.dumps({"title": cid, "desc": "", "adult": False, **(meta or {})}))
    monkeypatch.setattr(ui, "_q", lambda: list(q))
    monkeypatch.setattr(ui, "_q_save", lambda v: q.__setitem__(slice(None), list(v)))
    for name in ("SCHED_NEXT", "BROKEN", "PUBLOG"):
        monkeypatch.setattr(ui, name, tmp_path / name)
    monkeypatch.setattr(ui, "now_local", lambda: datetime(2026, 12, 22, 12, 0, tzinfo=timezone(timedelta(hours=5))))
    monkeypatch.setattr(ui.ytupload, "limit_until", lambda ch: 0)
    monkeypatch.setattr(ui.srccache, "save_recut", lambda *a: None)
    monkeypatch.setattr(ui, "PUBLISHING", {"cid": None})
    monkeypatch.setattr(ui, "DISPATCHED", {})
    monkeypatch.setattr(ui, "B", SimpleNamespace(
        OUTBOX=tmp_path, YTQ=Q(), get_global=lambda: glob, yt_chan=lambda c: "game", meta_chan=lambda m: "game",
        CHAN_ICON={"game": "🎮 Игры"}, note_published=lambda *a: None))
    return SimpleNamespace(q=q, put=put, sent=sent, glob=glob, add=add, bot=Bot(), dir=tmp_path)


def _break(hours_ago, n=0):
    ui.store.write_json(ui.BROKEN, {"ig": {"t": time.time() - hours_ago * 3600, "why": "x", "n": n}})


def test_instagram_only_clip_has_its_own_slot(box):
    box.add("ig1", IG)
    box.add("yt1")
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1"]
    asyncio.run(ui._dispatch())
    assert box.put == ["yt1", "ig1"]
    st = ui._next_load()
    assert st["game"]["sent"] == 1 and st["game_side"]["sent"] == 1


def test_waits_while_instagram_is_off_then_probes(box):
    box.add("ig1", IG)
    _break(1)
    asyncio.run(ui._dispatch())
    assert not box.put and len(box.q) == 1
    _break(4)
    asyncio.run(ui._dispatch())
    assert box.put == ["ig1"]


def test_now_mode_keeps_waiting_clip(box):
    box.glob["sched"] = "now"
    box.add("ig1", IG)
    box.add("yt1")
    _break(1)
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
        assert ui.next_probe("ig") - now == pytest.approx(h * 3600, abs=60)
    ui.unbreak("ig")
    assert ui.next_probe("ig") == 0 and ui.plat_ready("ig")
    assert not ui.plat_ready("tt")   # TikTok выключен настройкой


def _publish(box, monkeypatch, cid, ig_ok):
    calls = []
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a: calls.append("yt") or
                        {"ok": True, "url": "https://youtube.com/shorts/x", "thumb": True})
    monkeypatch.setattr(ui.social, "upload", lambda p, *a: calls.append(p) or
                        {"ok": ig_ok, "url": "", "error": "" if ig_ok else "не нашёл кнопку «Создать»"})
    asyncio.run(ui._publish(box.bot, cid, 1))
    return calls


def test_instagram_only_never_goes_to_youtube(box, monkeypatch):
    box.add("r1", {"only": ["ig"]})
    _break(1)
    assert _publish(box, monkeypatch, "r1", True) == []
    assert box.q == [["r1", 1]] and (box.dir / "r1.mp4").exists()


def test_failed_probe_keeps_clip(box, monkeypatch):
    box.add("r1", {"only": ["ig"]})
    _break(4)
    assert _publish(box, monkeypatch, "r1", False) == ["ig"]
    assert box.q == [["r1", 1]] and (box.dir / "r1.mp4").exists()
    assert ui.broken()["ig"]["n"] == 1 and not ui.plat_ready("ig")


def test_successful_probe_turns_instagram_on(box, monkeypatch):
    box.glob["platforms"] = ["yt", "ig"]
    box.add("c1")
    _break(4)
    assert _publish(box, monkeypatch, "c1", True) == ["yt", "ig"]
    assert not ui.broken() and "снова работает" in box.sent[-1]


def test_broken_instagram_does_not_stop_youtube(box, monkeypatch):
    box.glob["platforms"] = ["yt", "ig"]
    box.add("c1")
    _break(1)
    assert _publish(box, monkeypatch, "c1", True) == ["yt"]
    assert not (box.dir / "c1.mp4").exists()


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
