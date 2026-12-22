"""Права проверяются до публикации, клипы фильмов без музыки, Instagram узнаёт окно выбора видео."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import bot as B
from app import rights, social, store, ui, ytupload
from test_publishing_recovery import box  # noqa: F401


@pytest.mark.parametrize("text,want", [
    ("Проверка завершена. Нарушений не найдено.", "clean"),
    ("Авторские права\nПроблем не обнаружено", "clean"),
    ("Checks complete. No issues found.", "clean"),
    ("Видео заблокировано во всех странах", "block"),
    ("Авторские права\nВидео будет заблокировано\nСоответствие требованиям рекламы: проблем не обнаружено", "block"),
    ("В этом видео есть контент, защищенный авторским правом.", "claim"),
    ("Реклама: проблем не обнаружено\nАвторские права: обнаружены нарушения", "claim"),
    ("Copyright-protected content found", "claim"),
    ("Если будут обнаружены нарушения, видео может быть заблокировано во всех странах. Проверяем…", ""),
    ("Мы проверим, есть ли в видео контент, защищённый авторским правом", ""),
    ("Авторские права\nИдёт проверка…\nРеклама\nПроблем не обнаружено", ""),
    ("Copyright\nChecking 40%\nAd suitability\nNo issues found", ""),
    ("Реклама\nОбнаружены проблемы\nАвторские права\nПроблем не обнаружено", "clean"),
    ("Copyright\nNo copyright claims found", "clean"),
    ("Copyright\nYour video will not be blocked in any country", ""),
    ("Copyright\nCopyright issue found", "claim"),
    ("Copyright\nPartially blocked", "block"),
    ("Copyright\nVideo can't be viewed: blocked worldwide", "block"),
    ("Авторские права\nНе обнаружен контент, защищённый авторским правом", "clean"),
    ("", "")])
def test_what_youtube_says(text, want):
    assert ytupload.rights_found(text) == want


def test_clip_title_is_not_an_answer():
    title = "Его ролик заблокирован во всех странах"
    assert ytupload.rights_found(f"{title}\nАвторские права\nИдёт проверка", title) == ""


def _wait(monkeypatch, tmp_path, answers):
    seen = []

    class L:
        first = property(lambda s: s)

        def inner_text(self, timeout=0):
            return answers[min(len(seen), len(answers) - 1)]
    page = SimpleNamespace(locator=lambda sel: L(), wait_for_timeout=lambda ms: seen.append(ms), screenshot=lambda path: None)
    return ytupload._wait_checks(page, tmp_path / "s.png"), len(seen)


def test_waits_for_the_answer(monkeypatch, tmp_path):
    assert _wait(monkeypatch, tmp_path, ["Проверяем…", "Проверяем…", "Видео заблокировано во всех странах"]) == ("block", 2)
    assert _wait(monkeypatch, tmp_path, ["Проверяем…"]) == ("", ytupload.CHECK_WAIT // 5)


def _pub(box, monkeypatch, res, meta=None):  # noqa: F811
    calls, back = [], []
    monkeypatch.setattr(ui.ytupload, "upload", lambda *a, **k: calls.append(k) or res)
    monkeypatch.setattr(ui.social, "upload", lambda *a: pytest.fail("на другие площадки тоже нельзя"))
    monkeypatch.setattr(ui, "_plats", lambda m, c: ["yt", "ig"])
    monkeypatch.setattr(ui, "_give_back", back.append)
    monkeypatch.setattr(ui.B, "film_banned", B.film_banned, raising=False)
    box.add("k", {"title": "Сцена 😬 | Очень странные дела #кино", "content": "movie", "qa_ok": True, "approved": True,
                  **(meta or {})})
    asyncio.run(ui._publish(box.bot, "k", 1))
    return calls, back, json.loads((box.dir / "k.json").read_text())


@pytest.mark.parametrize("kind", ["block", "claim"])
def test_found_rights_stop_the_clip(box, monkeypatch, kind):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: [])
    monkeypatch.setattr(ui, "mark_broken", lambda *a: pytest.fail("YouTube исправен"))
    _, back, m = _pub(box, monkeypatch, {"ok": False, "error": "x", "rights": kind, "draft_deleted": True})
    assert back == ["k"] and not m["approved"] and "qa_ok" not in m and m["rights"] == kind
    assert "/banfilm Очень странные дела" in box.sent[-1] and len(box.sent) == 1


def test_owner_can_allow_a_claim(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: [])
    calls, _, _ = _pub(box, monkeypatch, {"ok": False, "error": "x", "rights": "claim"}, {"rights_ok": True})
    assert calls[0]["rights_ok"] is True


def test_blocked_clip_is_not_uploaded_again(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: [])
    for kind in ("block", "claim"):
        calls, _, m = _pub(box, monkeypatch, {"ok": True}, {"rights": kind})
        assert not calls and m["rights"] == kind and "Черновик" not in box.sent[-1]
    assert not ui.can_ig(m, "kino")


def test_lost_message_does_not_offer_a_plain_retry(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: [])

    async def down(*a, **k):
        raise OSError("нет связи")
    box.bot.send_message = down
    _, back, m = _pub(box, monkeypatch, {"ok": False, "error": "x", "rights": "claim"})
    assert back == ["k"] and m["rights"] == "claim"


def test_ban_holds_ready_clips_of_that_film_only(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: ["Брат"])
    monkeypatch.setattr(ui.B, "film_banned", B.film_banned, raising=False)
    monkeypatch.setattr(ui, "_busy_cids", lambda: set())
    box.add("a", {"title": "Сцена | Брат #кино", "content": "movie", "approved": True})
    box.add("b", {"title": "Мой брат вернулся | Сибирь #кино", "content": "movie", "approved": True})
    box.add("c", {"title": "Сцена | Братство", "content": "movie", "approved": True})
    assert ui.hold_banned() == 1 and [x[0] for x in box.q] == ["b", "c"]
    assert (box.dir / "a.mp4").exists() and not json.loads((box.dir / "a.json").read_text())["approved"]


def test_banned_film_is_not_published(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(B, "film_bans", lambda: ["Очень странные дела"])
    calls, back, m = _pub(box, monkeypatch, {"ok": True})
    assert not calls and back == ["k"] and not m["approved"] and "/banfilm" in m["qa"][0] and len(box.sent) == 1


def test_netflix_is_not_cut_without_permission(monkeypatch):
    monkeypatch.setattr(rights, "own_studios", lambda: {})
    assert rights.studio_risk("Netflix")[0] == "high"


def test_music_is_switched_off_once(monkeypatch, tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"1": {"movie_music": "on"}}), encoding="utf-8")
    monkeypatch.setattr(B, "SETTINGS_FILE", f)
    monkeypatch.setattr(B, "load_all", lambda: json.loads(f.read_text(encoding="utf-8")))
    B._migrate_movie_music_off()
    assert B.load_all()["1"]["movie_music"] == "off"
    data = B.load_all()
    data["1"]["movie_music"] = "on"   # владелец включил снова
    store.write_json(f, data)
    B._migrate_movie_music_off()
    assert B.load_all()["1"]["movie_music"] == "on"


def _ig_page(button, field=False):
    got = []

    class Loc:
        def __init__(self, sel):
            self.sel = sel
        first = property(lambda s: s)

        def filter(self, has_text):
            assert has_text.search("Выбрать на компьютере") and has_text.search("Select from computer")
            return self

        def is_visible(self):
            return button

        def wait_for(self, **k):
            if not field:
                raise Exception("Timeout")

        def set_input_files(self, f, timeout=0):
            if not field:
                raise Exception("Timeout")
            got.append(("поле", f))

        def click(self, timeout=0):
            got.append(("кнопка", ""))

    class Chooser:
        value = SimpleNamespace(set_files=lambda f: got.append(("файл", f)))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return SimpleNamespace(locator=Loc, wait_for_timeout=lambda ms: None, expect_file_chooser=lambda timeout: Chooser()), got


def test_instagram_window_with_a_button_only():
    page, got = _ig_page(True)
    assert social._ig_file_input(page, 1000)
    social._ig_set_file(page, Path("v.mp4"))
    assert got == [("кнопка", ""), ("файл", "v.mp4")]
    page, got = _ig_page(False, field=True)
    social._ig_set_file(page, Path("v.mp4"))
    assert got == [("поле", "v.mp4")]
    assert not social._ig_file_input(_ig_page(False)[0], 10)
