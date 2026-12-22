"""Выкладка в Instagram: «Создать» раскрывает подменю, нужен пункт «Публикация»; понятные причины сбоя."""
import pytest

from app import social


class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def wait_for(self, state="visible", timeout=0):
        if self.sel == social.IG_FILE_SEL and self.page.picker:
            return
        raise Exception(f"Timeout {timeout}ms exceeded.\nCall log: waiting for {self.sel}")

    def click(self, timeout=0):
        self.page.clicks.append(self.sel)
        if self.sel == "[data-sb-post]" and self.page.post_works:
            self.page.picker = True

    def set_input_files(self, f):
        self.page.files.append(f)


class _Kb:
    def __init__(self, page):
        self.page = page

    def press(self, k):
        self.page.clicks.append(k)


class _Page:
    def __init__(self, menu=True, post_works=True, panel=None):
        self.menu, self.post_works, self.panel = menu, post_works, panel
        self.picker, self.clicks, self.files = False, [], []
        self.keyboard = _Kb(self)

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        return [] if self.panel is None else self.panel


@pytest.fixture
def create_ok(monkeypatch):
    monkeypatch.setattr(social, "_ig_open_create", lambda page: page.clicks.append("create") or
                        (setattr(page, "picker", True) if not page.menu else None) or True)


def test_submenu_post_opens_picker(create_ok):
    p = _Page()
    social._ig_open_picker(p)
    assert p.picker and p.clicks == ["create", "[data-sb-post]"]


def test_old_layout_dialog_opens_directly(create_ok):
    p = _Page(menu=False)
    social._ig_open_picker(p)
    assert p.clicks == ["create"]


def test_no_post_item_names_what_panel_shows(create_ok):
    p = _Page(panel=["Главная", "Reels", "Создать"])
    with pytest.raises(RuntimeError, match="не нашёл пункт «Публикация».*Главная, Reels, Создать"):
        social._ig_open_picker(p)
    assert p.clicks.count("create") == 2   # повторил один раз


def test_post_clicked_but_no_picker(create_ok):
    with pytest.raises(RuntimeError, match="окно выбора видео не открылось"):
        social._ig_open_picker(_Page(post_works=False))


def test_no_create_button(monkeypatch):
    monkeypatch.setattr(social, "_ig_open_create", lambda page: False)
    with pytest.raises(RuntimeError, match="не нашёл кнопку «Создать».*Главная, Reels"):
        social._ig_open_picker(_Page(panel=["Главная", "Reels"]))


def test_timeout_becomes_short_step_reason(monkeypatch):
    def boom(page, path, caption, st):
        st["step"] = "подпись"
        raise Exception("Locator.wait_for: Timeout 20000ms exceeded.\nCall log:\n  - waiting for locator")
    monkeypatch.setattr(social, "_instagram_steps", boom)
    with pytest.raises(RuntimeError) as e:
        social._instagram(None, None, "")
    assert str(e.value) == "Instagram, шаг «подпись»: Instagram не ответил вовремя"


def test_own_reason_kept(monkeypatch):
    def boom(page, path, caption, st):
        raise RuntimeError("не нажимается «Далее»")
    monkeypatch.setattr(social, "_instagram_steps", boom)
    with pytest.raises(RuntimeError, match="^не нажимается «Далее»$"):
        social._instagram(None, None, "")
