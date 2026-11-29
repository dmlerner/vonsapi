"""lint.py: keeps/crisp/hands-on/equipment/step-coverage rules, severities, settings, generate hook."""
import pytest
import yaml

from mealprep import config, generate, lint, recipe

MEAT = {"kcal": 150, "protein_g": 20, "fat_g": 7.5, "sat_fat_g": 3}
SPICE = {"kcal": 300, "protein_g": 12, "carbs_g": 50, "fiber_g": 10}
VEG = {"kcal": 30, "protein_g": 2, "carbs_g": 6, "fiber_g": 4}
STEPS = [
    {"id": "prep", "do": "Season {chicken thigh} and chop {broccoli}", "minutes": 10, "hands_on": 10},
    {"id": "roast", "do": "Roast everything", "minutes": 30, "hands_on": 5, "after": ["prep"], "uses": {"oven": 425}},
]


def make(steps=STEPS, meat="chicken thigh", keeps=4, tags=(), name="Lint test"):
    return recipe.parse({
        "name": name, "servings_basis": 4, "keeps_days": keeps, "tags": list(tags),
        "components": {"protein": [{"food": meat, "qty": 1000, "per_100g": MEAT}],
                       "veg": [{"food": "broccoli", "qty": 800, "per_100g": VEG}]},
        "steps": steps}, where="t")


@pytest.fixture
def cfg():
    # unseasoned_veg is off here so the generic fixtures need no spices; its own tests turn it on (SEASON_ON)
    return config.parse_config({"eaters": [{"name": "Alex", "kcal": 600, "servings_per_week": 4}]})


@pytest.fixture(autouse=True)
def _veg_rule_off(monkeypatch):
    monkeypatch.setitem(lint.DEFAULTS["severity"], "unseasoned_veg", "off")


SEASON_ON = {"lint": {"severity": {"unseasoned_veg": "reject"}}}


def step(sid, do, hands=5, **kw):
    return {"id": sid, "do": do, "minutes": max(hands, kw.pop("minutes", 0)), "hands_on": hands, **kw}


def test_clean_recipe(cfg):
    f = lint.lint(make(), cfg)
    assert f.rejects == [] and f.warns == []


def test_fish_keeps(cfg):
    steps = [step("a", "Bake {salmon} with {broccoli}")]
    assert any("fish_keeps" in m for m in lint.lint(make(steps, meat="salmon", keeps=4), cfg).rejects)
    assert lint.lint(make(steps, meat="salmon", keeps=2), cfg).rejects == []
    assert lint.lint(make([step("a", "Saute {shrimp} with {broccoli}")], meat="shrimp", keeps=3), cfg).rejects


@pytest.mark.parametrize("text,bad", [
    ("Deep-fry {chicken thigh} with {broccoli}", True), ("Bread and fry crispy {chicken thigh} {broccoli}", True),
    ("Stir-fried {chicken thigh} and {broccoli} until crisp-tender", False),
    ("Roast {chicken thigh} and {broccoli}", False)])
def test_crisp(cfg, text, bad):
    got = [m for m in lint.lint(make([step("a", text)]), cfg).rejects if "crisp" in m]
    assert bool(got) == bad


def test_crisp_tag_exempts(cfg):
    assert lint.lint(make([step("a", "Crispy {chicken thigh} {broccoli}")], tags=["crisp-ok"]), cfg).rejects == []


def test_hands_on(cfg):
    steps = [step("a", "Prep {chicken thigh}", 50), step("b", "Prep {broccoli}", 40)]
    assert any("hands_on" in m for m in lint.lint(make(steps), cfg).rejects)
    steps[1] = step("b", "Prep {broccoli}", 25)
    assert lint.lint(make(steps), cfg).rejects == []     # exactly 75 is fine


def test_equipment_uses_and_text(cfg):
    c = config.parse_config({"eaters": [{"name": "D", "kcal": 600, "servings_per_week": 4}], "equipment": ["stovetop"]})
    assert any("equipment" in m for m in lint.lint(make(), c).rejects)              # oven not owned
    steps = [step("a", "Air fry {chicken thigh} and {broccoli}", uses={"stovetop": 1})]
    assert any("air_fryer" in m for m in lint.lint(make(steps), cfg).rejects)
    assert lint.lint(make([step("a", "Sear {chicken thigh} and {broccoli} in a big skillet", uses={"big skillet": 1})]), c).rejects == []
    assert lint.lint(make(), cfg).rejects == []                                      # default equipment has an oven


def test_unused_component(cfg):
    steps = [step("a", "Cook {chicken thigh}")]
    assert any("'broccoli'" in m for m in lint.lint(make(steps), cfg).rejects)


def test_no_steps_and_unlisted_food_are_warnings(cfg):
    f = lint.lint(make([]), cfg)
    assert f.rejects == [] and any("no_steps" in m for m in f.warns)
    f = lint.lint(make([step("a", "Cook {chicken thigh} {broccoli} with garlic and cumin")]), cfg)
    assert f.rejects == [] and len([m for m in f.warns if "unlisted_food" in m]) == 2
    assert checks_ok(make([step("a", "Cook {chicken thigh} {broccoli} with garlic")]), cfg)


def checks_ok(r, cfg):
    return lint.checks(r, [], cfg) == []


