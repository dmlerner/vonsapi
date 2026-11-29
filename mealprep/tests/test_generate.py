"""generate.py: the filter (evaluate), coverage/briefs, the pipeline with a fake draft function, status handling."""
import json
import random
from pathlib import Path

import pytest
import yaml

from mealprep import config, draft, generate, plan, recipe
from test_plan import cfg as plan_cfg, foods_map, make_recipe as plan_recipe, staples  # noqa: F401

MEAT = {"kcal": 150, "protein_g": 20, "fat_g": 7.5, "sat_fat_g": 3}
VEG = {"kcal": 30, "protein_g": 2, "carbs_g": 6, "fiber_g": 4}
RICE = {"kcal": 360, "protein_g": 7, "carbs_g": 77, "fiber_g": 3.5}
SAUCE = {"kcal": 100, "carbs_g": 10, "sugar_g": 10}


def data(name="Good bowl", meat="chicken thigh", veg="broccoli", keeps=4, tags=(), meat_g=1024, **extra):
    return {"name": name, "servings_basis": 4, "keeps_days": keeps, "tags": list(tags),
            "components": {
                "protein": [{"food": meat, "qty": meat_g, "per_100g": MEAT, "scalable": True}],
                "veg": [{"food": veg, "qty": 800, "per_100g": VEG, "scalable": True}],
                "carb": [{"food": "rice", "qty": 140, "per_100g": RICE, "scalable": True, "optional": True}],
                "sauce": [{"food": "soy sauce", "qty": 120, "per_100g": SAUCE}]},
            **extra}


def with_steps(d):
    """Steps that mention every component (as lint requires), built from the final component names."""
    if "steps" in d:
        return d
    c = {k: v[0]["food"] for k, v in d["components"].items()}
    return {**d, "steps": [
        {"id": "s1", "do": f"Season the {{{c['protein']}}} and sear it in a hot pan; add {{{c['veg']}}} and {{{c['sauce']}}}.",
         "minutes": 15, "hands_on": 10},
        {"id": "s2", "do": f"Cook {{{c['carb']}}} until tender, then stir in {{{c['sauce']}}}.", "minutes": 20, "hands_on": 2},
        {"id": "s3", "do": "Divide into containers and refrigerate.", "minutes": 5, "hands_on": 5}]}


def write(d, tmp, name=None):
    d = with_steps(d)
    p = Path(tmp) / f"{(name or d['name']).lower().replace(' ', '-')}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(d, sort_keys=False))
    return p


@pytest.fixture(autouse=True)
def all_foods_mapped(request, monkeypatch):
    """The fixture recipes use made-up foods; the real mapping check is tested in the shoppable tests below."""
    if "real_mapping" not in request.keywords:
        monkeypatch.setattr(generate.foods_mod, "ensure_mapped", lambda comps, search_fn=None: [])


@pytest.fixture
def cfg():
    return config.parse_config({"eaters": [{"name": "Alex", "kcal": 600, "servings_per_week": 4}]})


def test_good_recipe_passes(cfg, tmp_path):
    v = generate.evaluate(write(data(), tmp_path), [], cfg)
    assert v.ok, v.reasons
    assert v.metrics["max_deviation"] <= generate.MAX_DEVIATION and v.metrics["main_protein"] == "chicken"
    assert v.metrics["per_serving"]["kcal"] == 600


def test_accepts_recipe_object(cfg):
    assert generate.evaluate(recipe.parse(with_steps(data())), [], cfg).ok


@pytest.mark.parametrize("mut,needle", [
    (lambda d: d.update(keeps_days=2), "keeps_days 2"),
    (lambda d: d["components"]["protein"][0].update(qty=3), "implausible amount"),
    (lambda d: d["components"]["protein"][0].update(note="UNMAPPED no FDC match"), "draft flag"),
    (lambda d: d["components"]["protein"][0].update(qty=100), "infeasible"),
    (lambda d: d["components"]["protein"][0].update(per_100g={"kcal": 0}), "not mapped"),
])
def test_rejections(cfg, tmp_path, mut, needle):
    d = data()
    mut(d)
    v = generate.evaluate(write(d, tmp_path), [], cfg)
    assert not v.ok and any(needle in r for r in v.reasons), v.reasons


