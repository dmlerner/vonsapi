import json
import math
from pathlib import Path

import pytest

from mealprep import foods, paths

FIX = Path(__file__).parent / "fixtures" / "vons"


def fake_search(mapping):
    """search_fn that answers from recorded fixtures; never touches the network."""
    def fn(q):
        return json.loads((FIX / mapping).read_text())
    return fn


def cands(name, fixture):
    return foods.candidates(name, search_fn=fake_search(fixture))


def test_ground_beef_ranked_by_lb_price_in_stock_only():
    cs = cands("ground beef lean", "ground_beef_93_lean.json")
    assert [c.bpn for c in cs] == ["960026094", "970107536", "188100025", "960098621", "960136634"]
    assert all(c.in_stock for c in cs)
    assert all(90 <= c.lean_pct <= 96 for c in cs)
    prices = [c.price_per_lb for c in cs]
    assert prices == sorted(prices)
    assert not any("Wagyu" in c.name or "Pub Burger" in c.name for c in cs)


def test_oz_priced_pack_normalized_to_lb():
    c = next(c for c in cands("ground beef lean", "ground_beef_93_lean.json") if c.bpn == "960098621")
    assert c.pack_g == pytest.approx(453.6, rel=1e-3)           # "- 16 oz"
    assert c.price_per_lb == pytest.approx(11.99, abs=0.01)


def test_prepacked_by_weight_uses_per_lb_price_and_sale():
    c = next(c for c in cands("ground beef lean", "ground_beef_93_lean.json") if c.bpn == "960136634")
    assert c.sell_by_weight == "P"
    assert c.price_per_lb == 11.99
    assert c.pack_g == pytest.approx(1.35 * foods.G_PER_LB, rel=1e-3)


def test_fdc_follows_lean_pct():
    cs = {c.bpn: c for c in cands("ground beef lean", "ground_beef_93_lean.json")}
    assert cs["960098621"].fdc_id == 173110       # 93% lean
    assert cs["970107536"].fdc_id == 174030       # 90% lean
    assert cs["960136634"].fdc_id == 171790       # 96% lean


def test_alias_lookup_is_case_insensitive():
    assert foods.lookup("93% Lean Ground Beef")[0] == "ground beef lean"
    with pytest.raises(foods.FoodsError, match="no food"):
        foods.lookup("unobtanium")


def test_loose_produce_is_ordered_in_units():
    cs = cands("broccoli", "broccoli.json")
    crown = cs[0]
    assert crown.sell_by_weight == "W" and crown.bpn == "184290007"
    assert crown.average_g == pytest.approx(0.75 * foods.G_PER_LB, rel=1e-3)
    assert crown.price_per_lb == 2.99
    assert crown.units_needed(2 * foods.G_PER_LB) == math.ceil(2 / 0.75)
    assert all("Frozen" not in c.shelf for c in cs)


def test_fixed_bag_gets_size_from_name():
    cs = cands("carrots", "carrots.json")
    bag = next(c for c in cs if c.bpn == "184320033")
    assert bag.pack_g == pytest.approx(2 * foods.G_PER_LB, rel=1e-3)
    assert bag.price_per_lb == pytest.approx(0.995, abs=0.01)
    assert bag.units_needed(3 * foods.G_PER_LB) == 2


def test_chicken_thighs_skip_wrong_cuts_and_out_of_stock():
    cs = cands("chicken thighs", "chicken_thighs.json")
    names = " ".join(c.name for c in cs)
    assert "Breast" not in names and "Tandoori" not in names and "Fried" not in names
    assert all(c.in_stock for c in cs)
    assert cs[0].price_per_lb <= cs[-1].price_per_lb
    assert not any(c.bpn == "960131631" for c in cs)     # unlabelled Foster Farms thighs are not boneless skinless


def test_canned_beans_and_rice_filter_sauces_and_pouches():
    bb = cands("canned black beans", "canned_black_beans.json")
    assert bb and all("Sauce" not in c.name and "Refried" not in c.name for c in bb)
    rice = cands("brown rice", "brown_rice.json")
    assert rice and all("Pouch" not in c.name and "Ready" not in c.name for c in rice)
    assert rice[0].bpn == "960005345"                         # 32 oz Signature SELECT, ~$1.30/lb


