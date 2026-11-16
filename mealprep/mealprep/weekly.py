"""`mealprep weekly`: the whole Sunday-prep pipeline in one command, then email the user.

    mealprep weekly [--dry-run] [--random] [--seed N] [--checkout {off,review,place}] [--week YYYY-MM-DD]
                    [--send-test] [--no-email]
    mealprep weekly --nudge          Sunday-evening reminder (stats.nudge_needed), emailed only if needed

Pipeline: plan (scored pick; --random = weighted random) -> cart fill (idempotent, shop.fill) -> check
(read-only) -> phone site -> optional checkout -> email. The first stage that fails stops the run with ONE
actionable line, which is printed and emailed too. NEVER pays: checkout is `off` unless weekly.yaml says
otherwise; `place` needs weekly.yaml `checkout: place` AND `checkout.tip` set in ~/.config/vons/delivery.yaml.

--dry-run: plans in memory (nothing saved, history untouched), read-only product search, no cart write, no
check, no checkout; writes site/dry-run.html and prints the email instead of sending it. --send-test sends
that email once, subject prefixed "[TEST]".

Config ~/.config/mealprep/weekly.yaml (MEALPREP_HOME): to, site_url (tailnet URL of `tailscale serve`),
checkout (off|review|place), ai_review (claude -p advisory check, default false).
Mail goes through mealprep.notify (the gmail skill). stats.py is optional: summary() / nudge_needed(today).
"""
from __future__ import annotations

import datetime as dt
import random
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import config as config_mod, db, history, notify, paths
from . import check as check_mod, foods as foods_mod, site as site_mod
from . import orders as orders_mod, plan as plan_mod, recipe as recipe_mod, shop

TEMPLATE = """\
# mealprep weekly: email + checkout settings
# to: you@example.com   # REQUIRED to send email (no default)
# mail_command: ~/bin/mymail   # optional: command called as `<cmd> send --to X --subject S --body-file F`
site_url:            # tailnet URL of the phone page, e.g. https://box.tail1234.ts.net/
checkout: "off"      # off | review (dry-run summary in the email) | place (REALLY places; needs tip set)
ai_review: false     # advisory `claude -p` cart review inside check
"""


class WeeklyError(Exception):
    """str(e) is the one actionable line."""
    def __init__(self, stage, msg):
        super().__init__(msg)
        self.stage = stage


def weekly_yaml() -> Path:
    return paths.home() / "weekly.yaml"


def load_settings() -> dict:
    p = weekly_yaml()
    d = {"to": None, "mail_command": None, "site_url": None, "checkout": "off", "ai_review": False}
    if p.exists():
        d.update({k: v for k, v in (yaml.safe_load(p.read_text()) or {}).items() if v is not None})
    if d["checkout"] is False:       # YAML reads a bare `off` as False
        d["checkout"] = "off"
    if d["checkout"] not in ("off", "review", "place"):
        raise WeeklyError("config", f"weekly.yaml: checkout must be off, review or place, not {d['checkout']!r}")
    return d


def _default_open_vons():
    from vons.client import Vons
    return Vons(login_if_needed=False)       # cron must not start an emailed-code login


def _default_checkout(mode):
    """(cfg, api) for vons.checkout, run by the caller."""
    from vons import checkout
    return checkout.load_config(), checkout.Api(_default_open_vons())


@dataclass
class Deps:
    """Everything with side effects, so tests can swap it."""
    open_vons: callable = _default_open_vons
    search: callable = None
    build_plan: callable = plan_mod.build_plan
    send: callable = notify.send
    checkout_run: callable = None            # (mode, out) -> response or None
    write_site: callable = None
    pause: float = 4.0
    today: callable = dt.date.today
    sync_orders: callable = None             # () -> None; default orders.safe_sync
    out: callable = print


def _checkout_run(mode, out):
    from vons import checkout
    cfg, api = _default_checkout(mode)
    if mode == "place":
        if cfg.get("tip") is None:
            raise WeeklyError("checkout", "checkout: place needs `tip:` set in ~/.config/vons/delivery.yaml (0 is fine)")
        return checkout.run(api, cfg, place=True, yes=True, out=out)
    return checkout.run(api, cfg, place=False, out=out)


def _record_order(plan, resp, warns):
    """The order just placed -> db `orders` (never raises: the order exists either way)."""
    try:
        items = [{"name": p.name, "qty": p.count, "bpn": p.bpn} for it in plan.shopping for p in it.products]
        if not orders_mod.record_placed(plan.week, resp, items):
            warns.append(f"order placed but no order number in the response; `mealprep orders sync` will link it to {plan.week}")
    except Exception as e:
        warns.append(f"order placed but not recorded ({e}); `mealprep orders sync` will link it")


def _stats_text(week=None, recipes=None) -> str:
    try:
        from . import stats
        s = stats.summary(week, recipes=recipes)
        return (s.get("text") if isinstance(s, dict) else str(s or "")).strip()
    except Exception:
        return ""


