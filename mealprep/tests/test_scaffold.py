import sys

from mealprep import cli, paths


def test_paths_follow_mealprep_home(mealprep_home):
    assert paths.home() == mealprep_home
    assert paths.fdc_db() == mealprep_home / "fdc.sqlite"
    assert paths.recipes_dir().name == "recipes"


def test_vons_importable():
    import mealprep  # noqa: F401
    import vons.client  # noqa: F401


def test_cli_discovers_register_modules():
    names = {m.__name__ for m in cli.discover()}
    assert "mealprep.nutrition" in names
    assert "mealprep.cli" not in names


def test_cli_dispatch(capsys, fdc_db):
    assert cli.main(["fdc-show", "1"]) == 0
    assert "Onions, raw" in capsys.readouterr().out
    assert cli.main([]) == 0
