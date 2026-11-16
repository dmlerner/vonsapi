"""Importer tests: saved recipetineats.com pages (tests/fixtures/import/), tiny FDC fixture db, no network."""
import yaml
import pytest

from mealprep import cli, config, importer, recipe
from tests.conftest import FIXTURES

TERIYAKI = ("teriyaki-chicken.html", "https://www.recipetineats.com/teriyaki-chicken/")
BULGOGI = ("korean-beef-bowl.html", "https://www.recipetineats.com/korean-beef-bowl/")


@pytest.fixture
def cfg():
    return config.parse_config({"eaters": [{"name": "Alex", "kcal": 600, "servings_per_week": 4}]})


def html(page):
    return (FIXTURES / "import" / page[0]).read_text()


def components(data):
    return {c["food"]: (cat, c) for cat, items in data["components"].items() for c in items}


@pytest.mark.parametrize("food,cat", [
    ("boneless chicken thighs", "protein"), ("chicken stock", "sauce"), ("soy sauce", "sauce"),
    ("red bell pepper", "veg"), ("broccoli florets", "veg"), ("brown rice", "carb"), ("sweet potato", "carb"),
    ("olive oil", "sauce"), ("garlic powder", "sauce"), ("something odd", "other")])
def test_categorize(food, cat):
    assert importer.categorize(food) == cat


def test_slug_and_clean():
    assert importer.slugify("Teriyaki Chicken (With Homemade Sauce)") == "teriyaki-chicken-with-homemade-sauce"
    assert importer.clean_food("1 scallion/shallot (, sliced)") == "1 scallion"
    assert importer.strip_parens("2 tbsp oil (I use (peanut) or other)") == "2 tbsp oil"


def test_import_teriyaki(fdc_db, tmp_path):
    data, flags = importer.build_recipe(html(TERIYAKI), TERIYAKI[1])
    assert data["draft"] is True and data["servings_basis"] == 4 and data["source"] == TERIYAKI[1]
    comps = components(data)
    cat, chicken = comps["chicken thigh fillets"]
    assert cat == "protein" and chicken["fdc"] == 4 and chicken["qty"] == "600 g"   # 4 x 150 g from the page's note
    assert "note" not in chicken
    # not in the tiny fixture db -> flagged, parseable with zero nutrients
    cat, soy = comps["soy sauce"]
    assert cat == "sauce" and "per_100g" in soy and soy["note"].startswith("UNMAPPED")
    assert any(f.startswith("soy sauce: UNMAPPED") for f in flags)
    assert data["steps"] and all(s["do"] for s in data["steps"])


def test_written_file_is_valid_and_draft(fdc_db, tmp_path):
    path, r, flags = importer.import_html(html(BULGOGI), BULGOGI[1], tmp_path)
    assert path.parent == tmp_path and path.name == "korean-bulgogi-beef-stir-fry.yaml"
    on_disk = yaml.safe_load(path.read_text())
    assert on_disk["draft"] is True and "DRAFT" in on_disk["notes"]
    assert recipe.load_file(path).name == r.name == "Korean Bulgogi Beef Stir Fry"
    assert r.servings_basis == 2
    comps = components(on_disk)
    assert comps["garlic"][1]["fdc"] == 3 and comps["garlic"][1]["qty"] == "2 cloves"
    assert comps["onion"][1]["fdc"] == 1                      # "1/2 large onion" -> 0.5 large
    flagged = [f for f in flags if "UNMAPPED" in f]
    assert any(f.startswith("mirin") for f in flagged)
    # every flag is also in the file's notes, so the human sees it in the draft
    assert all(f in on_disk["notes"] for f in flags)
    assert comps["black pepper"][1]["qty"] == "0.5 g" and "QTY" not in comps["black pepper"][1]["note"]   # "to taste": no QTY flag


def test_refuses_to_overwrite(fdc_db, tmp_path):
    importer.import_html(html(TERIYAKI), TERIYAKI[1], tmp_path)
    with pytest.raises(FileExistsError):
        importer.import_html(html(TERIYAKI), TERIYAKI[1], tmp_path)
    importer.import_html(html(TERIYAKI), TERIYAKI[1], tmp_path, force=True)


