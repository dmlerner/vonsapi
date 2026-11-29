"""recipe.py: schema validation, per-serving macros, starter recipes vs. label-derived numbers.

Uses the real FDC db when ~/.config/mealprep/fdc.sqlite exists (starter recipes, label check);
schema tests use the tiny `fdc_db` fixture."""
import copy
from pathlib import Path

import numpy as np
import pytest
import yaml

from mealprep import recipe

REAL_DB = Path.home() / ".config" / "mealprep" / "fdc.sqlite"
needs_real = pytest.mark.skipif(not REAL_DB.exists(), reason="real FDC db not loaded (mealprep fdc-load)")

# fixture ids: 1 onions raw, 2 white rice raw, 3 garlic raw, 4 chicken thigh raw
BASE = {
    "name": "t", "servings_basis": 2,
    "components": {
        "protein": [{"food": "chicken", "fdc": 4, "qty": "1 lb", "scalable": True}],
        "veg": [{"food": "onion", "fdc": 1, "qty": 300, "min_g_per_serving": 100}],
        "carb": [{"food": "rice", "fdc": 2, "qty": 100, "optional": True}],
        "sauce": [{"food": "garlic", "fdc": 3, "qty": "2 clove"}],
    },
    "steps": [{"id": "a", "do": "Cook {chicken}", "minutes": 10, "hands_on": 5},
              {"id": "b", "do": "Add {garlic} and {onion}", "minutes": 5, "after": ["a"], "uses": {"oven": 425}}],
}


def make(**over):
    d = copy.deepcopy(BASE)
    for k, v in over.items():
        d[k] = v
    return d


def test_parse_defaults_and_grams(fdc_db):
    r = recipe.parse(make(), fdc_db)
    assert r.names == ["chicken", "onion", "rice", "garlic"]
    chicken, onion, rice, garlic = r.components
    assert chicken.grams == pytest.approx(453.592) and chicken.packaged and chicken.scalable
    assert not onion.packaged and onion.min_g_per_serving == 100 and onion.category == "veg"
    assert rice.optional
    assert garlic.scales_with == "protein" and garlic.grams == pytest.approx(6)  # 2 x 3 g clove override
    assert chicken.scales_with is None


def test_per_serving_math_and_vector_form(fdc_db):
    r = recipe.parse(make(), fdc_db)
    s = recipe.per_serving(r)
    n = r.components[0].nutrients_100g
    # protein only from chicken+onion+rice+garlic, by hand
    expect = sum(c.grams * c.nutrients_100g.protein_g / 100 for c in r.components) / 2
    assert s.protein_g == pytest.approx(expect)
    assert s.veg_g == pytest.approx(150)           # onion only, 300 g / 2
    assert s.added_sugar_g == pytest.approx(r.components[3].grams * r.components[3].nutrients_100g.sugar_g / 100 / 2)
    assert s.net_carbs_g == pytest.approx(max(s.carbs_g - s.fiber_g, 0))
    # dict override + servings
    s2 = recipe.per_serving(r, {"rice": 0}, servings=4)
    assert s2.veg_g == pytest.approx(75) and s2.kcal < s.kcal / 2 + 1
    # vector form: batch of 2 candidates, same answer as per_serving
    g = np.array([r.grams, r.grams * [1, 1, 0, 1]])
    v = recipe.serving_vector(r.per_gram(), g, 2)
    assert v.shape == (2, len(recipe.COLUMNS))
    assert v[0, 0] == pytest.approx(s.kcal) and v[1, 0] == pytest.approx(s2.kcal * 2)
    assert recipe.net_carbs(v)[0] == pytest.approx(s.net_carbs_g)
    assert n.kcal > 0


def test_per_gram_scaling_is_linear(fdc_db):
    r = recipe.parse(make(), fdc_db)
    a = recipe.serving_vector(r.per_gram(), r.grams, 2)
    b = recipe.serving_vector(r.per_gram(), r.grams * 2, 2)
    assert np.allclose(b, 2 * a)