def explain(e: Exception) -> str:
    """One actionable line for an exception."""
    name = type(e).__name__
    if name == "NotSignedIn" or "signed-in" in str(e) or "vons login" in str(e):
        return "Vons session expired: run `venv/bin/python -m vons login` then re-run `mealprep weekly`"
    if isinstance(e, plan_mod.PlanError):
        return f"no plan: {e} (relax config targets, add recipes, or `mealprep plan --unskip`)"
    return str(e).splitlines()[0] if str(e) else name


def macros_lines(plan) -> list[str]:
    L = []
    for r in plan.recipes:
        L.append(f"- {r.name}{' [NEW trial, rate it with `mealprep rate`]' if r.trial else ''} (keeps {r.keeps_days} d{', freezes' if r.freezes else ''})")
        for p in r.people:
            s = p.serving
            L.append(f"    {p.eater}: {p.servings} servings, {s.get('kcal', 0):.0f} kcal, protein {s.get('protein_g', 0):.0f} g, "
                     f"net carbs {s.get('net_carbs_g', 0):.0f} g, fiber {s.get('fiber_g', 0):.0f} g")
    return L


def build_email(plan, check_lines, check_ok, settings, mode, stats_text="", checkout_lines=(), dry=False,
                warnings=()) -> tuple[str, str]:
    names = " + ".join(r.name + (" (NEW)" if r.trial else "") for r in plan.recipes)
    chk = "check OK" if check_ok else ("check not run" if check_ok is None else "CHECK FAILED")
    subject = f"Meal prep: {names}, ${plan.cost:.0f}, {chk}"
    url = settings.get("site_url")
    L = [f"Plan for the week cooked {plan.week}.", "", "Recipes:"] + macros_lines(plan)
    L += ["", f"Cart: {len(plan.shopping)} foods, planned ${plan.cost:.2f}" + (" (dry run, cart untouched)" if dry else "")]
    if plan.staples_needed:
        L.append("Staples to add by hand: " + ", ".join(plan.staples_needed))
    L += ["", "Check:"] + (["  " + c for c in check_lines] or ["  (not run)"])
    L += ["", "Cook-day phone page: " + (url or f"(no site_url in {weekly_yaml()}; run `tailscale serve --bg {paths.site_dir()}`)")]
    if checkout_lines:
        L += ["", "Checkout:"] + ["  " + c for c in checkout_lines]
    if stats_text:
        L += ["", stats_text]
    for w in warnings:
        L += ["", "Warning: " + w]
    L += ["", "What you need to do:"]
    if dry:
        L.append("  Nothing: this was a dry run.")
    elif mode == "place":
        L.append("  Nothing for the order: it was placed by `mealprep weekly`. Check the delivery slot above.")
    else:
        L.append("  Open the Vons app, check the cart, pick a delivery slot and place the order."
                 + (" (A dry-run checkout review is above.)" if mode == "review" else ""))
    return subject, "\n".join(L)