def test_every_shipped_food_finds_candidates_in_its_fixture():
    fixture = {"red onion": "red_onion", "red bell pepper": "bell_pepper", "zucchini": "zucchini",
               "brussels sprouts": "brussels_sprouts", "sweet potato": "sweet_potato",
               "crushed tomatoes": "crushed_tomatoes", "canned kidney beans": "kidney_beans"}
    for name, fx in fixture.items():
        assert cands(name, fx + ".json"), name


def test_pinned_keeps_rank_and_reports_stock(mealprep_home):
    mealprep_home.joinpath("foods.json").write_text(json.dumps(
        {"thighs pinned": {"pinned": ["970020999", "960139991"], "query": "chicken thighs", "fdc": 2646171}}))
    cs = foods.candidates("thighs pinned", search_fn=fake_search("chicken_thighs.json"))
    assert [c.bpn for c in cs] == ["970020999", "960139991"]
    assert cs[0].price_per_lb == 9.99 and cs[0].fdc_id == 2646171


def test_pinned_missing_is_an_error():
    spec = {"x": {"pinned": ["1"], "query": "q"}}
    with pytest.raises(foods.FoodsError, match="pinned"):
        foods.candidates("x", search_fn=fake_search("broccoli.json"), foods=spec)


def test_user_file_overrides_shipped(mealprep_home):
    paths.foods_json().write_text(json.dumps({"broccoli": {"query": ["x"], "unit": "lb"}}))
    assert foods.load_foods()["broccoli"] == {"query": ["x"], "unit": "lb"}
    assert "zucchini" in foods.load_foods()


def test_cli_lists_and_registers(capsys):
    import argparse
    ap = argparse.ArgumentParser()
    foods.register(ap.add_subparsers())
    args = ap.parse_args(["foods"])
    assert args.func(args) == 0
    assert "ground beef lean" in capsys.readouterr().out


# ---- coverage of the recipe library (VONS-wb648z) ---------------------------------------------

def test_eggs_priced_by_count_count_g():
    cs = cands("eggs", "eggs.json")
    assert cs and all("Egg" in c.name or "egg" in c.name for c in cs)
    big = next(c for c in cs if "60 Count" in c.name)
    assert big.pack_g == pytest.approx(3000)
    assert big.price_per_lb == pytest.approx(11.99 / (3000 / foods.G_PER_LB), abs=0.01)
    assert not any("Liquid" in c.name for c in cs)


def test_bunch_without_weight_uses_each_g():
    cs = cands("cilantro", "cilantro.json")
    assert [c.bpn for c in cs][0] == "184410069"                # "Cilantro - 1 Bunch"
    org = next(c for c in cs if c.bpn == "184710053")          # "Organic Cilantro - 1 Bunch", no weight
    assert org.pack_g == pytest.approx(50)
    assert not any("Gourmet" in c.name for c in cs)


def test_fluid_ounces_count_as_ounces():
    cs = cands("coconut milk canned", "coconut_milk.json")
    thai = next(c for c in cs if c.bpn == "127052130")           # "13.66 Fl. Oz."
    assert thai.pack_g == pytest.approx(13.66 * foods.G_PER_OZ)
    assert not any("Light" in c.name or "Cream" in c.name for c in cs)


def test_feta_is_pinned_and_ignores_price():
    cs = cands("feta", "feta_cheese.json")                       # alias
    assert [c.bpn for c in cs] == ["137650445", "970518046"]


def test_every_recipe_food_is_mapped_or_a_staple():
    """`mealprep foods --missing` must stay empty for the checked-in recipes."""
    import yaml
    from mealprep import pantry
    f, st = foods.load_foods(), pantry.load()["staples"]
    missing = {}
    for p in paths.recipes_dir().glob("*.y*ml"):
        for cat in (yaml.safe_load(p.read_text()).get("components") or {}).values():
            for c in cat:
                if foods.is_staple(c["food"], st):
                    continue
                try:
                    foods.lookup(c["food"], f)
                except foods.FoodsError:
                    missing.setdefault(c["food"], []).append(p.stem)
    assert not missing