@pytest.mark.parametrize("mutate,msg", [
    (lambda d: d["steps"].append({"id": "a", "do": "x"}), "unique id"),
    (lambda d: d["steps"][1].update(after=["nope"]), "unknown"),
    (lambda d: d["steps"][0].update(after=["b"]), "cycle"),
    (lambda d: d["steps"][0].update(do="Cook {beef}"), "{beef} is not a component"),
    (lambda d: d["steps"][0].update(hands_on=20), "hands_on"),
    (lambda d: d["steps"][0].update(extra=1), "unknown keys"),
    (lambda d: d["steps"][1].update(uses=["oven"]), "uses"),
    (lambda d: d["components"]["sauce"][0].update(scales_with="beef"), "scales_with"),
    (lambda d: d["components"]["sauce"][0].update(scales_with="garlic"), "itself"),
    (lambda d: d["components"]["veg"][0].update(food="chicken"), "duplicate"),
    (lambda d: d["components"]["veg"][0].update(fdc=999), "unknown FDC"),
    (lambda d: d["components"]["veg"][0].pop("fdc"), "fdc id"),
    (lambda d: d["components"]["veg"][0].update(qty="a lot"), "parse"),
    (lambda d: d["components"]["veg"][0].update(qty="1 parsec"), "no gram weight"),
    (lambda d: d["components"].update(dessert=[]), "category"),
    (lambda d: d.update(keeps_days=6), "keeps_days"),
    (lambda d: d.update(servings_basis=0), "servings_basis"),
    (lambda d: d.update(bogus=1), "unknown keys"),
])
def test_validation_errors(fdc_db, mutate, msg):
    d = make()
    mutate(d)
    with pytest.raises(recipe.RecipeError, match=msg):
        recipe.parse(d, fdc_db)


def test_scales_with_component_name_and_per_100g(fdc_db):
    d = make()
    d["components"]["sauce"][0]["scales_with"] = "chicken"
    d["components"]["sauce"].append({"food": "mystery sauce", "qty": "30 g",
                                     "per_100g": {"kcal": 200, "sugar_g": 40}})
    r = recipe.parse(d, fdc_db)
    assert r.component("garlic").scales_with == "chicken"
    assert recipe.per_serving(r, {"chicken": 0, "onion": 0, "rice": 0, "garlic": 0}).added_sugar_g == pytest.approx(6)


def test_load_by_stem_name_and_cli(fdc_db, tmp_path, capsys):
    (tmp_path / "my-dish.yaml").write_text(yaml.safe_dump(make(name="My Dish")))
    assert recipe.load("my-dish", fdc_db, tmp_path).name == "My Dish"
    assert recipe.load("my dish", fdc_db, tmp_path).name == "My Dish"
    with pytest.raises(FileNotFoundError):
        recipe.load("nothing", fdc_db, tmp_path)


# ------------------------------------------------ starter recipes (real FDC)

