"""`mealprep swap`: replace a recipe in a saved week's plan and in the Vons cart, in one step.

    mealprep swap korean-beef-bowls                  latest saved week; the plan's only recipe is replaced
    mealprep swap korean-beef-bowls --out chili      2-recipe week: say which one goes
    mealprep swap korean-beef-bowls --week 2026-11-15 --no-cart

Order, so a failure never leaves the cart half-done: plan with the new pins (all Vons searches, nothing
written; on failure the old pins come back and nothing else changes) -> save the plan -> resolve the new
shopping list (cached searches) -> `cart --undo` the week's old fill -> fill the new plan. The cart is
only touched if the week had been filled (or `--fill`). A candidate/trial recipe can be swapped in; it
plans as that week's trial ("NEW, rate it"). To just take a week's ingredients out: `mealprep cart --undo`.
"""
from __future__ import annotations

from . import config as config_mod, db, foods as foods_mod, history, plan as plan_mod, recipe as recipe_mod, shop


class SwapError(Exception):
    pass


def new_pins(old_names: list[str], new: str, out: str | None) -> list[str]:
    """The week's recipes after the swap: `out` (or the only recipe) replaced by `new`."""
    if new in old_names:
        raise SwapError(f"{new} is already in the plan")
    if out is None:
        if len(old_names) != 1:
            raise SwapError(f"the plan has {len(old_names)} recipes ({'; '.join(old_names)}); say which goes with --out")
        return [new]
    if out not in old_names:
        raise SwapError(f"{out} is not in the plan ({'; '.join(old_names)})")
    return [new if n == out else n for n in old_names]


def replan(week: str, pins: list[str], n: int, pause: float, build=None):
    """Plan `week` with exactly `pins`. On failure the week's previous pins are restored and the error raised."""
    build = build or plan_mod.build_plan
    before = list(history.load().get("pins", {}).get(week, []))
    history.set_pins(week, pins)
    try:
        cfg = config_mod.load_config()
        planned = recipe_mod.load_all()
        return build(cfg, planned, week, n_recipes=n, pause=pause)
    except Exception:
        history.set_pins(week, before)
        raise


def cached(search_fn):
    memo = {}

    def f(q, *a, **kw):
        if q not in memo:
            memo[q] = search_fn(q, *a, **kw)
        return memo[q]
    return f


def refill(plan, vons, search_fn, pause=0.0, log=print) -> int:
    """Resolve the new list first (no writes), then undo the week's old fill and fill the new plan."""
    shop.wanted(plan)                                  # bad product entries raise here, before anything is undone
    shop.resolve(plan, search_fn, pause=pause, strict=True)
    if db.cart_record(plan.week):
        shop.undo(plan.week, vons, log=log)
    return shop.fill(plan, vons, search_fn, pause=pause, log=log)


def _cmd(args):
    try:
        old = plan_mod.load_plan(args.week)
        week = old.week
        new = recipe_mod.load(args.recipe)
        if new.status == "retired":
            raise SwapError(f"{new.name} is retired (recipes/archive); set its status back to candidate first")
        out = recipe_mod.load(args.out).name if args.out else None
        names = [r.name for r in old.recipes]
        pins = new_pins(names, new.name, out)
        filled = bool(db.cart_record(week))
        print(f"Swapping {out or names[0]} -> {new.name} for {week}"
              + ("; the cart will change (no checkout)" if (filled or args.fill) and not args.no_cart else ""))
        search = cached(foods_mod.live_search)
        p = replan(week, pins, len(pins), args.pause,
                   build=lambda *a, **kw: plan_mod.build_plan(*a, search_fn=search, **kw))
    except (SwapError, plan_mod.PlanError, foods_mod.FoodsError, recipe_mod.RecipeError,
            config_mod.ConfigError, FileNotFoundError, ValueError) as e:
        print(f"mealprep swap: {e}")
        return 1
    print(plan_mod.format_plan(p))
    history.record_plan(p.week, [r.name for r in p.recipes])
    print(f"\nsaved {plan_mod.save_plan(p)}")
    if args.no_cart or not (filled or args.fill):
        if not args.no_cart:
            print(f"The cart was not filled for {week}; `mealprep cart` fills it (or swap with --fill).")
        return 0
    from vons.client import Vons
    try:
        return refill(p, Vons(), search, pause=args.pause)
    except (shop.ShopError, foods_mod.FoodsError) as e:
        print(f"mealprep swap: plan saved, cart unchanged: {e}. Retry with `mealprep swap` or `mealprep cart`.")
        return 1


def register(sub):
    p = sub.add_parser("swap", help="replace a recipe in a week's plan and its Vons cart fill (one step; never checks out)")
    p.add_argument("recipe", help="recipe to swap in (file stem or name; candidates allowed)")
    p.add_argument("--out", help="recipe to take out (needed when the week has 2)")
    p.add_argument("--week", help="cook date of the plan (default: latest saved)")
    p.add_argument("--no-cart", action="store_true", help="change the plan only")
    p.add_argument("--fill", action="store_true", help="fill the cart even if the old plan was never filled")
    p.add_argument("--pause", type=float, default=4.0, help="seconds between a spec's searches")
    p.set_defaults(func=_cmd)