def test_missing_foods_lists_unmapped_and_skips_staples():
    from types import SimpleNamespace as NS
    r = NS(name="R", components=[NS(food="Cumin"), NS(food="dragonfruit"), NS(food="whole eggs")])
    assert foods.missing_foods([r]) == {"dragonfruit": ["R"]}


def test_default_staples_shipped_and_user_overrides():
    from mealprep import pantry
    assert pantry.load()["staples"]["cumin"] == "ok"
    pantry.set_staple("cumin", "low")
    assert pantry.load()["staples"]["cumin"] == "low"
    assert "cumin" in pantry.needed_staples()
    pantry.set_staple("cumin", "ok")
    assert "cumin" not in (pantry.paths.pantry_yaml().read_text() if pantry.paths.pantry_yaml().exists() else "")


def _doc(pid, name, price=5.0, sbw="I"):
    return {"pid": pid, "name": name, "price": price, "basePrice": price, "sellByWeight": sbw,
            "shelfName": "Chicken", "status": "active", "inventoryAvailable": 1,
            "channelInventory": {"delivery": 1}, "channelEligibility": {"delivery": True}}


def test_boneless_skinless_spec_rejects_unlabelled_and_bone_in_thighs():
    docs = [_doc("1", "Foster Farms Free Range Chicken Thighs - Lb"),
            _doc("2", "Chicken Thighs Bone-In Skin-On - 3 Lb"),
            _doc("3", "Chicken Thigh Boneless Only - 2 Lb"),
            _doc("4", "Chicken Thighs Boneless Skinless Hand Trimmed - 2 Lb")]
    cs = foods.candidates("boneless skinless chicken thighs", search_fn=lambda q: docs)
    assert [c.bpn for c in cs] == ["4"]


def test_meat_specs_exclude_bone_in():
    spec_foods = foods.load_foods()
    for key in ["chicken thighs", "pork shoulder boneless", "beef chuck roast boneless", "pork tenderloin"]:
        assert "bone-in" in spec_foods[key]["exclude"], key


def test_cheapest_for_compares_whole_pack_cost_not_per_lb():
    big = foods.normalize({**_doc("big", "Brown Rice - 32 Oz", 2.59)})
    small = foods.normalize({**_doc("small", "Brown Rice - 16 Oz", 1.69)})
    assert big.price_per_lb < small.price_per_lb           # per-lb ranking prefers the big bag...
    c, n, cost = foods.cheapest_for([big, small], 86)      # ...but 86 g only needs one small bag
    assert (c.bpn, n, cost) == ("small", 1, 1.69)
    assert foods.cheapest_for([big, small], 600)[0].bpn == "big"


def test_ground_turkey_only_accepts_mapped_lean_pct():
    cs = cands("ground turkey", "ground_turkey.json")
    assert [(c.lean_pct, c.fdc_id) for c in cs] == [(93, 172850)]


def test_spec_never_accepts_variant_without_fdc_mapping():
    """Every spec that accepts by lean_pct must give each accepted value its own FDC id."""
    doc = json.loads((FIX / "ground_beef_93_lean.json").read_text())[0]
    checked = 0
    for key, spec in foods.load_foods().items():
        lo_hi = spec.get("accept", {}).get("lean_pct")
        if not lo_hi:
            continue
        f = spec.get("fdc")
        assert isinstance(f, dict) and f.get("lean_pct"), f"{key}: accept.lean_pct needs fdc.lean_pct"
        shelf = (spec.get("shelf") or [doc.get("shelfName", "")])[0]
        word = (spec.get("require_any") or [""])[0]
        for pct in range(0, 101):
            d = dict(doc, name=f"{word} {pct}% lean", shelfName=shelf)
            if foods.accepts(d, spec):
                assert str(pct) in f["lean_pct"], f"{key} accepts {pct}% lean with no fdc mapping"
                assert foods.normalize(d, spec).fdc_id == f["lean_pct"][str(pct)]
                checked += 1
    assert checked >= 6


def test_ensure_mapped_staples_word_order_and_spec(monkeypatch):
    class C:
        def __init__(self, food, fdc=None):
            self.food, self.fdc = food, fdc
    assert foods.ensure_mapped([C("thyme dried")], foods={}, staples={"dried thyme": {}}) == []
    assert foods.ensure_mapped([C("zorblax")], foods={}, staples={}) == ["zorblax"]       # offline: stays unmapped
    spec = foods.spec_for("kidney beans canned drained", 174285)
    assert spec["query"] == ["kidney beans"] and spec["require_all"] == ["kidney", "bean"] and spec["fdc"] == 174285


