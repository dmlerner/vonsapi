"""Random recipe pick: `mealprep pick` draws 1-2 recipes weighted by the plan score and explains why.

    mealprep pick [--recipes N] [--seed S] [--candidates K] [--best] [--date YYYY-MM-DD] [--pin NAME]

From Python:
    picks = pick(cfg, recipes, week, n_recipes=None, rng=random.Random(seed), candidates=1, foods=None)
    -> list[Pick]   first = the pick, rest = runner-ups drawn the same way (distinct combos)
    Pick: recipes -> tuple[Recipe], score (float), breakdown {term: weighted total} (every term in
          plan.RECIPE_TERMS / plan.PAIR_TERMS, so new score terms show up here by themselves),
          per_recipe {name: {term: value}}, pairs {(a, b): {term: value}}
    format_pick(picks) -> str

Selection reuses plan.prepare_selection / rank_combos (pins, skips, not-cooked-last-N-weeks, scoring).
A combo must also solve with packaged items as "any pack size" for the current eaters; this is cheap
and does not touch Vons. `mealprep plan --random [--seed N]` then searches Vons for the final pick.
rng=None (or --best) = deterministic best-first instead of random.
"""
from __future__ import annotations

import itertools
import random
from dataclasses import dataclass

from . import config as config_mod
from . import history, plan as plan_mod, protein as protein_mod
from . import recipe as recipe_mod


@dataclass(frozen=True)
class Pick:
    recipes: tuple
    score: float
    breakdown: dict
    per_recipe: dict
    pairs: dict

    @property
    def names(self):
        return tuple(r.name for r in self.recipes)


def pick(cfg, recipes, week: str | None = None, *, n_recipes: int | None = None, rng=None, candidates: int = 1,
         pins=(), foods: dict | None = None, trial_pool=None) -> list[Pick]:
    week = week or history.next_cook_day().isoformat()
    n = n_recipes or cfg.recipes
    trials = (plan_mod.rank_trials(trial_pool, recipes)
              if trial_pool and plan_mod.is_trial_week(week, cfg.trial_every_weeks) else ())
    sel = plan_mod.prepare_selection(recipes, week, n, pins, foods, equipment=cfg.equipment,
                                     protein_weights=cfg.protein_weights, trials=trials)
    servings = plan_mod.split_servings(cfg, n)
    memo, out, why = {}, [], []
    for combo in plan_mod.rank_combos(sel.eligible, sel.keys, n, sel.pins, sel.scores, rng=rng,
                                         ctx=sel.ctx):
        bad = plan_mod.any_pack_feasible(combo, cfg, servings, memo)
        if bad:
            why.append(bad)
            continue
        per = {r.name: plan_mod.score_breakdown(r, sel.ctx) for r in combo}
        pairs = {(a.name, b.name): plan_mod.pair_breakdown(a, b, sel.ctx)
                 for a, b in itertools.combinations(combo, 2)}
        bd = plan_mod.combo_breakdown(combo, sel.ctx)
        out.append(Pick(tuple(combo), sum(bd.values()), bd, per, pairs))
        if len(out) >= max(candidates, 1):
            break
    if not out:
        raise plan_mod.PlanError("no feasible recipe combination: " + (why[0] if why else "none eligible"))
    return out


def _terms(d: dict) -> str:
    return "  ".join(f"{k} {v:+.1f}" for k, v in d.items() if abs(v) > 1e-9) or "(no terms fire)"


def format_pick(picks: list[Pick]) -> str:
    L = []
    for i, p in enumerate(picks):
        L.append(("Pick: " if i == 0 else f"Candidate {i + 1}: ") + " + ".join(p.names) + f"   score {p.score:+.1f}")
        L.append("  protein: " + ", ".join(f"{r.name}: {protein_mod.main_protein(r)}" for r in p.recipes))
        for r in p.recipes:
            if r.status in plan_mod.TRIAL_STATUSES:
                L.append(f"  {r.name}: trial slot{plan_mod.TRIAL_TAG}")
        for name, d in p.per_recipe.items():
            L.append(f"  {name}: {_terms(d)}")
        for (a, b), d in p.pairs.items():
            L.append(f"  {a} + {b}: {_terms(d)}")
        L.append(f"  total by term: {_terms(p.breakdown)}")
    return "\n".join(L)


def _cmd(args):
    try:
        cfg = config_mod.load_config()
        everything = recipe_mod.load_all(include_unplanned=True)
        recipes = [r for r in everything if r.planned]
        rng = None if args.best else random.Random(args.seed)
        picks = pick(cfg, recipes, args.date, n_recipes=args.recipes, rng=rng, candidates=args.candidates,
                     pins=args.pin or (), trial_pool=everything)
    except plan_mod.PlanError as e:
        print(f"mealprep pick: {e}")
        return 1
    except (config_mod.ConfigError, recipe_mod.RecipeError, FileNotFoundError, ValueError) as e:
        print(f"mealprep pick: {e}")
        return 1
    print(format_pick(picks))
    return 0


def register(sub):
    p = sub.add_parser("pick", help="pick 1-2 recipes at random (weighted by plan score) and explain the score")
    p.add_argument("--random", action="store_true", help="(default) weighted-random pick")
    p.add_argument("--best", action="store_true", help="deterministic: highest score instead of random")
    p.add_argument("--seed", type=int, help="make the random pick repeatable")
    p.add_argument("--recipes", type=int, help="recipes this week (default: config)")
    p.add_argument("--candidates", "-n", type=int, default=1, help="show this many distinct candidates")
    p.add_argument("--date", help="cook day YYYY-MM-DD (default: the coming Sunday)")
    p.add_argument("--pin", action="append")
    p.set_defaults(func=_cmd)