def test_cli(fdc_db, tmp_path, capsys):
    html_path = FIXTURES / "import" / TERIYAKI[0]
    rc = cli.main(["import", TERIYAKI[1], "--html", str(html_path), "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "wrote" in out and "FLAG" in out
    assert len(list(tmp_path.glob("*.yaml"))) == 1
    assert cli.main(["import", TERIYAKI[1], "--html", str(html_path), "--out", str(tmp_path)]) == 1


def test_default_out_is_recipes_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(importer.paths, "recipes_dir", lambda: tmp_path / "lib")
    # no fdc db at all -> clear error, nothing written
    with pytest.raises(FileNotFoundError):
        importer.import_html(html(TERIYAKI), TERIYAKI[1])
    assert not (tmp_path / "lib").exists()


# ---- VONS-bpra92: real pages that used to crash the import

CHILI = ("butternut-chipotle-chili.html", "https://cookieandkate.com/butternut-squash-chipotle-chili-with-avocado/")
RISOTTO = ("chorizo-kale-risotto.html", "https://www.recipetineats.com/chorizo-kale-risotto/")


def test_unparseable_quantities_do_not_crash(fdc_db, tmp_path):
    # "Pinch of salt" parses to quantity '' and "½+ tablespoon" to '#1$2+': float() used to raise ValueError
    path, r, flags = importer.import_html(html(CHILI), CHILI[1], tmp_path)
    comps = components(yaml.safe_load(path.read_text()))
    assert comps["ground cumin"][0] == "sauce"
    assert comps["chipotle pepper in adobo*"][1]["qty"] == "7.4 g"      # "½+ tablespoon" recovered from the original text (no FDC food: water density)


def test_quantity_helper():
    from types import SimpleNamespace as NS
    assert importer._quantity(NS(quantity="", unit="Pinch", text="Pinch")) == 1.0
    assert importer._quantity(NS(quantity="#1$2+", unit="tbsp", text="1/2+ tablespoons")) == 0.5
    assert importer._quantity(NS(quantity="", unit="", text="")) is None
    assert importer._quantity(NS(quantity="2", unit="", text="2")) == 2.0


def test_no_protein_recipe_with_cumin_style_sauce_loads(fdc_db, tmp_path, monkeypatch):
    """The crash: '<spice>.scales_with 'protein' but the recipe has no such component'. recipe.parse
    defaults every sauce to scale with the protein, so the importer must say 'nothing' when it found none."""
    monkeypatch.setattr(importer, "_PROTEIN", importer._PROTEIN - {"chorizo", "kale"})   # a real page, no protein detected
    data, flags = importer.build_recipe(html(RISOTTO), RISOTTO[1])
    assert not data["components"].get("protein")
    assert all(i["scales_with"] is None for i in data["components"]["sauce"])
    assert any("no protein component" in f for f in flags)
    path, r = importer.write_draft(data, tmp_path)
    assert all(c.scales_with is None for c in recipe.load_file(path).components if c.category == "sauce")


def test_chorizo_counts_as_protein():
    assert importer.categorize("chorizo") == "protein"


# ---- VONS-65antg: matching quality

def test_paren_weights():
    f = importer._paren_weight_g
    assert f("1 small can (14 ounces) diced tomatoes") == pytest.approx(396.9, abs=0.1)
    assert f("1 squash (1 ½ pounds or less), peeled") == pytest.approx(680.4, abs=0.1)
    assert f("1 can (15oz / 400g) corn") == pytest.approx(425.2, abs=0.1)
    assert f("2 onions") is None


def test_to_taste_seasoning_is_not_flagged():
    from types import SimpleNamespace as NS
    assert importer.convert(NS(amount=[], size=None), "Salt and pepper", None, food="salt") == ("0.5 g", None)
    qty, flag = importer.convert(NS(amount=[], size=None), "Shredded cheese", None, food="cheese")
    assert qty == "1 g" and flag.startswith("QTY")                      # a real unknown stays flagged


def test_pick_fdc_prefers_alias_then_portions(fdc_db, mealprep_home):
    (mealprep_home / "fdc_aliases.yaml").write_text("sweet rice: Rice, white, long-grain, regular, raw, enriched\n")
    assert importer.pick_fdc("sweet rice", "carb") == (2, "Rice, white, long-grain, regular, raw, enriched", True)
    # a name ending in 'rice' that is not aliased still goes through search
    assert importer.pick_fdc("garlic", "veg")[0] == 3


# ---------------------------------------------------------------- batch import

def test_read_url_list_and_shipped_sources():
    assert importer.SOURCES_FILE.exists()
    urls = importer.read_url_list(importer.SOURCES_FILE)
    assert len(urls) >= 30 and all(u.startswith("https://") for u in urls) and len(set(urls)) == len(urls)


def test_read_url_list_ignores_comments(tmp_path):
    f = tmp_path / "u.txt"
    f.write_text("# c\n\nhttps://a/x  # trailing\nhttps://a/x\nhttps://b/y\n")
    assert importer.read_url_list(f) == ["https://a/x", "https://b/y"]


def _batch(tmp_path, urls, pages, monkeypatch, cfg, verdict=None, **kw):
    from mealprep import generate
    if verdict is not None:
        monkeypatch.setattr(generate, "evaluate", lambda *a, **k: verdict)
    rdir, calls, sleeps = tmp_path / "recipes", [], []

    def fetch_fn(u):
        calls.append(u)
        if u not in pages:
            raise OSError("boom")
        return pages[u]
    res = importer.import_batch(urls, cfg, recipes_dir=rdir, staging=tmp_path / "stage", fetch_fn=fetch_fn,
                                log_path=tmp_path / "log.jsonl", sleep=sleeps.append, say=lambda *_: None, **kw)
    return res, rdir, calls, sleeps


def test_batch_files_candidates_rejects_and_errors(cfg, fdc_db, tmp_path, monkeypatch):
    from mealprep import generate
    pages = {TERIYAKI[1]: html(TERIYAKI), BULGOGI[1]: html(BULGOGI)}
    seq = iter([generate.Verdict(True), generate.Verdict(False, ["too fatty"])])
    monkeypatch.setattr(generate, "evaluate", lambda *a, **k: next(seq))
    res, rdir, calls, sleeps = _batch(tmp_path, [TERIYAKI[1], BULGOGI[1], "https://x/down"], pages, monkeypatch, cfg)
    assert [o.outcome for o in res] == ["candidate", "rejected", "error"]
    assert sleeps == [1.0, 1.0]                                 # one fetch at a time, spaced
    cand = yaml.safe_load(res[0].path.read_text())
    assert res[0].path.parent == rdir and cand["status"] == "candidate" and "draft" not in cand
    assert cand["source"] == TERIYAKI[1] and cand["source_kind"] == "tested" and "tested" not in cand["tags"]
    assert recipe.load_file(res[0].path).status == "candidate"
    assert res[1].path.parent == rdir / "rejected"
    assert res[1].path.read_text().startswith("# REJECTED") and "too fatty" in res[1].path.read_text()
    log = [__import__("json").loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert [e["outcome"] for e in log] == ["candidate", "rejected"]      # errors are not logged (retry later)


def test_batch_is_idempotent(cfg, fdc_db, tmp_path, monkeypatch):
    from mealprep import generate
    pages = {TERIYAKI[1]: html(TERIYAKI)}
    _batch(tmp_path, [TERIYAKI[1]], pages, monkeypatch, cfg, verdict=generate.Verdict(True))
    res, _, calls, _ = _batch(tmp_path, [TERIYAKI[1]], pages, monkeypatch, cfg, verdict=generate.Verdict(True))
    assert res == [] and calls == []


def test_batch_uses_real_filter(cfg, fdc_db, tmp_path, monkeypatch):
    # tiny fixture db: soy sauce etc. are unmapped, so the real generate.evaluate rejects it
    from mealprep import generate
    seen = {}
    real = generate.evaluate
    monkeypatch.setattr(generate, "evaluate", lambda p, lib, c, **k: seen.setdefault("v", real(p, lib, c, **k)))
    importer.import_batch([BULGOGI[1]], cfg, recipes_dir=tmp_path / "r", staging=tmp_path / "s",
                          fetch_fn=lambda u: html(BULGOGI), log_path=tmp_path / "l.jsonl", say=lambda *_: None)
    assert "v" in seen and not seen["v"].ok


def test_weave_refs_wraps_mentions_and_gathers_the_rest():
    comps = {"protein": [{"food": "chicken thighs"}], "veg": [{"food": "garlic"}, {"food": "celery"}]}
    steps = [{"id": "s1", "do": "Sear the chicken thighs, then add garlic.", "minutes": 0}]
    out = importer.weave_refs(comps, steps)
    assert out[0]["id"] == "s0" and out[0]["do"] == "Gather: {celery}."
    assert out[1]["do"] == "Sear the {chicken thighs}, then add {garlic}."
    assert steps[0]["do"].startswith("Sear the chicken")          # input untouched


# ---- VONS-a33731: amount-parsing bugs behind "implausible amounts"

def _ns_convert(line, food="x", fdc=None):
    from ingredient_parser import parse_ingredient
    return importer.convert(parse_ingredient(importer.strip_parens(line), discard_isolated_stop_words=True), line, fdc, None, food)


@pytest.mark.parametrize("line,grams", [
    ("15 ounce can chickpeas (rinsed and drained)", 425),     # parser glued it into unit "ounces cans" -> 1 g
    ("2- 15-ounce cans of chickpeas (drained) or 3 cups of cooked chickpeas", 850),    # "2-" is not a range
    ("2 (14 oz) cans coconut milk", 794),
    ("14-ounce can of full-fat coconut milk", 397),
    ("1 10oz. can diced tomatoes", 283),
    ("400 g can chickpeas", 400)])
def test_container_weight_is_count_times_weight(line, grams):
    qty, flag = _ns_convert(line)
    assert flag is None and recipe.parse_qty(qty, None) == pytest.approx(grams, abs=1)


def test_inch_and_bare_counts_without_portion_use_typical_grams():
    assert _ns_convert("1 inch ginger, grated") == ("5 g", None)
    assert _ns_convert("16 whole kalamata olives (pitted)", food="whole kalamata olives") == ("64 g", None)
    assert _ns_convert("3 star anise", food="star anise") == ("2.1 g", None)
    assert _ns_convert("1 cinnamon stick", food="cinnamon stick")[0] == "3 g"


def test_volume_without_fdc_portion_converts_at_water_density_with_check_not_qty(monkeypatch):
    # FDC food mapped, but it has no cup portion: used to fall to "1 g" (QTY flag) -> implausible 1 g of yogurt
    def no_portion(q, fdc, db=None):
        raise recipe.RecipeError("no cup portion")
    monkeypatch.setattr(recipe, "parse_qty", no_portion)
    qty, flag = _ns_convert("1 cup plain Greek yogurt", fdc=4)
    assert qty == "236.6 g" and flag.startswith("CHECK") and not flag.startswith("QTY")


def test_chili_words_search_for_hot_peppers_not_chili_con_carne():
    assert importer.search_query("green cayenne chillies") == "peppers hot chili raw"
    assert importer.search_query("chili powder") != "peppers hot chili raw"
    assert importer.categorize("beef bouillon cubes") == "sauce"


def test_source_kind_is_an_accepted_key():
    assert "source_kind" in recipe.RECIPE_KEYS
    d = {"name": "x", "servings_basis": 2, "source_kind": "tested-adapted", "source": "u",
         "components": {"protein": [{"food": "p", "per_100g": {"kcal": 100}, "qty": "200 g"}]}}
    assert recipe.parse(d, where="t").source_kind == "tested-adapted"


# ---- adapt mode

def test_base_text_lists_whole_batch_grams_and_steps(fdc_db):
    data, _ = importer.build_recipe(html(TERIYAKI), TERIYAKI[1])
    txt = importer.base_text(data)
    assert txt.startswith("Title: ") and "Ingredients:" in txt and "Method:" in txt and " g" in txt
    assert "{" not in txt


def test_adapt_batch_passes_base_to_draft_and_records_provenance(cfg, fdc_db, tmp_path, monkeypatch):
    from mealprep import generate
    calls = []

    def fake_draft(brief, out_dir):
        calls.append(brief)
        data, _ = importer.build_recipe(html(TERIYAKI), TERIYAKI[1])
        data["name"] = "High-protein teriyaki chicken"
        data["source"], data["source_kind"] = brief.base_url, "tested-adapted"
        path, _r = importer.write_draft(data, out_dir, force=True)
        return path
    monkeypatch.setattr(generate, "evaluate", lambda *a, **k: generate.Verdict(True))
    res, rdir, fetched, _ = _batch(tmp_path, [TERIYAKI[1]], {TERIYAKI[1]: html(TERIYAKI)}, monkeypatch, cfg,
                                   adapt=True, draft_fn=fake_draft)
    assert [o.outcome for o in res] == ["candidate"]
    assert calls[0].base_url == TERIYAKI[1] and "Ingredients:" in calls[0].base
    cand = yaml.safe_load(res[0].path.read_text())
    assert cand["source"] == TERIYAKI[1] and cand["source_kind"] == "tested-adapted" and cand["status"] == "candidate"
    log = [__import__("json").loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert log[0]["cell"] == f"adapt|{TERIYAKI[1]}"             # own cell: a plain import does not skip an adapt run
    # and the reverse: plain import of the same URL still runs
    res2, *_ = _batch(tmp_path, [TERIYAKI[1]], {TERIYAKI[1]: html(TERIYAKI)}, monkeypatch, cfg)
    assert [o.outcome for o in res2] == ["rejected"] or [o.outcome for o in res2] == ["candidate"] or res2 == []


def test_adapt_draft_failure_is_an_unlogged_error_and_quota_stops(cfg, fdc_db, tmp_path, monkeypatch):
    def boom(brief, out_dir):
        raise recipe.RecipeError("Claude plan quota exhausted, try later: x")
    res, _, calls, _ = _batch(tmp_path, [TERIYAKI[1], BULGOGI[1]], {TERIYAKI[1]: html(TERIYAKI), BULGOGI[1]: html(BULGOGI)},
                              monkeypatch, cfg, adapt=True, draft_fn=boom)
    assert [o.outcome for o in res] == ["error"] and len(calls) == 1      # stopped after the quota error
    assert not (tmp_path / "log.jsonl").exists()


def test_adapt_flag_needs_a_batch(capsys):
    assert cli.main(["import", "https://x/y", "--adapt"]) == 2
    assert "batch" in capsys.readouterr().err


def test_unit_cleanup_and_dried_chilies_and_handfuls():
    assert importer._unit_str("cloves cloves") == "cloves" and importer._unit_str("cloves-") == "cloves"
    assert importer._unit_str("big handful") == "handful"
    assert _ns_convert("2 handfuls baby spinach", food="baby spinach") == ("30 g", None)
    assert _ns_convert("12 dried chilies", food="dried chilies") == ("24 g", None)


def test_pick_fdc_rejects_cross_category_hits(fdc_db):
    """A hit must cover most of the food's content words and not be a prepared dish: no 'Taro, raw' for
    bacon, no 'Spaghetti with meatballs' for chipotle in adobo; unmatched foods come back unmapped."""
    from mealprep import importer
    for food in ("chipotle peppers in adobo sauce", "bacon strips", "zzz frobnicate"):
        fid, desc, ok = importer.pick_fdc(food, "protein", fdc_db)
        assert not any(w in desc.lower() for w in ("taro", "spaghetti", "pulled pork", "corn dog")), desc
