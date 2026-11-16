"""printout.py: printable recipe cards (HTML side; the PDF step needs a browser and isn't run here)."""
from mealprep import printout, recipe

from test_site import make_plan


def test_card_has_scaled_amounts_and_steps():
    p, recipes = make_plan()
    out = printout.render_html(p, recipes)
    assert out.count('class="recipe"') == 2
    assert "<h1>bowls</h1>" in out and "<h1>roast</h1>" in out
    assert "2/3 cup" in out                        # 1/3 cup rice doubled by the plan's grams
    assert "Start <b>rice</b> in the cooker" in out    # amount sits in the step's ingredient column
    assert "<b>2/3 cup</b> rice" in out
    assert "8 servings" in out
    assert "600 kcal" in out


def test_ingredients_ordered_by_category():
    p, recipes = make_plan()
    rows, amounts = printout._ingredients(p.recipes[0], recipes[0])
    assert [r[0] for r in rows] == ["protein", "carb", "sauce"]
    assert set(amounts) == {"beef", "rice", "soy sauce"}


def test_step_uses_split_shares():
    from mealprep import recipe
    from types import SimpleNamespace as NS
    oil = NS(food="peanut oil", qty="2 tbsp", grams=27.0)
    soy = NS(food="soy sauce", qty="4 tbsp", grams=64.0)
    comps = {"peanut oil": (oil, 27.0), "soy sauce": (soy, 64.0)}
    steps = [recipe.Step("a", "Toss with a quarter of the {soy sauce}"),
             recipe.Step("b", "Heat half the {peanut oil}"),
             recipe.Step("c", "Add the rest of the {peanut oil} and the rest of the {soy sauce}"),
             recipe.Step("d", "More {peanut oil}")]
    assert printout.step_uses(steps, comps) == [[("1 tbsp", "soy sauce")], [("1 tbsp", "peanut oil")],
                                                [("rest: 1 tbsp", "peanut oil"), ("rest: 3 tbsp", "soy sauce")], []]


def test_label_drops_raw():
    assert printout.label("celery raw") == "celery"



def test_oven_temp_shown_unless_in_text():
    roast = recipe.Step("r", "Roast until charred", uses={"oven": 450})
    stated = recipe.Step("s", "Roast at 425 F", uses={"oven": 425})
    assert "450" in printout._oven_note(roast)
    assert printout._oven_note(stated) == ""
    assert printout._oven_note(recipe.Step("p", "Pack")) == ""
