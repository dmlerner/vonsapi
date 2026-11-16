from pathlib import Path

import pytest

from mealprep import nutrition, recipe, sanity

REAL_DB = Path.home() / ".config" / "mealprep" / "fdc.sqlite"
needs_real = pytest.mark.skipif(not REAL_DB.exists(), reason="real FDC db not loaded")


def test_tiny_whole_vegetable_flagged():
    assert sanity.check_amount("red onion", "veg", 1)
    assert sanity.check_amount("jalapeno", "veg", 1)
    assert sanity.check_amount("jalapeno", "veg", 20) is None


def test_bands():
    assert sanity.check_amount("cumin", "sauce", 4) is None
    assert sanity.check_amount("cumin", "sauce", 400)
    assert sanity.check_amount("olive oil", "sauce", 13.5) is None
    assert sanity.check_amount("zucchini", "veg", 5000)
    assert sanity.check_amount("pork shoulder", "protein", 2)
    assert sanity.check_amount("x", "veg", float("nan"))


def test_pinch_spices_and_secondary_proteins_are_plausible():
    assert sanity.check_amount("dried dill", "other", 0.25) is None
    assert sanity.check_amount("clove powder", "sauce", 0.25) is None
    assert sanity.check_amount("thick-cut bacon", "protein", 48) is None
    assert sanity.check_amount("chicken stock", "sauce", 1494) is None
    assert sanity.check_amount("jalape\u00f1o", "veg", 1)                  # accents folded: still flagged
    assert sanity.check_amount("dried apricots", "other", 0.25)           # "dried" alone is not a spice
    assert sanity.check_amount("ground beef", "protein", 5)


def test_jalapeno_each_override():
    # shipped override beats FDC's 14 g "pepper" portion
    assert nutrition._override(1, "Peppers, jalapeno, raw", "each") == 20


@needs_real
def test_shipped_recipes_are_plausible():
    assert sanity.check_recipes(recipe.load_all(REAL_DB)) == []


@needs_real
def test_check_grams_candidate():
    r = recipe.load_all(REAL_DB)[0]
    bad = list(r.grams)
    bad[0] = 1.0
    assert [i.food for i in sanity.check_grams(r, bad)] == [r.components[0].food]
