"""Shared fixtures. Every test runs with MEALPREP_HOME pointing at a tmp dir, so nothing ever
touches ~/.config/mealprep, and nothing here touches the network or the live Vons cart."""
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def mealprep_home(tmp_path, monkeypatch):
    home = tmp_path / "mealprep_home"
    home.mkdir()
    monkeypatch.setenv("MEALPREP_HOME", str(home))
    monkeypatch.setenv("MEALPREP_OFFLINE", "1")        # no live Vons product searches from evaluate
    return home


@pytest.fixture
def fdc_db(mealprep_home):
    """A tiny fdc.sqlite built from tests/fixtures/fdc/*.csv (the real loader); returns its path."""
    from mealprep import nutrition, paths
    nutrition.load([FIXTURES / "fdc"], paths.fdc_db())
    return paths.fdc_db()


@pytest.fixture(autouse=True)
def no_live_order_history(monkeypatch):
    """`mealprep orders sync` would hit Gmail/Vons; tests inject orders_fn or get an empty history."""
    from mealprep import orders
    monkeypatch.setattr(orders, "_history_orders", lambda log_fn=print: [])