# Label figures per printed serving: (serving g, kcal, protein g, carbs g, fiber g), typical US
# retail Nutrition Facts panels (93/7 ground beef raw 4 oz, boneless thighs 4 oz, Bush's kidney
# beans (label is per 130 g with liquid; here one 15 oz can = 3.5 servings, ~85-90% of it in the 255 g of drained solids), Hunt's crushed tomatoes 1/2 cup, Lundberg brown rice 1/4 cup dry, Kikkoman soy,
# Costco/Kirkland oils, produce from the FDA raw-fruit/vegetable poster values, ...).
LABELS = {
    "93% lean ground beef": (112, 170, 23, 0, 0), "boneless skinless chicken thighs": (112, 130, 21, 0, 0),
    "broccoli florets": (91, 30, 3, 6, 2), "dry brown rice": (45, 160, 3.5, 34, 2),
    "shredded carrot": (61, 25, 0.6, 6, 1.7), "soy sauce": (16, 10, 1, 1, 0), "honey": (21, 60, 0, 17, 0),
    "sesame oil": (14, 120, 0, 0, 0), "olive oil": (14, 120, 0, 0, 0), "sweet potato": (114, 100, 2, 24, 4),
    "brussels sprouts": (85, 35, 3, 8, 3), "red bell pepper": (119, 30, 1, 7, 2),
    "yellow onion": (110, 45, 1, 11, 2), "canned kidney beans": (255, 330, 22, 62, 19),
    "crushed tomatoes": (121, 40, 2, 9, 2), "zucchini": (124, 20, 2, 4, 1), "chili powder": (8, 25, 1, 4, 3),
    "cumin": (2, 8, 0.4, 1, 0.2), "garlic": (3, 5, 0.2, 1, 0.1), "paprika": (2.3, 6, 0.3, 1.2, 0.8),
    "ginger": (6, 5, 0.1, 1, 0.1),
    "smoked paprika": (2.3, 6, 0.3, 1.2, 0.8), "oregano dried": (1, 3, 0.1, 0.7, 0.4), "lime juice": (15, 4, 0.1, 1.3, 0.1),
    "green onions": (15, 5, 0.3, 1.1, 0.4), "rice vinegar": (15, 3, 0, 0.9, 0),
    "red pepper flakes": (2, 6, 0.3, 1.1, 0.6),
}


def label_totals(r):
    k = p = nc = f = 0.0
    for c in r.components:
        g, kcal, prot, carbs, fib = LABELS[c.food]
        s = c.grams / g
        k += kcal * s; p += prot * s; nc += (carbs - fib) * s; f += fib * s
    return np.array([k, p, nc, f]) / r.servings_basis


STARTERS = {"korean-beef-bowls", "sheet-pan-chicken-thighs", "beef-and-bean-chili"}


@pytest.fixture(scope="module")
def starters():
    d = Path(recipe.paths.recipes_dir())     # sheet-pan-chicken-thighs is archived but still a good label-check fixture
    return {f.stem: recipe.load_file(f, REAL_DB) for f in sorted([*d.glob("*.yaml"), *(d / "archive").glob("*.yaml")])}


@needs_real
def test_three_starters_exist_and_fit_targets(starters):
    assert STARTERS <= set(starters)
    for name in STARTERS:
        s = recipe.per_serving(starters[name])
        # literal targets from design.md (config.py holds the real ones)
        assert 570 <= s.kcal <= 630, name
        assert s.protein_g >= 45 and s.net_carbs_g <= 35 and s.fiber_g >= 8, name
        assert s.added_sugar_g <= 6 and s.sat_fat_g <= 10 and s.veg_g >= 150, name
        r = starters[name]
        assert any(c.packaged for c in r.components) and r.steps and r.keeps_days <= 4


@needs_real
@pytest.mark.parametrize("name", sorted(STARTERS))
def test_starters_match_label_derived_numbers_within_5pct(starters, name):
    r = starters[name]
    s = recipe.per_serving(r)
    kcal, prot, net, fib = label_totals(r)
    assert s.kcal == pytest.approx(kcal, rel=0.05)
    assert s.protein_g == pytest.approx(prot, rel=0.05)
    assert s.net_carbs_g == pytest.approx(net, abs=4)   # label carbs/fiber are rounded to whole grams
    assert s.fiber_g == pytest.approx(fib, abs=2)


@needs_real
def test_starter_steps_reference_real_components(starters):
    for r in starters.values():
        assert {ph for s in r.steps for ph in __import__("re").findall(r"\{([^{}]*)\}", s.do)} <= set(r.names)


def test_flex_parsed_and_validated():
    base = {"name": "x", "servings_basis": 4, "components": {"veg": [
        {"food": "v", "qty": 100, "per_100g": {"kcal": 30}, "scalable": True, "flex": 0.5}]}}
    assert recipe.parse(base).components[0].flex == 0.5
    base["components"]["veg"][0]["flex"] = 5
    with pytest.raises(recipe.RecipeError, match="flex"):
        recipe.parse(base)
    del base["components"]["veg"][0]["flex"]
    assert recipe.parse(base).components[0].flex is None
