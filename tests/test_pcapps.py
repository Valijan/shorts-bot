"""/anydesk: запускает только AnyDesk и Claude, гостю недоступна."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import bot as B  # noqa: E402
from app import guest, pcapps  # noqa: E402


def _win(monkeypatch, menu, alive):
    """Поддельная Windows: menu — ярлыки «Пуска», alive — работающие программы."""
    ran = []
    monkeypatch.setattr(pcapps.sys, "platform", "win32")
    monkeypatch.setattr(pcapps, "_start_apps", lambda: menu)
    monkeypatch.setattr(pcapps, "_known_exe", lambda name: None)
    monkeypatch.setattr(pcapps, "running", lambda name: name in alive)
    monkeypatch.setattr(pcapps, "subprocess", SimpleNamespace(
        Popen=lambda cmd: (ran.append(cmd), alive.add("AnyDesk" if "any" in cmd[1] else "Claude"))))
    return ran


def test_parse_start_apps():
    one = '{"Name":"AnyDesk","AppID":"any"}'
    assert pcapps.parse_start_apps(one) == {"anydesk": "any"}
    assert pcapps.parse_start_apps(f'[{one},{{"Name":"Claude","AppID":"cl!App"}}]') == {"anydesk": "any", "claude": "cl!App"}
    assert pcapps.parse_start_apps("") == pcapps.parse_start_apps("ошибка") == {}


def test_launches_both(monkeypatch):
    ran = _win(monkeypatch, {"anydesk": "any", "claude": "cl!App", "steam": "st"}, set())
    assert pcapps.launch(wait=0) == {"AnyDesk": "started", "Claude": "started"}
    assert ran == [["explorer.exe", "shell:AppsFolder\\any"], ["explorer.exe", "shell:AppsFolder\\cl!App"]]


def test_missing_and_already_running(monkeypatch):
    _win(monkeypatch, {"anydesk": "any"}, {"AnyDesk"})
    res = pcapps.launch(wait=0)
    assert res == {"AnyDesk": "already", "Claude": "missing"}
    assert "Claude не нашёл" in pcapps.report(res)


def test_guest_denied_and_in_menu():
    assert guest.message_verdict("/anydesk", False, False, False) == "deny"
    assert "anydesk" in dict(B.MENU_COMMANDS)
    assert "anydesk" not in dict(guest.COMMANDS)
