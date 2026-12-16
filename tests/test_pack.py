from app import ai


def test_humanize_strips_invisible():
    assert ai.humanize("Камбэк\u200b с\u00a0одной\ufeff вышкой\u00ad") == "Камбэк с одной вышкой"


def test_tags_capped_for_instagram():
    tags = ai.clean_tags("#a #b #c #d #e #f #g", "#mlbb")
    assert len(tags.split()) == 5 and tags.endswith("#shorts")


def test_publish_text_humanized_offline(monkeypatch):
    monkeypatch.setattr(ai.cfg, "LLM_ON", False)
    p = ai.publish_text({"title": "Фанни\u200b вынесла всех", "start": 0, "end": 10, "type": "kill"}, [], "mlbb")
    assert "\u200b" not in p["title"] and len(p["tags"].split()) <= 5


def test_pack_check_ok_and_warn():
    good = {"title": "Фанни вынесла 5 врагов 🔥", "desc": "Тимфайт у лорда. Подписывайся!", "tags": "#mlbb #fanny #shorts"}
    assert ai.pack_check(good).startswith("✅")
    bad = {"title": "А" * 70, "desc": "#mlbb в этом видео. Подпишись и напиши в комментариях", "tags": "#a #shorts"}
    line = ai.pack_check(bad, "ФАННИ ВЫНЕСЛА ВСЕХ СРАЗУ")
    assert line.startswith("⚠️") and "70/60" in line and "призывов 2" in line and "обложка 4" in line


def test_pack_fix_removes_stamps_and_tags():
    p = ai.pack_fix({"title": "x", "desc": "В этом видео катка. Отметь друга, который так играет!",
                     "tags": "#a #b #c #d #e #f #shorts"})
    assert "этом видео" not in p["desc"] and "Отметь" not in p["desc"] and len(p["tags"].split()) == 5
    assert p["tags"].endswith("#shorts")
