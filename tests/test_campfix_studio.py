"""Автоисправление тегов через Studio: нужный канал, понятная причина сбоя, скрин и HTML страницы."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ytupload  # noqa: E402

CID = ytupload._chan("game")["id"] or "UC" + "x" * 22


class Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.page.visible

    def count(self):
        return 1 if self.page.app else 0

    def inner_text(self, timeout=0):
        return self.page.body


class Keys:
    def __init__(self):
        self.pressed = []

    def press(self, k):
        self.pressed.append(k)


class Page:
    def __init__(self, url, visible=False, app=True, body=""):
        self.url, self.visible, self.app, self.body = url, visible, app, body
        self.keyboard, self.clock = Keys(), 0.0

    def locator(self, sel):
        return Loc(self, sel)

    def wait_for_timeout(self, ms):
        self.clock += ms / 1000

    def screenshot(self, path, full_page=False):
        Path(path).write_bytes(b"png")

    def content(self):
        return "<html>studio</html>"


@pytest.fixture
def clock(monkeypatch):
    holder = {}
    monkeypatch.setattr(ytupload.time, "time", lambda: holder["page"].clock if "page" in holder else 0.0)
    return holder


def test_editor_found(clock):
    page = clock["page"] = Page(f"{ytupload.STUDIO}/video/v1/edit", visible=True)
    d, t = ytupload._wait_editor(page, "v1", "game")
    assert d.sel == ytupload.TAG_DB and t.sel == ytupload.TAG_TB


def test_login_lost(clock):
    page = clock["page"] = Page("https://accounts.google.com/ServiceLogin")
    with pytest.raises(RuntimeError, match="вход"):
        ytupload._wait_editor(page, "v1", "game")


def test_video_not_on_channel(clock):
    page = clock["page"] = Page(f"{ytupload.STUDIO}/channel/{CID}/videos")
    with pytest.raises(RuntimeError, match="нет на канале"):
        ytupload._wait_editor(page, "v1", "game")


def test_verify_asked(clock):
    page = clock["page"] = Page(f"{ytupload.STUDIO}/video/v1/edit", app=False, body="Подтверждение личности")
    with pytest.raises(RuntimeError, match="подтвердить личность"):
        ytupload._wait_editor(page, "v1", "game")


def test_timeout_is_readable_and_presses_esc(clock):
    page = clock["page"] = Page(f"{ytupload.STUDIO}/video/v1/edit", app=False)
    with pytest.raises(RuntimeError) as e:
        ytupload._wait_editor(page, "v1", "game", wait_s=30)
    assert "не появилось поле описания" in str(e.value) and "/video/v1/edit" in str(e.value)
    assert "Escape" in page.keyboard.pressed


def test_short_err_hides_playwright_log():
    e = Exception('Locator.wait_for: Timeout 60000ms exceeded.\nCall log:\n  - waiting for locator("#x")')
    assert ytupload._short_err(e) == "Studio не ответила вовремя"
    assert ytupload._short_err(RuntimeError("не нажимается «Сохранить»\nещё")) == "не нажимается «Сохранить»"


def test_debug_saved_and_trimmed(monkeypatch, tmp_path):
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ytupload, "DEBUG_KEEP", 2)
    page = Page("x")
    for i in range(3):
        monkeypatch.setattr(ytupload.time, "strftime", lambda f, i=i: f"t{i}")
        shot = ytupload._studio_debug(page, "campfix_v1")
    assert shot and shot.exists() and shot.with_suffix(".html").read_text(encoding="utf-8").startswith("<html>")
    assert len(list((tmp_path / "debug").iterdir())) == 2


def test_wrong_channel_fails_all_with_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)

    class P(Page):
        def goto(self, url, **k):
            self.url = f"{ytupload.STUDIO}/channel/UC{'y' * 22}"

        def wait_for_url(self, *a, **k):
            pass

    page = P("")
    assert "не тот канал" in ytupload._studio_channel(page, "game")


def test_studio_error_page_means_missing(clock):
    class P(Page):
        reloads = 0

        def reload(self, **k):
            self.reloads += 1

    page = clock["page"] = P(f"{ytupload.STUDIO}/video/v1/edit", app=True, body="Произошла ошибка")
    with pytest.raises(ytupload.StudioMissing, match="удалён или выложен на другой канал"):
        ytupload._wait_editor(page, "v1", "game")
    assert page.reloads == 1


def test_skip_ids_deleted_and_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)
    (tmp_path / "deleted.jsonl").write_text('{"id": "d1"}\nмусор\n', encoding="utf-8")
    ytupload._skip_add("m1", "нет на канале")
    ytupload._skip_add("m2", "удалён")
    assert ytupload.campfix_skip_ids() == {"d1", "m1", "m2"}
