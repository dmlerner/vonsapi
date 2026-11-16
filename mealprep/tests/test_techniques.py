"""Technique library: schema, safety minimums, recipe references."""
import pytest
import yaml

from mealprep import paths, recipe, techniques


def test_library_loads_and_every_prerequisite_exists():
    lib = techniques.load_all()
    assert len(lib) >= 20
    for t in lib.values():
        assert t.how and t.why and t.level in (1, 2, 3)
        assert all(p in lib for p in t.prerequisites)


def test_shipped_doneness_temps_meet_fsis_minimums_and_cite_sources():
    for t in techniques.load_all().values():
        for d in t.doneness:
            if d["safe_kind"] != "time-temp":
                assert d["safe_f"] >= techniques.FSIS_MIN_F[d["safe_kind"]], (t.id, d)
            if d.get("quality_f"):
                assert "quality target" in d["quality_f"]
        if t.doneness:
            assert any("fsis.usda.gov" in s or "douglasbaldwin" in s for s in t.sources), t.id


def _raw(**over):
    d = {"id": "x", "name": "X", "category": "heat", "level": 1, "summary": "s", "why": "w", "how": ["a"]}
    d.update(over)
    return d


def test_unsafe_temp_is_refused():
    bad = _raw(doneness=[{"food": "chicken", "safe_kind": "poultry", "safe_f": 150}],
               sources=["https://www.fsis.usda.gov/x"])
    with pytest.raises(techniques.TechniqueError, match="below the USDA/FSIS minimum 165"):
        techniques.parse(bad)


def test_doneness_needs_source_and_quality_label():
    with pytest.raises(techniques.TechniqueError, match="source"):
        techniques.parse(_raw(doneness=[{"food": "c", "safe_kind": "poultry", "safe_f": 165}]))
    with pytest.raises(techniques.TechniqueError, match="quality"):
        techniques.parse(_raw(doneness=[{"food": "c", "safe_kind": "poultry", "safe_f": 165, "quality_f": "180 F"}],
                              sources=["https://www.fsis.usda.gov/x"]))


def test_details_html_escapes_and_labels():
    t = techniques.parse(_raw(why="a < b", doneness=[{"food": "c", "safe_kind": "poultry", "safe_f": 165,
                                                       "quality_f": "thighs 175 F (quality target)"}],
                              sources=["https://www.fsis.usda.gov/x"]))
    h = techniques.details_html(t)
    assert "a &lt; b" in h and "safe minimum 165 F" in h and "Quality target" in h


def test_every_shipped_recipe_step_technique_is_known():
    lib = techniques.load_all()
    for f in paths.recipes_dir().glob("*.yaml"):         # raw YAML: the FDC fixture db lacks most foods
        d = yaml.safe_load(f.read_text())
        used = [s["technique"] for s in d["steps"] if "technique" in s]
        assert used and set(used) | set(d.get("techniques", [])) <= set(lib), f.name


def _tiny(**over):
    d = {"name": "t", "servings_basis": 2,
         "components": {"protein": [{"food": "x", "qty": "100 g", "per_100g": {"kcal": 100}}]},
         "steps": [{"id": "a", "do": "Cook {x}", "technique": "sear"}], "techniques": ["knife-dice"]}
    d.update(over)
    return d


def test_recipe_techniques_validated_and_merged():
    r = recipe.parse(_tiny())
    assert r.steps[0].technique == "sear" and r.techniques == ("knife-dice", "sear")
    with pytest.raises(recipe.RecipeError, match="no-such-thing"):
        recipe.parse(_tiny(steps=[{"id": "a", "do": "Cook {x}", "technique": "no-such-thing"}]))
    with pytest.raises(recipe.RecipeError, match="nope"):
        recipe.parse(_tiny(techniques=["nope"]))
