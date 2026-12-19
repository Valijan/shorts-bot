"""Мелочи из проверки: доступ без владельца, ссылки в текстах ИИ, куки streamlink, модель SFace, старые файлы."""
import asyncio
import hashlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram.types import Message  # noqa: E402

from app import ai, live, outro, selfupdate  # noqa: E402
from app import bot as B  # noqa: E402


class FakeMsg(Message):
    def answer(self, text, **kw):
        self.__dict__.setdefault("_sent", []).append(text)

        async def done():
            return None
        return done()


def test_unconfigured_bot_answers_nobody(monkeypatch):
    monkeypatch.setattr(B.cfg, "ALLOWED_USERS", set())
    monkeypatch.setattr(B.cfg, "ALLOWED_NAMES", set())
    monkeypatch.setattr(B.cfg, "CUT_ONLY_NAMES", set())
    monkeypatch.setattr(B, "GUESTS", set())
    saved = []
    monkeypatch.setattr(B, "_save_owners", lambda ids: saved.append(ids))
    user = SimpleNamespace(id=42, is_bot=False, username="stranger")
    m = FakeMsg.model_construct(text="/start", from_user=user)
    called = []

    async def handler(event, data):
        called.append(1)
    asyncio.run(B.AccessMiddleware()(handler, m, {"event_from_user": user}))
    assert not called and not saved and not B.cfg.ALLOWED_USERS
    assert "<code>42</code>" in m.__dict__["_sent"][0]


def test_links_removed_from_ai_texts():
    assert ai.strip_links("Смотри t.me/spam и https://evil.io/x тут") == "Смотри и тут"
    assert "evil" not in ai.clean_title("Лучший момент www.evil.com 🔥")
    assert ai.strip_links("Камбэк в MLBB, 3 убийства") == "Камбэк в MLBB, 3 убийства"
    assert ai.strip_links("заходите в discord.gg/abc и youtu.be/x") == "заходите в и"
    assert ai.clean_title("Лучший игрок.Pro сезона") == "Лучший игрок.Pro сезона"   # слово, а не сайт


def test_streamlink_cookies_in_private_file(tmp_path):
    p = live.cookie_config(tmp_path / "s.conf", ["SID=abc", "bad=x\ny"])
    assert p.read_text(encoding="utf-8") == "http-cookie=SID=abc\n"
    if os.name != "nt":
        assert (p.stat().st_mode & 0o077) == 0
    assert live.cookie_config(tmp_path / "n.conf", []) is None


def test_live_cmd_has_no_cookie_on_command_line(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "yt_cookies", lambda: ["SID=secret"])
    s = SimpleNamespace(src={"platform": "youtube"}, dir=tmp_path)
    c = live.LiveSession._cmd(s, "https://www.youtube.com/watch?v=x", 0)
    assert "secret" not in " ".join(c) and "--config" in c


def test_sface_checked_by_sha256(monkeypatch, tmp_path):
    good = b"model-bytes"
    sha = hashlib.sha256(good).hexdigest()
    import io
    import urllib.request

    def fake_get(url, timeout=None):
        return io.BytesIO(fake_get.data)
    monkeypatch.setattr(urllib.request, "urlopen", fake_get)
    f = tmp_path / "face_sface.onnx"
    fake_get.data = b"tampered"
    with pytest.raises(RuntimeError, match="контрольная сумма"):
        outro._fetch_sface(f, "https://x", sha)
    assert not f.exists() and not (tmp_path / "face_sface.onnx.part").exists()
    fake_get.data = good
    outro._fetch_sface(f, "https://x", sha)
    assert f.read_bytes() == good


def test_prune_stale_only_code(tmp_path):
    (tmp_path / "app").mkdir()
    for n in ("bot.py", "old.py"):
        (tmp_path / "app" / n).write_text("")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "x.py").write_text("")
    assert selfupdate.prune_stale(tmp_path, {"app/old.py"}) == []   # неполный архив — ничего не трогаем
    assert selfupdate.prune_stale(tmp_path, {"app/bot.py"}) == ["app/old.py"]
    assert (tmp_path / "app" / "bot.py").exists() and (tmp_path / "data" / "x.py").exists()
