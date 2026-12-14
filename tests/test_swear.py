"""Запикивание: мат ловим, обычные слова («тебе», «себе», «хлеба») — нет."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import subs  # noqa: E402

CLEAN = ("тебе себе тебя небо хлеба ребенок ребёнок учеба учёба требует погребе оскорбляет употребляет "
         "страхую застрахуйте сукно мудрый мудрость художник хуже обед побег разбег убежать объехать "
         "неба гребень щебень колеблется сабля корабля рубля суккуленты судак shitake плохую неплохую тихую сухую глухую лихую бляха бляшка "
         "Глеб Глеба Глебу сучковатый Сучков").split()
SWEARS = ("хуй хуёвый нахуй похуй охуел пизда распиздяй ебать ёбаный еблан заебал наебал съебался "
          "уебок выебываться долбоеб проебал бля блять сука суки сукин сучка мудак мудила пидор пидарас "
          "залупа шлюха fuck shit bullshit bitch "
          "отъебись взъебал надъебал остоебал злоебучий долбаёб motherfucker shitshow нихуя похуист "
          "охуенно сучонок сучара мудозвон пидрила").split()


@pytest.mark.parametrize("w", CLEAN)
def test_clean_words_not_bleeped(w):
    assert not subs.SWEAR.search(w), w
    assert subs.censor_word(w) == w


@pytest.mark.parametrize("w", SWEARS)
def test_swears_bleeped(w):
    assert subs.SWEAR.search(w), w
    assert subs.censor_word(w) != w
