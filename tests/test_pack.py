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
