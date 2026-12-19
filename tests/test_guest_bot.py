"""Гость в боте: чужие адреса не открываются, ссылки гостя — без куков владельца, лимит пачки."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram.types import Message  # noqa: E402

from app import bot as B  # noqa: E402
from app import guest  # noqa: E402


class FakeMsg(Message):
    def answer(self, text, **kw):   # noqa: D401 — вместо отправки в Telegram
        self.__dict__.setdefault("_sent", []).append(text)

        async def done():
            return SimpleNamespace(message_id=len(self.__dict__["_sent"]))
        return done()


def _msg(text, uid=7):
    return FakeMsg.model_construct(text=text, caption=None, video=None, video_note=None, document=None,
                                   from_user=SimpleNamespace(id=uid), chat=SimpleNamespace(id=uid))


def test_gate_refuses_home_network(monkeypatch):
    monkeypatch.setattr(B, "GUESTS", {7})
    m = _msg("http://192.168.1.1/admin")
    assert asyncio.run(B._guest_gate(m)) is False
    assert "Не подходит" in m.__dict__["_sent"][0]
    ok = _msg("https://youtu.be/abc123")
    assert asyncio.run(B._guest_gate(ok)) is True


class _StopYdl(Exception):
    pass


def _capture(monkeypatch, seen):
    import yt_dlp

    class FakeYDL:
        def __init__(self, opts):
            seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, *a, **k):
            raise _StopYdl()
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)


def test_guest_link_without_owner_cookies(monkeypatch, tmp_path):
    ck = tmp_path / "cookies.txt"
    ck.write_text("# cookies")
    monkeypatch.setattr(B.cfg, "YTDLP_COOKIES", str(ck))
    seen = []
    _capture(monkeypatch, seen)
    for guest_flag in (True, False):
        try:
            B.ytdl("https://youtu.be/abc123", tmp_path, for_guest=guest_flag)
        except Exception:
            pass
    assert "cookiefile" not in seen[0] and seen[1].get("cookiefile") == str(ck)
    assert seen[0]["allowed_extractors"] == ["default", "-generic"] and "allowed_extractors" not in seen[1]
    seen.clear()
    B.best_quality_guest("https://youtu.be/abc123")
    B.best_quality("https://youtu.be/abc123")
    assert "cookiefile" not in seen[0] and seen[1].get("cookiefile") == str(ck)


def test_gate_ignores_caption_links(monkeypatch):
    monkeypatch.setattr(B, "GUESTS", {7})
    m = FakeMsg.model_construct(text=None, caption="источник https://example.com/page", video=object(),
                                video_note=None, document=None, from_user=SimpleNamespace(id=7),
                                chat=SimpleNamespace(id=7))
    assert asyncio.run(B._guest_gate(m)) is True


def test_guest_batch_capped(monkeypatch):
    monkeypatch.setattr(B, "GUESTS", {7})
    q = asyncio.Queue()
    monkeypatch.setattr(B, "queue", q)
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B.testrun, "take", lambda uid: None)
    monkeypatch.setattr(B, "STATE", {**B.STATE, "job": None})
    urls = [f"https://youtu.be/v{i}" for i in range(10)]
    m = _msg("\n".join(urls))
    asyncio.run(B.on_many_links(m, urls))
    assert q.qsize() == guest.MAX_JOBS
    assert "Ещё 7 не поставил" in m.__dict__["_sent"][-1]


def test_guest_batch_lives_do_not_take_slots(monkeypatch):
    monkeypatch.setattr(B, "GUESTS", {7})
    q = asyncio.Queue()
    monkeypatch.setattr(B, "queue", q)
    monkeypatch.setattr(B, "jobs_sync", lambda: None)
    monkeypatch.setattr(B.testrun, "take", lambda uid: None)
    monkeypatch.setattr(B, "STATE", {**B.STATE, "job": None})
    urls = ["https://twitch.tv/oneshotmlbb", "https://twitch.tv/streamer_two", "https://youtu.be/v1", "https://youtu.be/v2"]
    asyncio.run(B.on_many_links(_msg("\n".join(urls)), urls))
    assert q.qsize() == 2