def test_keeps_days_over_four_is_a_parse_reject(cfg, tmp_path):
    v = generate.evaluate(write(data(keeps=7), tmp_path), [], cfg)
    assert not v.ok and "does not parse" in v.reasons[0]


def test_deviation_threshold(cfg, tmp_path):
    p = write(data(), tmp_path)
    strict = generate.evaluate(p, [], cfg, max_deviation=-1)
    assert not strict.ok and "limit" in strict.reasons[0]


def test_near_duplicate_needs_same_protein_and_overlap(cfg, tmp_path):
    lib = [recipe.parse(data("Other bowl"))]
    v = generate.evaluate(write(data("Copy bowl"), tmp_path), lib, cfg)
    assert not v.ok and "near-duplicate of Other bowl" in v.reasons[0]
    beef = [recipe.parse(data("Beef bowl", meat="beef chuck"))]
    assert generate.evaluate(write(data("Copy bowl"), tmp_path), beef, cfg).ok
    differ = [recipe.parse(data("Other bowl", veg="kale"))]
    r = data("Copy bowl", meat="chicken thigh")
    r["components"]["veg"][0]["food"] = "cabbage"
    r["components"]["carb"][0]["food"] = "quinoa"
    assert generate.evaluate(write(r, tmp_path), differ, cfg).ok


def test_lint_hooks(cfg, tmp_path, monkeypatch):
    p = write(data(), tmp_path)
    monkeypatch.setattr(generate, "CHECKS", [lambda r, lib, c: ["too bland"]])
    v = generate.evaluate(p, [], cfg)
    assert not v.ok and v.reasons == ["too bland"]
    monkeypatch.setattr(generate, "CHECKS", [])
    import sys, types
    mod = types.ModuleType("mealprep.lint")
    mod.checks = lambda r, lib, c: [f"lint: {r.name}"]
    monkeypatch.setitem(sys.modules, "mealprep.lint", mod)
    assert generate.evaluate(p, [], cfg).reasons == ["lint: Good bowl"]


# ---------------------------------------------------------------- status

def test_status_field_and_planner_exclusion(tmp_path):
    assert recipe.parse(data()).status == "library"
    assert recipe.parse(data(status="candidate")).planned is False
    with pytest.raises(recipe.RecipeError):
        recipe.parse(data(status="bogus"))
    write(data("A lib"), tmp_path)
    write(data("B cand", status="candidate"), tmp_path)
    write(data("C trial", status="trial"), tmp_path)
    write(data("D old", status="retired"), tmp_path)
    assert [r.name for r in recipe.load_all(directory=tmp_path)] == ["A lib"]
    assert len(recipe.load_all(directory=tmp_path, include_unplanned=True)) == 4
    rs = [plan_recipe("lib"), plan_recipe("cand")]
    rs[1] = recipe.Recipe(**{**rs[1].__dict__, "status": "candidate"})
    sel = plan.prepare_selection(rs, "2026-11-01", 1, foods=foods_map())
    assert [r.name for r in sel.eligible] == ["lib"]


# ---------------------------------------------------------------- coverage and briefs

def lib_recipe(name, meat, tags):
    return recipe.parse(data(name, meat=meat, tags=tags))


