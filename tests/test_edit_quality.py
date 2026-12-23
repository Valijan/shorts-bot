"""OpenSpec edit-quality и reference-editing: длина фильмов, вырезка пауз, наезд, бит под сценой, подписи действий."""
from app import fx, pipeline, subs


def _w(s, e, w="слово"):
    return {"s": s, "e": e, "w": w}


def test_movie_length_depends_on_rights():
    st = {"content": "movie", "length": "auto"}
    assert pipeline.lengths_for({**st, "_rights": "clean"}) == (60, 120)
    assert pipeline.lengths_for({**st, "length": "short", "_rights": "clean"}) == (60, 120)
    for r in ("", "claim", "block"):   # без чистой пробы весь ролик с эдитом — короче минуты
        assert pipeline.lengths_for({**st, "_rights": r})[1] + 6 <= 59
        assert pipeline.lengths_for({**st, "_rights": r, "kino_outro": "off"})[1] <= 59
    assert pipeline.lengths_for(st)[1] <= 59   # про права ничего не известно
    assert pipeline.lengths_for({"content": "mlbb", "length": "auto"}) == (15, 30)


def test_movie_keep_cuts_dead_air_keeps_action_and_climax():
    words = [_w(0.1, 3.0), _w(4.4, 6.0),          # пауза 1,4 с — режем
             _w(15.0, 17.0), _w(17.2, 18.0),       # до них 9 с драки — оставляем
             _w(19.5, 22.0)]                         # пауза 1,5 с внутри кульминации — оставляем
    c = {"start": 0.0, "end": 24.0, "_swell": [(16.0, 20.0)]}
    keep = pipeline._movie_keep(c, [{"s": 0, "e": 24, "words": words}], {"audio": True})
    assert keep
    gaps = [(a1, b0) for (_, a1), (b0, _) in zip(keep, keep[1:])]
    assert len(gaps) == 1 and abs(gaps[0][0] - 3.15) < 0.01 and abs(gaps[0][1] - 4.25) < 0.01   # 1,4 → 0,3 с
    assert keep[-1] == (4.25, 24.0)   # драка и кульминация целиком, хвост на месте


def test_movie_keep_starts_with_line_and_skips_wordless():
    c = {"start": 0.0, "end": 12.0}
    words = [_w(1.2, 2.0), _w(2.1, 3.0), _w(3.1, 6.0)]
    keep = pipeline._movie_keep(c, [{"s": 0, "e": 12, "words": words}], {"audio": True})
    assert keep and abs(keep[0][0] - 1.05) < 0.01   # тишину 1,2 с перед репликой убрали
    sparse = [{"s": 0, "e": 12, "words": [_w(5.0, 6.0)]}]
    assert pipeline._movie_keep(c, sparse, {"audio": True}) is None   # почти без речи — не режем


def test_remap_moves_climax_and_cuts():
    c = {"start": 0.0, "end": 10.0, "_swell": [(6.0, 8.0)], "cuts": [7.0]}
    segs, c2 = pipeline._remap(c, [{"s": 0, "e": 1, "words": [_w(0, 1)]}], [(0.0, 2.0), (4.0, 10.0)])
    assert c2["end"] == 8.0
    assert c2["_swell"] == [(4.0, 6.0)]
    assert c2["cuts"] == [5.0]


def test_push_expr():
    assert fx.push_expr([], 0.0) == "1"
    z = fx.push_expr([(3.0, 4.5)], start_zoom=0.15, amt=0.08)
    assert z.startswith("min(1.150,") and "0.080*" in z and "0.150*" in z
    sp = pipeline._push_spans({"start": 0.0, "end": 30.0, "_swell": [(20.0, 24.0)]},
                              [{"s": 0.3, "e": 9.0, "t": "фраза"}])
    assert sp == [(0.3, 4.3), (20.0, 24.0)]


def test_quiet_bed_12_15_db_below_speech():
    assert 12.0 <= fx.MOVIE_BED_BELOW <= 15.0


def test_action_captions_in_asterisks():
    segs = [{"s": 10, "e": 13, "t": "ну (смеётся) ладно",
             "words": [_w(10, 10.3, " ну"), _w(10.4, 11, " (смеётся)"), _w(11.2, 11.6, " ладно")]},
            {"s": 14, "e": 15, "t": "[Музыка]", "words": [_w(14, 15, "[Музыка]")]},
            {"s": 16, "e": 17, "t": "(тяжело дышит)", "words": [_w(16, 16.4, " (тяжело"), _w(16.4, 17, " дышит)")]}]
    rest, acts = subs.split_actions(segs, 9.0, 20.0)
    assert [s["t"] for s in rest] == ["ну ладно"]
    assert [t for _, _, t in acts] == ["смеётся", "тяжело дышит"]
    assert all("*" in ln and "Action" in ln for ln in subs._action_lines(acts))


def test_action_captions_only_in_movies(tmp_path):
    segs = [{"s": 1, "e": 2, "t": "(смеётся)", "words": [_w(1, 2, "(смеётся)")]}]
    p = tmp_path / "m.ass"
    subs.build_ass(p, segs, 0.0, 5.0, style={"movie": True, "res_h": 1080})
    assert "*смеётся*" in p.read_text(encoding="utf-8")
