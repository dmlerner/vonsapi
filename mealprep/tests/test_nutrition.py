import pytest

from mealprep import nutrition as n


def test_load_counts_and_idempotent(fdc_db):
    from conftest import FIXTURES
    stats = n.load([FIXTURES / "fdc"], fdc_db)  # second run: same result, no duplicates
    assert stats == {"food": 5, "nutrient": 5, "portion": 7}  # sample_food row ignored


def test_nutrients_per_100g(fdc_db):
    o = n.nutrients(1)
    assert (o.kcal, o.protein_g, o.carbs_g, o.fiber_g, o.sugar_g, o.sat_fat_g) == (40, 1.1, 9.34, 1.7, 4.24, 0.04)
    assert o.net_carbs_g == pytest.approx(7.64)
    assert "fat_g" in o.missing


def test_kcal_falls_back_to_atwater_and_scales(fdc_db):
    c = n.nutrients_for(4, 200)
    assert c.kcal == 240 and c.protein_g == 38


def test_unit_table(fdc_db):
    assert n.to_grams(2, 1, "cup") == 185           # cup of dry rice
    assert n.to_grams(2, 0.5, "cups") == 92.5
    assert n.to_grams(1, 1, "medium") == 110        # medium onion (override)
    assert n.to_grams(1, 2, "cup") == 320           # "cup, chopped" portion
    assert n.to_grams(3, 4, "cloves") == 12         # garlic override
    assert n.to_grams(1, 2, "lb") == pytest.approx(907.184)
    assert n.to_grams(1, 3, "oz") == pytest.approx(85.0485)


def test_volume_scaled_from_other_volume_portion(fdc_db):
    # rice only lists a cup; a tablespoon is 1/16 of it
    assert n.to_grams(2, 1, "tbsp") == pytest.approx(185 / 16, rel=0.01)
    # brown rice lists 0.5 cup = 95 g
    assert n.to_grams(5, 1, "cup") == 190


def test_user_override_wins(fdc_db, mealprep_home):
    (mealprep_home / "unit_overrides.yaml").write_text("onions, raw:\n  medium: 120\n")
    assert n.to_grams(1, 1, "medium") == 120


def test_unknown_unit_raises(fdc_db):
    with pytest.raises(n.UnitError):
        n.to_grams(4, 1, "bunch")


def test_search_ranks_by_words(fdc_db):
    assert n.search("brown rice")[0][0] == 5
    assert n.search("onion")[0][0] == 1
    assert n.search("zzz") == []


def test_missing_db_message(mealprep_home):
    with pytest.raises(FileNotFoundError, match="fdc-load"):
        n.nutrients(1)


# ---- curated aliases (VONS-65antg)

def test_alias_key_ignores_order_plural_accents_and_fillers():
    k = n.alias_key
    assert k("Fresh Jalapeños, chopped") == k("jalapeno")
    assert k("boneless skinless chicken thighs") == k("chicken thigh raw")
    assert k("crushed tomatoes") == k("tomato crushed")
    assert k("brown rice") != k("rice")


def test_shipped_aliases_are_well_formed():
    import yaml
    from pathlib import Path
    raw = yaml.safe_load((Path(n.__file__).parent / "data" / "fdc_aliases.yaml").read_text())
    assert len(raw) > 150 and all(isinstance(v, str) and v for v in raw.values())
    by_key = {}
    for name, desc in raw.items():
        assert by_key.setdefault(n.alias_key(name), desc) == desc, f"alias {name!r} collides with a different mapping"


def test_alias_resolves_by_description_and_user_file_wins(fdc_db, mealprep_home):
    assert n.alias_fdc("rice", aliases={n.alias_key("rice"): "Rice, white, long-grain, regular, raw, enriched"}) == \
        (2, "Rice, white, long-grain, regular, raw, enriched")
    assert n.alias_fdc("rice", aliases={n.alias_key("rice"): "Not in this DB"}) is None
    (mealprep_home / "fdc_aliases.yaml").write_text("onion: Garlic, raw\n")
    assert n.alias_fdc("Onions")[0] == 3                      # user alias beats nothing; shipped has no match in the fixture db
    assert n.alias_fdc("unknown thing") is None


def test_count_unit_uses_whole_item_portion(fdc_db):
    import sqlite3
    con = sqlite3.connect(fdc_db)
    con.executemany("INSERT INTO portion VALUES (4, ?, 1, ?, ?)", [
        (1, "cup, chopped", 140.0), (2, 'fruit (2" dia)', 67.0), (3, "slice", 9.0)])
    con.commit()
    assert n.to_grams(4, 2, "each") == 134.0 and n.to_grams(4, 1, "whole") == 67.0
    con.execute("INSERT INTO portion VALUES (4, 4, 1, 'medium (3\" dia)', 90)")
    con.commit()
    assert n.to_grams(4, 1, "each") == 90.0                   # a "medium" portion wins


def test_plural_unit_and_plural_override(fdc_db):
    assert n.to_grams(3, 2, "cloves") == 6                    # "cloves" label in the override file
    assert n.to_grams(1, 2, "mediums") == 220