def test_severity_and_limits_from_cfg_dict_and_file(cfg, monkeypatch, tmp_path):
    steps = [step("a", "Crispy {chicken thigh} {broccoli}", 90)]
    c = {"lint": {"max_hands_on_minutes": 120, "severity": {"crisp": "warn"}}}
    f = lint.lint(make(steps), c)
    assert f.rejects == [] and any("crisp" in m for m in f.warns)
    c = {"lint": {"severity": {"crisp": "off"}}}
    assert lint.lint(make(steps), c).warns == []
    (tmp_path / "lint.yaml").write_text(yaml.safe_dump({"max_hands_on_minutes": 100}))
    monkeypatch.setenv("MEALPREP_HOME", str(tmp_path))
    assert not any("hands_on" in m for m in lint.lint(make(steps), cfg).rejects)
    with pytest.raises(ValueError):
        lint.settings({"lint": {"bogus": 1}})
    with pytest.raises(ValueError):
        lint.settings({"lint": {"severity": {"crisp": "maybe"}}})


def test_generate_hook_rejects(cfg):
    r = make([step("a", "Deep-fry {chicken thigh} and {broccoli}")])
    v = generate.evaluate(r, [], cfg)
    assert any("lint/crisp" in x for x in v.reasons)


def seasoned_recipe(extra_components, steps):
    comps = {"protein": [{"food": "chicken thigh", "qty": 1000, "per_100g": MEAT}],
             "veg": [{"food": "broccoli", "qty": 800, "per_100g": VEG}],
             "carb": [{"food": "brown rice", "qty": 300, "per_100g": VEG}],
             "sauce": [{"food": f, "qty": 5, "per_100g": SPICE} for f in extra_components]}
    return recipe.parse({"name": "Season test", "servings_basis": 4, "keeps_days": 4,
                         "components": comps, "steps": steps}, where="t")


def unseasoned(r, cfg):
    return [m for m in lint.lint(r, SEASON_ON).rejects if "unseasoned_veg" in m]


def test_unseasoned_veg_flags_salt_pepper_oil_only(cfg):
    steps = [step("a", "Roast {broccoli} and {chicken thigh} with {olive oil}, {salt} and {black pepper}; cook {brown rice}")]
    r = seasoned_recipe(["olive oil", "salt", "black pepper"], steps)
    got = unseasoned(r, cfg)
    assert len(got) == 1 and "broccoli" in got[0] and "brown rice" in got[0]


def test_unseasoned_veg_passes_with_spice_in_same_step(cfg):
    steps = [step("a", "Toss {broccoli} with {olive oil}, {cumin} and {salt}, roast with {chicken thigh}"),
             step("b", "Cook {brown rice} with {garlic}")]
    assert unseasoned(seasoned_recipe(["olive oil", "cumin", "salt", "garlic"], steps), cfg) == []


def test_unseasoned_veg_needs_the_same_step(cfg):
    steps = [step("a", "Roast {broccoli} and {chicken thigh} with {olive oil}"),
             step("c", "Cook {brown rice} with {cumin}"), step("b", "Stir {lemon juice} into the sauce")]
    got = unseasoned(seasoned_recipe(["olive oil", "cumin", "lemon juice"], steps), cfg)
    assert len(got) == 1 and "broccoli" in got[0] and "brown rice" not in got[0]


def test_unseasoned_veg_group_phrase(cfg):
    steps = [step("a", "Toss the vegetables with {olive oil} and {smoked paprika}, roast with {chicken thigh}"),
             step("b", "Boil {brown rice} with {bay leaf}")]
    assert unseasoned(seasoned_recipe(["olive oil", "smoked paprika", "bay leaf"], steps), cfg) == []
    steps = [step("a", "Roast the vegetables and {chicken thigh} with {olive oil}"), step("b", "Boil {brown rice} with {bay leaf}")]
    assert len(unseasoned(seasoned_recipe(["olive oil", "bay leaf"], steps), cfg)) == 1


def test_unseasoned_veg_severity_configurable(cfg):
    steps = [step("a", "Roast {broccoli} and {chicken thigh} with {olive oil}; cook {brown rice}")]
    r = seasoned_recipe(["olive oil"], steps)
    assert lint.DEFAULTS["severity"]["unseasoned_veg"] == "off"      # (patched by the autouse fixture)
    f = lint.lint(r, {"lint": {"severity": {"unseasoned_veg": "warn"}}})
    assert not any("unseasoned_veg" in m for m in f.rejects) and any("unseasoned_veg" in m for m in f.warns)
    assert lint.lint(r, {"lint": {"severity": {"unseasoned_veg": "off"}}}).warns == []


def test_unseasoned_veg_exempts_aromatics_and_legumes(cfg):
    comps = {"protein": [{"food": "chicken thigh", "qty": 1000, "per_100g": MEAT}],
             "veg": [{"food": "onion", "qty": 100, "per_100g": VEG}, {"food": "diced tomatoes canned", "qty": 400, "per_100g": VEG}],
             "carb": [{"food": "black beans canned", "qty": 300, "per_100g": VEG}]}
    r = recipe.parse({"name": "Exempt", "servings_basis": 4, "keeps_days": 4, "components": comps,
                      "steps": [step("a", "Simmer {chicken thigh}, {onion}, {diced tomatoes canned} and {black beans canned}")]}, where="t")
    assert unseasoned(r, cfg) == []
