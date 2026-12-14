"""Пресеты: значения допустимые, и итог не зависит от того, какой пресет стоял раньше."""
import itertools
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "1:x")


def test_presets(tmp_path, monkeypatch):
    import app.bot as B
    monkeypatch.setattr(B, "SETTINGS_FILE", tmp_path / "s.json")
    for name, (_, vals) in B.PRESETS.items():   # каждое значение есть в списке вариантов настройки
        for k, v in vals.items():
            if k in B.OPTIONS:
                assert str(v) in [str(x[1]) for x in B.OPTIONS[k]], (name, k, v)
    for a, b in itertools.permutations(B.PRESETS, 2):
        B.apply_preset(1, a)
        B.apply_preset(1, b)
        st = B.get_settings(1)
        for k, v in B.preset_values(b).items():
            assert st.get(k) == v, (a, "→", b, k)
