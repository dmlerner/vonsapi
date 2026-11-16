import pytest
import yaml

from mealprep import cli, config, paths


def write(text):
    p = paths.config_yaml()
    paths.ensure(p).write_text(text)
    return p


def test_defaults_written_when_missing():
    p = paths.config_yaml()
    assert not p.exists()
    cfg = config.load_config()
    assert p.exists() and p.read_text() == config.TEMPLATE
    assert cfg.recipes == 1
    (alex,) = cfg.eaters
    assert alex.name == "Alex"
    assert alex.servings_per_week == 4
    t = alex.targets
    assert t.kcal == 600
    assert t.kcal_tol == 0.05
    assert (t.protein_min, t.protein_aim) == (45, 50)
    assert (t.net_carbs_max, t.fiber_min, t.added_sugar_max) == (35, 8, 6)
    assert (t.sat_fat_max, t.veg_min_g) == (10, 150)


def test_existing_file_is_not_overwritten():
    p = write("recipes: 2\neaters:\n  - {name: Ann}\n")
    cfg = config.load_config()
    assert cfg.recipes == 2
    assert cfg.eater("Ann").targets.kcal == 600
    assert p.read_text().startswith("recipes: 2")


def test_second_eater_scales_by_kcal():
    cfg = config.parse_config({"eaters": [{"name": "A"}, {"name": "B", "kcal": 450}]})
    a, b = cfg.eater("A").targets, cfg.eater("B").targets
    assert b.kcal == 450
    assert b.kcal_tol == a.kcal_tol
    assert b.protein_min == pytest.approx(45 * 0.75)
    assert b.protein_aim == pytest.approx(50 * 0.75)
    assert b.net_carbs_max == pytest.approx(35 * 0.75)
    assert b.fiber_min == pytest.approx(8 * 0.75)
    assert b.added_sugar_max == pytest.approx(6 * 0.75)
    assert b.sat_fat_max == pytest.approx(10 * 0.75)
    assert b.veg_min_g == pytest.approx(150 * 0.75)


def test_eater_overrides_are_absolute_and_not_scaled():
    cfg = config.parse_config({"eaters": [
        {"name": "B", "kcal": 300, "protein_min": 40, "protein_aim": 44, "kcal_tol": 0.1}]})
    t = cfg.eater("B").targets
    assert t.protein_min == 40
    assert t.kcal_tol == 0.1
    assert t.protein_aim == 44


def test_top_level_targets_are_reference_values_that_scale():
    cfg = config.parse_config({
        "targets": {"net_carbs_max": 30},
        "eaters": [{"name": "A"}, {"name": "B", "kcal": 300}]})
    assert cfg.eater("A").targets.net_carbs_max == 30
    assert cfg.eater("B").targets.net_carbs_max == pytest.approx(15)


def test_kcal_range():
    t = config.parse_config({"eaters": [{"name": "A"}]}).eater("A").targets
    assert t.kcal_range() == pytest.approx((570, 630))


def test_template_parses_to_defaults():
    cfg = config.parse_config(yaml.safe_load(config.TEMPLATE))
    assert cfg.eater("Alex").targets.protein_min == 45


@pytest.mark.parametrize("data, message", [
    ({"recipes": 3, "eaters": [{"name": "A"}]}, "recipes must be 1 or 2"),
    ({"eaters": []}, "non-empty list"),
    ({"eaters": [{"name": "A", "colour": "red"}]}, "unknown key"),
    ({"eaters": [{"name": "A"}], "bogus": 1}, "unknown key"),
    ({"eaters": [{"name": "A"}, {"name": "A"}]}, "duplicate"),
    ({"eaters": [{"name": ""}]}, "name"),
    ({"eaters": [{"name": "A", "kcal": True}]}, "kcal must be a number"),
    ({"eaters": [{"name": "A", "kcal": 0}]}, "kcal must be > 0"),
    ({"eaters": [{"name": "A", "servings_per_week": 0}]}, "servings_per_week"),
    ({"eaters": [{"name": "A", "protein_min": 50, "protein_aim": 40}]}, "below protein_min"),
    ({"eaters": [{"name": "A", "kcal_tol": 1}]}, "kcal_tol"),
    ({"targets": {"kcal": 500}, "eaters": [{"name": "A"}]}, "unknown key"),
    (["not", "a", "mapping"], "mapping"),
])
def test_validation_errors(data, message):
    with pytest.raises(config.ConfigError, match=message):
        config.parse_config(data)


def test_bad_yaml_is_a_config_error():
    write("eaters: [\n")
    with pytest.raises(config.ConfigError):
        config.load_config()


def test_cli_config_prints_targets(capsys):
    assert cli.main(["config"]) == 0
    out = capsys.readouterr().out
    assert "Alex: 4 servings/week" in out
    assert "protein" in out and "aim 50 g" in out
    assert paths.config_yaml().exists()


def test_cli_config_reports_bad_file(capsys):
    write("recipes: 5\neaters: [{name: A}]\n")
    assert cli.main(["config"]) == 2
    assert "recipes must be 1 or 2" in capsys.readouterr().err


def test_equipment_default_and_normalized():
    base = {"eaters": [{"name": "D"}]}
    assert config.parse_config(base).equipment == config.DEFAULT_EQUIPMENT
    c = config.parse_config({**base, "equipment": ["Oven", "Instant Pot", "sous-vide", "big skillet", "Weber"]})
    assert c.equipment == ("oven", "instant_pot", "sous_vide", "stovetop", "grill")
    with pytest.raises(config.ConfigError):
        config.parse_config({**base, "equipment": "oven"})


def test_missing_equipment_ignores_untracked_cookware():
    assert config.missing_equipment({"grill": 450, "big pot": 1, "blender": 1}, ["oven", "stovetop"]) == ["grill"]
    assert config.missing_equipment({"big skillet": 1, "oven": 425}, ["oven", "stovetop"]) == []