def run(args, deps: Deps | None = None) -> int:
    deps = deps or Deps()
    out = deps.out
    dry = bool(args.dry_run)
    settings = load_settings()
    mode = args.checkout or settings["checkout"]
    if mode == "place" and (settings["checkout"] != "place" or dry):
        if dry:
            mode = "off"
        else:
            raise WeeklyError("config", "--checkout place needs `checkout: place` in weekly.yaml")
    if dry:
        mode = "off"
    stage = "start"
    plan = None
    check_lines, check_ok, co_lines, warns = [], None, [], []
    try:
        stage = "plan"
        cfg = config_mod.load_config()
        everything = recipe_mod.load_all(include_unplanned=True)
        recipes = [r for r in everything if r.planned]
        week = args.week or history.next_cook_day(deps.today()).isoformat()
        rng = random.Random(args.seed) if (args.random or args.seed is not None) else None
        kw = {"search_fn": deps.search} if deps.search else {}
        kw["trial_pool"] = everything
        plan = deps.build_plan(cfg, recipes, week, pause=deps.pause, rng=rng, **kw)
        out(plan_mod.format_plan(plan))
        if not dry:
            history.record_plan(plan.week, [r.name for r in plan.recipes])
            plan_mod.save_plan(plan)

        stage = "cart"
        search = deps.search or foods_mod.live_search
        vons = None
        if dry:
            info = shop.resolve(plan, search, pause=deps.pause, strict=False)
            out("\n".join(shop.dry_run_lines(plan, info)))
        else:
            vons = deps.open_vons()
            if shop.fill(plan, vons, search, pause=deps.pause, log=out) != 0:
                raise WeeklyError("cart", f"cart fill failed; `mealprep cart --undo --week {plan.week}` removes what was added")

        if not dry:
            stage = "check"
            ok = check_mod.run(plan, vons, cfg, ai=bool(settings["ai_review"]), log=check_lines.append) == 0
            check_ok = ok
            out("\n".join(check_lines))
            if not ok:
                raise WeeklyError("check", "cart check failed (see below); fix with `mealprep check` / `mealprep cart --undo "
                                           f"--week {plan.week}` before ordering")

        stage = "site"
        recs = [recipe_mod.load(p.name) for p in plan.recipes]
        if dry:
            p = paths.ensure(paths.site_dir() / "dry-run.html")
            p.write_text(site_mod.render(plan, recs))
            out(f"wrote {p}")
        else:
            (deps.write_site or site_mod.write_site)(plan, recs)

        if mode in ("review", "place"):
            stage = "checkout"
            try:
                resp = (deps.checkout_run or _checkout_run)(mode, co_lines.append)
                if mode == "place":
                    _record_order(plan, resp, warns)
            except WeeklyError:
                raise
            except Exception as e:
                if mode == "place":
                    raise WeeklyError("checkout", f"checkout failed: {explain(e)}; cart is filled, finish in the Vons app")
                warns.append(f"checkout review failed: {explain(e)}")
    except Exception as e:
        line = explain(e)
        stg = getattr(e, "stage", stage)
        msg = f"mealprep weekly: {stg}: {line}"
        out(msg)
        _deliver(deps, settings, f"Meal prep FAILED at {stg}", msg + "\n\nNothing was ordered or paid."
                 + (f"\nThe cart may be filled for {plan.week}; `mealprep cart --undo --week {plan.week}` takes it back out."
                    if plan and stg in ("check", "site", "checkout") else ""), args, dry)
        return 1

    subject, body = build_email(plan, check_lines, check_ok, settings, mode, _stats_text(plan.week, [r.name for r in plan.recipes]), co_lines, dry, warns)
    _deliver(deps, settings, subject, body, args, dry)
    return 0


def _deliver(deps, settings, subject, body, args, dry):
    if args.no_email or (dry and not args.send_test):
        deps.out(f"\n--- email (not sent) ---\nSubject: {subject}\n\n{body}")
        return
    if args.send_test:
        subject = "[TEST] " + subject
    if not settings.get("to"):
        deps.out(f"email NOT sent: no `to:` in {weekly_yaml()}\n\nSubject: {subject}\n\n{body}")
        return
    ok, detail = (deps.send(subject, body, settings["to"]) if deps.send is not notify.send else
                  notify.send(subject, body, settings["to"], mail_command=settings.get("mail_command")))
    deps.out(f"email {'sent' if ok else 'NOT sent: ' + detail}: {subject}")


def nudge(args, deps: Deps | None = None) -> int:
    deps = deps or Deps()
    settings = load_settings()
    today = deps.today()
    (deps.sync_orders or orders_mod.safe_sync)()     # keeps the order <-> week table current; never raises
    try:
        from . import stats
        need = stats.nudge_needed(today)
    except ImportError:
        week = history.next_cook_day(today).isoformat()
        need = False if db.cook_sessions(week) else f"No cook session logged for {week} yet."
    except Exception as e:
        deps.out(f"mealprep weekly --nudge: stats failed: {e}")
        return 1
    if not need:
        deps.out("nudge: nothing to remind")
        return 0
    text = need if isinstance(need, str) else "You have not logged this week's meal prep yet."
    url = settings.get("site_url")
    body = text + ("\n\nPhone page: " + url if url else "") + "\n\nDone cooking? Rate it: `mealprep rate`."
    _deliver(deps, settings, "Meal prep reminder", body, args, False)
    return 0


def _cmd(args):
    try:
        weekly_yaml().parent.mkdir(parents=True, exist_ok=True)
        if not weekly_yaml().exists():
            weekly_yaml().write_text(TEMPLATE)
        return nudge(args) if args.nudge else run(args)
    except WeeklyError as e:
        print(f"mealprep weekly: {e.stage}: {e}", file=sys.stderr)
        return 2


def register(sub):
    p = sub.add_parser("weekly", help="plan -> cart -> check -> site -> (checkout) -> email the user")
    p.add_argument("--dry-run", action="store_true", help="no saves, no cart writes, no checkout; prints the email")
    p.add_argument("--random", action="store_true", help="weighted-random recipe pick")
    p.add_argument("--seed", type=int)
    p.add_argument("--week", help="cook date YYYY-MM-DD (default: the coming Sunday)")
    p.add_argument("--checkout", choices=("off", "review", "place"), help="override weekly.yaml (place also needs it there)")
    p.add_argument("--send-test", action="store_true", help="with --dry-run: really send the email, subject [TEST]")
    p.add_argument("--no-email", action="store_true")
    p.add_argument("--nudge", action="store_true", help="Sunday-evening reminder if stats.nudge_needed")
    p.set_defaults(func=_cmd)