def test_propose_targets_empty_cells_and_skips_rejected():
    lib = [lib_recipe(f"c{i}", "chicken thigh", ["mexican", "braise"]) for i in range(3)]
    cov = generate.coverage(lib)
    assert cov["protein"]["chicken"] == 3 and cov["cuisine"]["mexican"] == 3 and cov["technique"]["braise"] == 3
    got = generate.propose(lib, 6, rng=random.Random(1))
    assert len(got) == 6 and len({k for k, _ in got}) == 6
    for k, b in got:
        assert not (k.startswith("chicken|") or "|mexican|" in k or k.endswith("|braise")), k
        assert b.cuisine and b.protein and b.technique
    first = got[0][0]
    again = generate.propose(lib, 6, rng=random.Random(1), log=[{"cell": first, "outcome": "rejected"}])
    assert first not in {k for k, _ in again}
    forced = generate.propose(lib, 3, protein="beef", cuisine="thai")
    assert all(k.startswith("beef|thai|") for k, _ in forced)


# ---------------------------------------------------------------- pipeline

def fake_drafts(*datas):
    it = iter(datas)

    def fn(brief, out_dir):
        return write(next(it), out_dir)
    return fn


def test_generate_files_survivors_and_rejects(cfg, tmp_path):
    rdir, log = tmp_path / "recipes", tmp_path / "log.jsonl"
    rdir.mkdir()
    write(data("Existing", meat="beef chuck"), rdir)
    fn = fake_drafts(data("Keeper", meat="pork loin"), data("Short keeper", meat="turkey", keeps=2),
                     data("Keeper twin", meat="pork loin"))
    out = generate.generate(3, cfg, recipes_dir=rdir, staging=tmp_path / "stage", draft_fn=fn,
                            rng=random.Random(0), log_path=log, say=lambda *_: None, today=__import__("datetime").date(2026, 10, 29))
    assert [o.outcome for o in out] == ["candidate", "rejected", "rejected"]
    kept = yaml.safe_load((rdir / "keeper.yaml").read_text())
    assert kept["status"] == "candidate" and "draft" not in kept
    assert out[0].brief.cuisine in kept["tags"]
    rej = (rdir / "rejected" / "short-keeper.yaml").read_text()
    assert rej.startswith("# REJECTED 2026-10-29") and "keeps_days 2" in rej.splitlines()[0]
    assert "near-duplicate of Keeper" in (rdir / "rejected" / "keeper-twin.yaml").read_text().splitlines()[0]
    assert not list((tmp_path / "stage").glob("*.yaml"))
    assert [r.name for r in recipe.load_all(directory=rdir)] == ["Existing"]      # candidate not planable
    logged = [json.loads(l) for l in log.read_text().splitlines()]
    assert [e["outcome"] for e in logged] == ["candidate", "rejected", "rejected"]
    assert logged[1]["reasons"] and logged[0]["metrics"]["main_protein"] == "pork"


def test_generate_stops_on_quota_and_logs_errors(cfg, tmp_path):
    def fn(brief, out):
        raise recipe.RecipeError("Claude plan quota exhausted, try later")
    msgs = []
    out = generate.generate(3, cfg, recipes_dir=tmp_path / "r", staging=tmp_path / "s", draft_fn=fn,
                            log_path=tmp_path / "log.jsonl", say=msgs.append)
    assert len(out) == 1 and out[0].outcome == "error" and "stopping" in msgs[-1]


def test_cli_dry_run_makes_no_model_call(capsys, monkeypatch, tmp_path):
    write(data("Existing"), tmp_path / "r")
    monkeypatch.setattr(generate.paths, "recipes_dir", lambda: tmp_path / "r")
    monkeypatch.setattr(draft, "draft_from_brief", lambda *a, **k: pytest.fail("model called"))
    import argparse
    ap = argparse.ArgumentParser()
    generate.register(ap.add_subparsers())
    args = ap.parse_args(["generate", "-n", "2", "--dry-run", "--protein", "beef"])
    assert args.func(args) == 0
    assert capsys.readouterr().out.count("beef|") == 2


# ---- shoppable and cookable (VONS-xgcunm)

