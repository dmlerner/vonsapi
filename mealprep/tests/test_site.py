"""site.py: data for the phone page, amount rendering, portion data, self-contained HTML."""
import json
import re

import pytest

from mealprep import paths, plan, recipe, site, techniques

NUT = {"kcal": 100, "protein_g": 10, "carbs_g": 10, "fiber_g": 1}


def make_recipe(name, steps):
    C = recipe.Component
    return recipe.Recipe(
        name=name, servings_basis=4,
        components=(C("beef", "protein", 908.0, qty="2 lb", scalable=True), C("rice", "carb", 80.0, qty="1/3 cup", scalable=True),
                    C("soy sauce", "sauce", 60.0, qty="1/4 cup")),
        steps=tuple(recipe.Step(s["id"], s["do"], s["minutes"], s["hands_on"], tuple(s.get("after", ())), s.get("uses", {}))
                    for s in steps))


STEPS_A = [
    {"id": "rice", "do": "Start {rice} in the cooker", "minutes": 45, "hands_on": 2},
    {"id": "beef", "do": "Brown {beef} and add {soy sauce}", "minutes": 10, "hands_on": 10, "uses": {"big skillet": 1}},
    {"id": "pack", "do": "Portion by weight into containers", "minutes": 10, "hands_on": 10, "after": ["rice", "beef"]},
]
STEPS_B = [{"id": "roast", "do": "Roast {beef}", "minutes": 30, "hands_on": 3, "uses": {"oven": 425}}]


def make_plan(freeze=False):
    a, b = make_recipe("bowls", STEPS_A), make_recipe("roast", STEPS_B)
    ps = {"Alex": plan.PersonServing("Alex", 4, 430.0, 0.12, {"kcal": 600}),
          "Guest": plan.PersonServing("Guest", 4, 360.0, 0.10, {"kcal": 500})}
    prs = tuple(plan.PlannedRecipe(r.name, 4, False, {"Alex": 4, "Guest": 4},
                                   {"beef": 900.0, "rice": 160.0, "soy sauce": 120.0}, 1.0, 0.0, 10.0, {},
                                   tuple(ps.values())) for r in (a, b))
    slots = (plan.Slot(1, "2026-11-02", "Alex", "roast", 1, freeze), plan.Slot(1, "2026-11-02", "Guest", "bowls", 1))
    shop = (plan.ShopItem("beef", "beef", "packaged", 900, 907, 0, (), 8.0),)
    return plan.Plan("2026-11-01", "2026-11-01", prs, slots, shop, ("olive oil",)), [a, b]


def test_placeholders_become_scaled_amounts():
    p, rs = make_plan()
    d = site.build_data(p, rs)
    text = " ".join(s["text"] for s in d["steps"])
    assert "Start 2/3 cup rice" in text           # 160 g where the recipe has 80 g (1/3 cup)
    assert "lb (900 g) beef" in text
    assert "1/2 cup soy sauce" in text            # 120 g where the recipe has 60 g (1/4 cup)
    assert "{" not in text


def test_volume_unit_is_scaled_by_grams():
    c = recipe.Component("rice", "carb", 100.0, qty="1/3 cup")
    assert site.amount(c, 200.0) == "2/3 cup"
    c2 = recipe.Component("beef", "protein", 908.0, qty="2 lb")
    assert site.amount(c2, 454.0) == "450 g"
    assert site.amount(c2, 1000.0) == "2 1/4 lb (1000 g)"


def test_amounts_are_not_gratuitously_precise():
    spoon = recipe.Component("lime juice", "sauce", 30.0, qty="2 tbsp")
    assert site.amount(spoon, 29.55) == "2 tbsp"              # not "1.9 tbsp"
    assert site.amount(spoon, 20.0) == "1 1/3 tbsp"
    clove = recipe.Component("garlic", "sauce", 12.0, qty="4 clove")
    assert site.amount(clove, 11.5) == "4 clove"
    assert site.amount(clove, 4.0) == "1 1/2 clove"           # counts only to halves
    assert site.amount(clove, 1.0) == "1/2 clove"
    turkey = recipe.Component("ground turkey", "protein", 794.0, qty="1.75 lb")
    assert site.amount(turkey, 761.64) == "750 g"
    assert site.amount(recipe.Component("red bell pepper", "veg", 700.0, qty="700"), 671.65) == "675 g"
    assert [site.kitchen_g(g) for g in (4.03, 15.35, 105.5, 435.2, 671.6)] == [4, 15, 110, 425, 675]