def _mkdoc(name, price=3.0, pid="1"):
    return {"pid": pid, "name": name, "price": price, "basePrice": price, "sellByWeight": "I",
            "inventoryAvailable": "1", "channelInventory": {"delivery": 1}, "status": "active"}


def test_spec_for_does_not_exclude_words_in_the_food_name():
    assert "sauce" not in foods.spec_for("fish sauce", 1)["exclude"]
    assert "sauce" in foods.spec_for("chicken", 1)["exclude"]
    assert "cooked" not in foods.spec_for("cooked rice", 1)["exclude"]


def test_name_grams_liquids():
    assert foods._name_grams("Josh Cellars Cabernet Sauvignon - 750 Ml") == 750
    assert foods._name_grams("Olive Oil - 1 L") == 1000
    assert round(foods._name_grams("Fish Sauce - 6.76 Fl. Oz.")) == 192


def test_auto_map_relaxes_one_descriptor_for_long_names(fdc_db):
    docs = [_mkdoc("Signature SELECT Enriched Long Grain Rice - 5 Lb")]
    spec = foods.auto_map("white rice long", 169756, lambda q: docs, save=False)
    assert spec and "white" not in spec["require_all"] and "rice" in spec["require_all"]
    # two-word names stay strict
    assert foods.auto_map("brown rice", 1, lambda q: docs, save=False) is None
    # nothing matches even when relaxed
    assert foods.auto_map("white rice long", 1, lambda q: [_mkdoc("Cabernet Wine - 750 Ml")], save=False) is None


def test_spec_for_prefers_fresh_whole_produce():
    ex = foods.spec_for("red sweet pepper raw", 1)["exclude"]
    assert "frozen" in ex and "diced" in ex and "florets" in ex
    assert "frozen" not in foods.spec_for("peas frozen", 1)["exclude"]
    assert "diced" not in foods.spec_for("tomatoes diced canned", 1)["exclude"]


def test_spec_for_translates_recipe_site_names():
    assert foods.spec_for("scallions", 1)["query"] == ["green onions"]
    assert foods.spec_for("egg whole raw", 1)["query"] == ["eggs"]
    assert foods.spec_for("red capsicum", 1)["query"] == ["red bell pepper"]


def test_auto_map_falls_back_to_organic_only_products():
    docs = [_mkdoc("O Organics Tahini - 16 Oz")]
    spec = foods.auto_map("tahini", 168604, lambda q: docs, save=False)
    assert spec and "organic" not in spec["exclude"]
    assert foods.spec_for("tofu raw firm prepared with calcium sulfate", 1)["query"] == ["extra firm tofu"]


def test_is_staple_ignores_word_order_and_descriptors():
    st = {"dried thyme": {}, "garlic": {}}
    assert foods.is_staple("thyme dried", st) and foods.is_staple("garlic raw", st)
    assert not foods.is_staple("thyme fresh sprigs", st)


def test_auto_mapped_user_entries_do_not_shadow_shipped_specs(mealprep_home):
    shipped = json.loads(foods.DATA_FOODS.read_text())["lime"]
    guess, mine = {"query": ["lime"], "unit": "lb", "auto": True}, {"query": ["key lime"], "unit": "lb"}
    paths.foods_json().write_text(json.dumps({"lime": guess, "new food": guess}))
    loaded = foods.load_foods()
    assert loaded["lime"] == shipped and loaded["new food"] == guess
    paths.foods_json().write_text(json.dumps({"lime": mine}))
    assert foods.load_foods()["lime"] == mine                  # a hand edit still wins


def test_bulb_onions_resolve_to_red_onion():
    f = foods.load_foods()
    for name in ("onion", "yellow onion", "Onions Yellow", "white onion", "shallot or yellow onion", "onion red raw"):
        assert foods.lookup(name, f)[0] == "red onion", name
    for name in ("green onions", "onion powder"):
        assert foods.lookup(name, f)[0] != "red onion", name
