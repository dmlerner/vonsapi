import datetime as dt

import pytest

from mealprep import cli, pantry, paths


def test_parse_mass():
    assert pantry.parse_mass("2 lb") == pytest.approx(907.184, abs=0.2)
    assert pantry.parse_mass("500g") == 500
    assert pantry.parse_mass("1 1/2 kg") == 1500
    assert pantry.parse_mass("8 oz") == pytest.approx(226.8, abs=0.1)
    assert pantry.parse_mass(250) == 250
    with pytest.raises(ValueError):
        pantry.parse_mass("2 cups")


def test_missing_file_is_empty():
    assert pantry.load() == {"staples": pantry.default_staples(), "stock": []}
    assert pantry.in_stock("rice") == 0


def test_staples_case_insensitive():
    pantry.set_staple("Soy  Sauce", "low")
    pantry.set_staple("olive oil", "ok")
    assert pantry.staple_status("SOY SAUCE") == "low"
    pantry.set_staple("cumin", "out")
    assert pantry.needed_staples() == ["cumin", "soy sauce"]
    with pytest.raises(ValueError):
        pantry.set_staple("x", "plenty")


def test_stock_add_merge_subtract():
    pantry.add_stock("Chicken Thighs", "2 lb", "freezer", dt.date(2026, 10, 20))
    pantry.add_stock("chicken thighs", "1 lb", "freezer")
    pantry.add_stock("chicken thighs", "100 g", "fridge", dt.date(2026, 10, 25))
    assert pantry.in_stock("CHICKEN THIGHS") == pytest.approx(3 * 453.592 + 100, abs=0.2)
    assert len(pantry.load()["stock"]) == 2
    assert pantry.subtract("chicken thighs", "1 kg") == 0
    assert pantry.in_stock("chicken thighs") == pytest.approx(3 * 453.592 + 100 - 1000, abs=0.2)
    short = pantry.subtract("chicken thighs", "1 kg")
    assert short == pytest.approx(1000 - (3 * 453.592 + 100 - 1000), abs=0.2)
    assert pantry.in_stock("chicken thighs") == 0
    assert pantry.load()["stock"] == []


def test_persists_grams_in_yaml():
    pantry.add_stock("rice", "1 lb")
    assert "grams: 453.6" in paths.pantry_yaml().read_text()


def test_cli(capsys):
    assert cli.main(["pantry", "low", "Soy", "Sauce"]) == 0
    assert pantry.staple_status("soy sauce") == "low"
    assert cli.main(["pantry", "out", "cumin"]) == 0
    assert cli.main(["pantry", "ok", "cumin"]) == 0
    assert pantry.staple_status("cumin") == "ok"
    capsys.readouterr()
    assert cli.main(["pantry"]) == 0
    assert "soy sauce: low" in capsys.readouterr().out
    assert cli.main(["pantry", "low"]) == 2