@pytest.mark.real_mapping
def test_unmapped_food_rejects_offline(cfg, tmp_path):
    d = data(meat="zorblax fillet")
    v = generate.evaluate(write(d, tmp_path), [], cfg)
    assert not v.ok and any("no Vons product mapping for: zorblax fillet" in r for r in v.reasons)


@pytest.mark.real_mapping
def test_unmapped_food_is_auto_mapped_by_search_and_remembered(cfg, tmp_path, monkeypatch):
    monkeypatch.delenv("MEALPREP_OFFLINE")
    doc = {"pid": "1", "name": "Zorblax Fillet - 1 Lb", "price": 8.0, "basePrice": 8.0, "sellByWeight": "I",
           "unitOfMeasure": "EA", "shelfName": "Fish", "inventoryAvailable": 1, "status": "active",
           "channelInventory": {"delivery": 1}}
    d = data(meat="zorblax fillet")
    d["components"]["protein"][0]["fdc"] = 12345
    seen = []
    v = generate.evaluate(write(d, tmp_path), [], cfg, search_fn=lambda q: seen.append(q) or [doc])
    assert not any("Vons product" in r for r in v.reasons), v.reasons
    assert seen == ["zorblax fillet"]
    assert "zorblax fillet" in generate.foods_mod.load_foods()


def test_steps_get_techniques_written_back(cfg, tmp_path):
    p = write(data(), tmp_path)
    assert generate.evaluate(p, [], cfg).ok
    steps = yaml.safe_load(p.read_text())["steps"]
    assert [s["technique"] for s in steps] == ["season-and-taste", "cook-grains", "cool-and-store"]


def test_untaggable_steps_reject(cfg, tmp_path):
    d = data(steps=[{"id": "s1", "do": "Make {chicken thigh}, {broccoli}, {rice} and {soy sauce}.", "minutes": 5, "hands_on": 5}])
    v = generate.evaluate(write(d, tmp_path), [], cfg)
    assert not v.ok and any("known technique" in r for r in v.reasons)


def test_reevaluate_rejected_restores_fixed_and_keeps_failing(cfg, tmp_path):
    import datetime
    rdir = tmp_path / "recipes"
    rej = rdir / "rejected"
    good = write(data("Was wrongly rejected", meat="pork loin"), rej)
    good.write_text("# REJECTED 2026-10-29 by mealprep import: no Vons product mapping for: x\n" + good.read_text())
    write(data("Still short", meat="turkey", keeps=2), rej)
    out = generate.reevaluate_rejected(cfg, recipes_dir=rdir, today=datetime.date(2026, 10, 30), say=lambda *_: None)
    assert sorted(o.outcome for o in out) == ["candidate", "rejected"]
    kept = yaml.safe_load((rdir / "was-wrongly-rejected.yaml").read_text())
    assert kept["status"] == "candidate" and not (rej / "was-wrongly-rejected.yaml").exists()
    still = (rej / "still-short.yaml").read_text().splitlines()
    assert still[0].startswith("# REJECTED 2026-10-30") and "keeps_days 2" in still[0]
    assert sum(l.startswith("# REJECTED") for l in still) == 1


def test_grid_proteins_are_grounded_in_shipped_foods_and_techniques_make_sense():
    from mealprep import foods
    rep = {"chicken": "chicken thighs", "beef": "beef chuck roast boneless", "pork": "pork tenderloin",
           "turkey": "ground turkey", "soy": "extra firm tofu", "eggs": "eggs"}
    assert set(generate.PROTEINS) == set(rep) and "lamb" not in generate.PROTEINS
    shipped = foods.load_foods()
    for key, food in rep.items():
        assert foods.lookup(food, shipped), key
    briefs = generate.propose([], 60, rng=random.Random(1))
    for cell, _ in briefs:
        p, _, t = cell.split("|")
        assert t in generate.TECHNIQUES_FOR.get(p, generate.TECHNIQUES), cell
