from app import ai


def _setup(monkeypatch, fail_fast):
    calls = []
    monkeypatch.setattr(ai.cfg, "ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ai.cfg, "CLAUDE_MODEL", "smart-m")
    monkeypatch.setattr(ai.cfg, "CLAUDE_MODEL_FAST", "fast-m")
    monkeypatch.setattr(ai, "_fast_off", False)

    def fake(blocks, n, model=""):
        calls.append(model or "smart-m")
        if model == "fast-m" and fail_fast:
            raise RuntimeError("404 not_found_error")
        return "ok"
    monkeypatch.setattr(ai, "_anthropic", fake)
    return calls


def test_fast_tier_uses_fast_model(monkeypatch):
    calls = _setup(monkeypatch, False)
    assert ai.llm("x", 10, "fast") == "ok" and calls == ["fast-m"]
    ai.llm("x", 10)
    assert calls[-1] == "smart-m"


def test_fast_falls_back_and_switches_off(monkeypatch):
    calls = _setup(monkeypatch, True)
    assert ai.llm("x", 10, "fast") == "ok" and calls == ["fast-m", "smart-m"]
    ai.llm("x", 10, "fast")
    assert calls[-1] == "smart-m" and calls.count("fast-m") == 1