def test_getout_marks_store_items_and_equipment_and_timers():
    p, rs = make_plan()
    d = site.build_data(p, rs)
    items = {i["food"]: i for g in d["getout"] for i in g["items"]}
    assert items["beef"]["shop"] and not items["rice"]["shop"]
    assert "big skillet" in d["equipment"] and "oven 425 °F" in d["equipment"]
    rice = next(s for s in d["steps"] if s["id"] == "bowls:rice")
    assert rice["timers"][0]["minutes"] == 43
    assert [s["start"] for s in d["steps"]] == sorted(s["start"] for s in d["steps"])
    assert d["staples"] == ["olive oil"]


def test_pack_step_has_portion_split_inputs():
    p, rs = make_plan()
    d = site.build_data(p, rs)
    packs = [s for s in d["steps"] if s["portion"]]
    assert [s["id"] for s in packs] == ["bowls:pack"]
    assert {x["eater"]: x["share"] for x in packs[0]["portion"]["people"]} == {"Alex": 0.12, "Guest": 0.10}
    assert packs[0]["portion"]["sauce"] == ["soy sauce"]


def test_eating_order_and_freeze_flag():
    p, rs = make_plan(freeze=True)
    d = site.build_data(p, rs)
    assert d["eating"][0]["weekday"] == "Mon" and d["eating"][0]["freeze"]


def test_extension_slots_exist_and_every_step_has_details_key():
    p, rs = make_plan()
    html = site.render(p, rs)
    d = site.build_data(p, rs)
    assert all("details" in s for s in d["steps"]) and "banner" in d
    for slot in ('id="banner"', 'id="after-cook"', 'id="howbody"'):
        assert slot in html


def test_page_is_self_contained_and_data_roundtrips():
    p, rs = make_plan()
    html = site.render(p, rs)
    assert not re.search(r'(src|href)=["\']https?:', html) and "http://" not in html and "https://" not in html
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    assert json.loads(m.group(1))["week"] == "2026-11-01"
    assert "__DATA__" not in html


def test_script_closing_tag_in_data_is_escaped():
    p, rs = make_plan()
    rs[0] = make_recipe("bowls", [{"id": "x", "do": "Mix </script> well", "minutes": 1, "hands_on": 1}])
    p2 = plan.Plan(p.week, p.cook_date, (p.recipes[0],), p.eating, p.shopping)
    html = site.render(p2, [rs[0]])
    assert html.count("</script>") == 2          # the data block and the code block only


def test_write_site_writes_week_and_index(mealprep_home):
    p, rs = make_plan()
    out = site.write_site(p, rs)
    assert out == paths.site_dir() / "2026-11-01.html" and out.read_text() == (paths.site_dir() / "index.html").read_text()


def test_technique_steps_get_details_and_banner():
    p, rs = make_plan()
    rs[0] = recipe.Recipe(name=rs[0].name, servings_basis=4, components=rs[0].components,
                          steps=(recipe.Step("rice", "Start {rice} in the cooker", 45, 2, technique="cook-grains"),
                                 recipe.Step("beef", "Brown {beef}", 10, 10, technique="sear"),
                                 recipe.Step("pack", "Portion by weight into containers", 10, 10, ("rice", "beef"))))
    d = site.build_data(p, rs)
    by = {s["id"]: s for s in d["steps"]}
    assert "Why it works" in by["bowls:beef"]["details"] and by["bowls:beef"]["practicing"]
    assert not by["bowls:rice"]["practicing"] and by["bowls:rice"]["details"]    # level 1: details, no banner
    assert by["bowls:pack"]["details"] == "" and "Searing" in d["banner"] and "Cooking grains" not in d["banner"]
    assert "Cooking grains" in site.build_data(p, rs, practicing=["all"])["banner"]
    with pytest.raises(techniques.TechniqueError):
        site.build_data(p, rs, practicing=["bogus"])


def test_default_banner_drops_techniques_already_practiced():
    from mealprep import db
    p, rs = make_plan()
    rs[0] = recipe.Recipe(name=rs[0].name, servings_basis=4, components=rs[0].components,
                          steps=(recipe.Step("beef", "Brown {beef}", 10, 10, technique="sear"),
                                 recipe.Step("pack", "Portion by weight into containers", 10, 10, ("beef",))))
    assert "Searing" in site.build_data(p, rs)["banner"]
    for wk in ("2026-09-06", "2026-09-13", "2026-09-20"):
        db.record_cooked(wk, ["bowls"], techniques=["sear"])
    assert site.build_data(p, rs)["banner"] == ""
