"""YouTube API: теги и удаление идут через API, при ошибке — через Studio."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ytapi, ytupload  # noqa: E402


def test_tags_via_api(monkeypatch):
    store = {"v1": {"title": "Камбэк #shorts", "desc": "текст"}, "v2": {"title": "Ок #SmetanaMlbb #shorts",
                                                                          "desc": "x\n#SmetanaMlbb"}}
    monkeypatch.setattr(ytapi, "available", lambda ch: True)
    monkeypatch.setattr(ytapi, "info", lambda ch, vids: {v: dict(store[v]) for v in vids if v in store})

    def upd(ch, vid, t, d):
        store[vid] = {"title": t, "desc": d}
    monkeypatch.setattr(ytapi, "update_text", upd)
    monkeypatch.setattr(ytupload, "_set_campaign_tags_studio", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    r = ytupload.set_campaign_tags(["v1", "v2"], "#SmetanaMlbb", ["#oneshotmlbb"])
    assert "v1" in r["done"] and not r["failed"]
    assert "#SmetanaMlbb" in store["v1"]["title"] and "#SmetanaMlbb" in store["v1"]["desc"]


def test_delete_falls_back_to_studio(monkeypatch, tmp_path):
    monkeypatch.setattr(ytupload.cfg, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ytapi, "available", lambda ch: True)

    def dele(ch, vid):
        if vid == "bad":
            raise RuntimeError("403")
    monkeypatch.setattr(ytapi, "delete", dele)
    monkeypatch.setattr(ytupload, "_delete_videos_studio", lambda vids, ch, p: {"done": list(vids), "failed": {}})
    r = ytupload.delete_videos(["ok", "bad"])
    assert sorted(r["done"]) == ["bad", "ok"]


def test_not_available_without_token(tmp_path, monkeypatch):
    monkeypatch.setattr(ytapi, "CLIENT", tmp_path / "none.json")
    assert not ytapi.available("game")
