# mealprep (package conventions)

Design: `docs/design.md`. Run: `scripts/mealprep <command>` (sets PYTHONPATH, uses `venv/`).
Tests: `cd mealprep && ../venv/bin/pytest`.

Rules for every ticket, so parallel work doesn't collide:

- **Add a command by adding a module** `mealprep/<name>.py` with `register(subparsers)`:
  `p = subparsers.add_parser("cmd", help=...); p.set_defaults(func=handler)`; `handler(args)`
  returns an exit code or None. `cli.py` discovers modules itself; never edit `cli.py`,
  `__init__.py` or `paths.py` just to wire a command in. (`paths.py` may gain a new path function.)
- **Paths:** only through `mealprep.paths` (`paths.fdc_db()`, `paths.pantry_yaml()`, ...).
  Base dir is `~/.config/mealprep`, overridden by env `MEALPREP_HOME`.
- **Tests** live in `tests/test_<module>.py`. `tests/conftest.py` sets `MEALPREP_HOME` to a tmp dir
  for every test (autouse); `fdc_db` fixture gives a small FDC sqlite built from
  `tests/fixtures/fdc/`. No network, no live Vons cart in tests; record Vons responses as JSON
  under `tests/fixtures/`.
- `vons` is importable (`from vons.client import Vons`); `import mealprep` puts the repo root on the path.
- Nutrition API (`mealprep/nutrition.py`): `nutrients(fdc_id)` (per 100 g), `nutrients_for(fdc_id, grams)`,
  `to_grams(fdc_id, qty, unit)`, `search(query)`. `Nutrients` has kcal, protein_g, fat_g, carbs_g,
  fiber_g, sugar_g, sat_fat_g, `net_carbs_g`. Unit overrides: `mealprep/data/unit_overrides.yaml`
  (shipped) and `~/.config/mealprep/unit_overrides.yaml` (user, wins).
- Real FDC DB: `scripts/mealprep fdc-load` (idempotent; downloads are cached in `~/.config/mealprep/fdc/`).

## Config
Everything personal lives in `~/.config/mealprep/` (override with `MEALPREP_HOME`): `config.yaml` (eaters:
name, kcal, targets, servings_per_week; recipes per week), `weekly.yaml` (`to`, `mail_command`, `site_url`,
`checkout`, `ai_review`), `lint.yaml` (equipment/lint settings), `skills.yaml` (techniques you have practiced).
Each is created or optional; see the module docstrings in `config.py`, `weekly.py`, `lint.py`, `skills.py`.

## Cook-day phone page (`mealprep site`)

`scripts/mealprep site [--week YYYY-MM-DD]` reads the saved plan and writes one self-contained HTML
file (inline CSS/JS, no CDN, works offline once loaded) to `~/.config/mealprep/site/<week>.html`, and
a copy to `site/index.html` (the bookmarked URL). Code: `mealprep/site.py` + `mealprep/site_template.html`.
Progress, ticked items, timers and weights live in the phone's localStorage, keyed by week.

Serve it on the tailnet (run by hand; the tool never touches tailscale config):

    tailscale serve --bg ~/.config/mealprep/site

then bookmark the `https://<machine>.<tailnet>.ts.net/` URL it prints (`tailscale serve status` shows it,
`tailscale serve --https=443 off` stops it).

Extension points for later tickets: each step in `build_data()` has a `details` HTML string (shown in a
"How and why" block when non-empty), the page has a `#banner` slot (`data.banner`) for the
practice-of-the-day, and `#after-cook` in the finish section for a post-cook rating form.

## Paper recipe cards (`mealprep recipes-pdf`)

`scripts/mealprep recipes-pdf [--week YYYY-MM-DD | --last-order] [--out PATH]` (`--last-order`: sync orders, then print the
week of the most recent meal-prep order) writes one page per planned recipe (the plan's
scaled amounts, steps, per-serving macros) to `~/.config/mealprep/print/<week>.pdf` via headless Chrome.
Print it. Code: `mealprep/printout.py`.

Steps print as a table: each row lists the ingredients that step brings in (amounts there, bold names in the
text), grouped under the steps' optional `phase:` heading (e.g. `Prep`, `Cook (high heat)`, `Pack`). A split
ingredient is written as a share in the step text: `a quarter of the {soy sauce}`, `half the {peanut oil}`, then
`the rest of the {peanut oil}` (or a plain repeat mention) lists what earlier steps left (`printout.step_uses`).

## Which Vons order is which week (`mealprep orders`)

The db table `orders` (order number, week or NULL, date, items, `matched_by`) links each Vons order to its meal-prep
week, so "the meal prep we last ordered" is `db.latest_meal_prep_order()`. `mealprep orders` lists them (newest first,
`-n`, `--week`); `mealprep orders sync` downloads new order emails (`vons.history.export`; API orders too if the Vons
session is live, else Gmail only) and links each unrecorded order to the week whose cart products (`cart_changes`
net adds, else everything ever added, by bpn or normalized name) it contains >= 50% of (min 2), within the plan's
creation date - 1 day .. cook date + 1 day; no match records week NULL (re-tried on later syncs). `orders link ORDER
WEEK` overrides (`WEEK none`: not meal prep). `weekly --checkout place` records its order at placement
(`placed-by-mealprep`); `weekly --nudge` and `recipes-pdf --last-order` sync first, failures ignored. Code: `mealprep/orders.py`.

## Delivered amounts and rescaling (`mealprep rescale`)

    scripts/mealprep rescale [--week W] [--order N] [--email-file F] [--apply] [--use-all] [--max-up 1.5]

The Vons order API has no weights; the "Your order has been delivered!" email does (`orders sync` saves it under
`~/.config/vons/history/emails/`). `rescale` finds that email (default: the order linked to the week, else the latest
meal-prep order), reads each line's delivered grams (weighed `Pkg. Wt.` / `1.62 LB @` > size in the name x qty >
the plan's `unit_g`), maps lines to the plan's shopping items by product name (a "Substituted with" line maps back to
the product that was planned) and prints expected / delivered / needed per food (SHORT flagged). Parsing helpers:
`vons/receipts.py` (`order_number`, `delivered_grams`, `parse_substitutions`).

Rules: the driver is each recipe's main protein food (`protein.py`). available = delivered + stock (`have_g`);
needed = planned grams. Within 5%: nothing. Short: every food of the recipe x (available / needed), servings per eater
= max(1, round(n x f)), container size and per-serving macros adjusted so the total food is f x the original,
shopping `grams` follow. Surplus: no change (extra reported as leftover) unless `--use-all`, which scales up to
at most `--max-up`. Recipes sharing the food: non-main uses are reserved first. Other foods that arrived short
(or would now be) print as "only X g of Y g; use all of it"; they are not rescaled.

Without `--apply` it only prints. `--apply` saves `plans/<week>.orig.json` once (never overwritten; reruns rescale
from it, so they are idempotent), saves the rescaled plan with a `rescaled: ...` note (shown as a banner on the phone
page and a line on each paper card), rewrites the site page; re-print with `mealprep recipes-pdf --week W`.
Code: `mealprep/rescale.py`.

## Protein variety

`mealprep/protein.py`: `main_protein(recipe) -> str` ('chicken', 'beef', 'pork', 'turkey', 'soy', 'eggs', 'fish',
'legume', ...), derived from the protein component that supplies the most protein (meat outranks beans);
a `main_protein` attribute overrides. Score terms in `plan.py`: `protein_last_week` (recipe) and
`protein_same_week` (pair), weights in `config.yaml`: `protein_variety: {same_week: 8, last_week: 6}`.
`pick` prints `protein:` per recipe; `plan` prints it after the recipe name (`PlannedRecipe.protein`).

## Rating what you cooked (`mealprep rate`)

`mealprep rate <recipe> --taste N --repeat y/n --difficulty N --held-up y/n --notes ...` (no flags on a
terminal: interactive). Rate right after cooking and again after eating; rows merge per week. The phone
page's end-of-session form makes an `MP1:...` code: `mealprep rate --paste 'MP1:...'` (offline, no server).
Plan score: favourites recur outside the recent window, low taste is down-weighted, would-not-repeat is
excluded unless pinned; notes print as "last time: ..." in `mealprep plan`. Code: `mealprep/rate.py`.

## Weekly run + email (`mealprep weekly`)

    scripts/mealprep weekly [--dry-run] [--random|--seed N] [--week D] [--checkout off|review|place]
    scripts/mealprep weekly --nudge

Plan (scored, or weighted-random with `--random`/`--seed`) -> `mealprep cart` fill (idempotent) -> `check` ->
`site` -> optional `vons checkout` -> email the user (via the `mail_command` in weekly.yaml, `mealprep/notify.py`).
Subject like `Meal prep: <recipes>, $43, check OK`; body has recipes + macros, cart summary, check results,
phone-page link, `stats.summary()` text and what to do (place the order and pick a slot in the Vons app, unless
checkout placed it). The first failing stage stops the run with one actionable line, printed and emailed
("Meal prep FAILED at <stage>"). Vons login is never started from cron: an expired session is the failure
line "run `vons login`".

`--dry-run`: plans in memory (nothing saved, history untouched), read-only product search, no cart write,
no check, no checkout, writes `site/dry-run.html`, prints the email. `--send-test` sends it once with `[TEST]`.
`--nudge`: Sunday-evening reminder, emailed only when `stats.nudge_needed` says so (optional).

Settings: `~/.config/mealprep/weekly.yaml` (created on first run): `to` (required to send email; no default), `mail_command` (optional; called as `<cmd> send --to X --subject S --body-file F`; if unset the email is only printed), `site_url` (the tailnet URL from
`tailscale serve`, see above), `checkout` (`off` default | `review` | `place`), `ai_review`. `place` really
orders: it needs `checkout: place` here AND `checkout.tip` in `~/.config/vons/delivery.yaml`;
`--checkout place` alone is refused, and `--dry-run` never checks out.

Schedule: run `mealprep weekly` from cron or a systemd timer, e.g. weekly. `--nudge` (Sunday-evening reminder, emailed only when `stats.nudge_needed` says so) is optional and not needed for the weekly run.

## Drafting recipes from a brief (`mealprep draft`)

    scripts/mealprep draft ["idea"] [--cuisine C] [--protein P] [--technique T] [--avoid RECIPE ...] [--notes N] [--model M] [--out DIR]

Any one field is enough. `--avoid` takes existing recipe names (repeatable); a library recipe's ingredients
are shown to the model so it does not write a near-duplicate. The prompt states the real constraint (reheats
well on day 3-4) and has no preferred cut. Macros never come from the model (FDC in code). Code: `mealprep/draft.py`.

Python entry point for batch generation (`mealprep generate`):

    from mealprep.draft import Brief, draft_from_brief
    path = draft_from_brief(Brief(cuisine="Thai", protein="pork loin", technique="sous-vide", avoid=["bulgogi"]),
                            out_dir=None, model=None, force=False)   # -> Path of the draft yaml

Raises `recipe.RecipeError` (empty brief, quota/CLI/model failure, invalid recipe) or `FileExistsError`; never
exits. Model: `model=` arg / `--model`, else env `MEALPREP_DRAFT_MODEL`, else `draft.MODEL`
(a cheaper model for big batches, e.g. `claude-sonnet-5-5`). Not in `config.yaml` (no key there yet).

## Recipe status and batch generation (`mealprep generate`)

`status:` on a recipe yaml is `candidate | trial | library | retired` (absent = `library`). Only `library`
recipes are planned or picked: `recipe.load_all()` leaves the others out (pass `include_unplanned=True` for
the filter/lint), `plan.prepare_selection` drops them again, `Recipe.planned` is the test. Promote a candidate
by hand (edit `status:` to `library`) or let the trial slot do it (next section).

    scripts/mealprep generate [-n 5] [--dry-run] [--protein P] [--cuisine C] [--technique T] [--model M]

Counts the library by main protein / cuisine tag / technique, drafts the emptiest cells (`draft_from_brief`, one
Claude call each) into `~/.config/mealprep/generate_staging/`, runs `generate.evaluate`, moves survivors to
`recipes/` with `status: candidate` and rejects to `recipes/rejected/` with a `# REJECTED <date>: <reasons>`
header. Every outcome goes to `~/.config/mealprep/generate_log.jsonl`; a cell with a rejected outcome is not
proposed again. `--dry-run` prints briefs only.

Reusable filter: `generate.evaluate(path_or_recipe, library, cfg, *, db=None) -> Verdict(ok, reasons, metrics)`
(batch URL import calls the same function). Checks: parses; no UNMAPPED/QTY draft flag, all foods FDC-mapped;
`sanity.check_grams`; `solve()` feasible with max component deviation <= `MAX_DEVIATION` (0.25); `keeps_days
>= 3`; not a near-duplicate (ingredient Jaccard >= 0.6 and same main protein). Lint hook: add reasons from a
`mealprep/lint.py` defining `checks(recipe, library, cfg) -> list[str]`, or `generate.CHECKS.append(fn)`.

## Batch URL import (`mealprep import --starter | --from-file urls.txt`)

    scripts/mealprep import --starter            # the curated list, mealprep/data/import_sources.txt (~50 test-kitchen URLs)
    scripts/mealprep import --from-file my.txt [--delay 1.0]

Network fetches only, no LLM (without `--adapt`). Fetched pages are cached in `~/.config/mealprep/import_cache/`, so
reruns after a parser fix don't hit the sites. For each URL (one at a time, `--delay` seconds apart): `build_recipe`,
set `source_kind: tested`, then the same `generate.evaluate` filter and
staging -> `recipes/` (`status: candidate`) or `recipes/rejected/` (`# REJECTED ...` header) move as `generate`.
Outcomes go to `generate_log.jsonl` with cell `import|<url>` and `"source": "import"`; a URL already logged or already
a recipe's `source` is skipped, so reruns are idempotent (fetch errors are not logged and retry). Same title from a
second site gets a `-<host>` file suffix. The importer wraps the first mention of each component in a step as
`{food}` (else adds a leading "Gather" step) and drops no-amount lines (garnish, "rice, to serve"), listing them in
`notes`. Page recipes are written for other diets, so many fail the target/fiber/veg solve: that is the filter working.

**Amount parsing** (the "implausible amounts" rejections of the first 50-URL run): `convert` reads `15 ounce can`,
`2- 15-ounce cans`, `2 (14 oz) cans` as count x weight-per-container from the line text (the parser glues the weight
onto the unit and drops it); `1 inch` ginger = 5 g; bare counts FDC has no portion for use typical grams per food
(olive, star anise, cinnamon stick, chilies...); a household volume with no FDC portion converts at 1 g/ml with a
`CHECK` note instead of falling to an assumed 1 g; chilli/chile words search hot peppers (not chili-con-carne soups).
`sanity.py` bands are for the whole batch: secondary proteins (bacon, an egg, 2 oz lentils) may be 30 g+, a pinch of
a spice 0.05 g+, stock/water up to 3 kg.

    scripts/mealprep import --starter --adapt [--model M]     # one LLM call per URL (plan quota)

`--adapt`: the parsed page recipe goes to the draft model as a base (`draft.Brief.base`/`base_url`: "keep the dish,
technique and flavour; adjust protein, carb and veg amounts and swaps to hit the targets"), the model's ingredients are
re-mapped to FDC in code, and the result goes through the same `generate.evaluate` filter. Survivors carry
`source: <url>` and `source_kind: tested-adapted`; log cell `adapt|<url>` (a plain import of the same URL doesn't skip
it). A model/quota failure is an unlogged error (retried next run); a quota error stops the batch.

## Quality lint (`mealprep lint`)

`mealprep/lint.py` plugs into `generate.evaluate` through `checks(recipe, library, cfg)` (reject-severity
findings only); `mealprep lint [recipe ...]` prints rejects and warnings for the library and candidates.
Rules: `fish_keeps` (fish/shrimp keeps_days <= 2), `crisp` (fried/breaded/crispy steps unless tagged `crisp-ok`),
`hands_on` (total <= 75 min), `equipment` (step `uses` or appliance named in text not in config `equipment`),
`unused_component` (no step references it), `no_steps` (warn), `unlisted_food` (warn: a step names garlic, cumin, ...
that is not a component), `unseasoned_veg` (reject: every vegetable and starchy carb - potato, sweet potato, rice, quinoa,
barley - needs a step that mentions it, as `{food}` or a group phrase like "the vegetables"/"everything", AND names a real
seasoning component: spice, herb, garlic/ginger/shallot/scallion/chili, lemon/lime/vinegar or a sauce/condiment; salt, pepper,
oil, butter, sugar and stock don't count; onions, herbs, tomato products and legumes are exempt; `mealprep draft` is
prompted to season every veg/starch this way). Settings: `max_hands_on_minutes`, `max_fish_keeps_days`, `severity: {rule: reject|warn|off}`,
read from `~/.config/mealprep/lint.yaml` (and a `lint:` mapping on cfg once config.py carries one; config.yaml rejects
unknown top-level keys today, so use lint.yaml). Details in `docs/design.md`.

## Trial slot and recipe lifecycle (`mealprep library`)

Every `trial_every_weeks`th week (`config.yaml`, default 2, 0 = off; counted from the calendar, no stored
state) one of the week's recipes is a **trial**, drawn from `status: candidate|trial` (`plan.rank_trials`):
recipes already on trial first (one more go), then `source_kind: tested` / `tested-adapted` imports (when the recipe has that
key), then the emptiest protein/cuisine/technique cells of the library (`generate.coverage`), then name.
With `recipes: 1` a trial week is the whole week. A trial that lacks equipment or mapped foods is skipped
with a note; one that can't be planned drops out and the plan is rebuilt without it. User pins always win.
`plan`, `pick`, the email subject/body and the phone page (banner + rating card) mark it "NEW, rate it";
`PlannedRecipe.trial` carries it in the saved plan.

Rating a candidate/trial recipe (`mealprep rate`, or `--paste`) moves it, from that week's merged answers:

| rating | new status |
|---|---|
| taste >= 4 and repeat=y | `library` (`status:` line rewritten) |
| repeat=n or taste <= 2 | `retired`: file moves to `recipes/archive/` (never deleted) |
| anything else rated | `trial` (one more go) |
| no taste and no repeat | unchanged |

Library recipes never change status by rating (they are skipped by the existing would-not-repeat rule).
`recipe.set_status(name, status)` does the file edit (other text and comments untouched).
`scripts/mealprep library [--list]` prints counts by status and main protein (archive counted as retired).

## Shoppable and cookable candidates (`generate.evaluate`)

`evaluate` (used by `generate` and `import`) also rejects candidates the cart and phone page can't use:
- **Shoppable:** `foods.ensure_mapped(components)` - every non-staple food needs a foods.json entry. A new one is
  auto-mapped with a read-only Vons search (`foods.auto_map`: query = name minus descriptors, every content word must
  appear in a product name, at least one in-stock product with a known weight, fdc = the recipe's) and remembered in
  the user foods.json. Auto specs exclude frozen and precut products (`foods.FRESH_EXCLUDE`: frozen, diced, sliced,
  shredded, riced, florets, ...) unless the recipe's food name itself says so ("peas frozen", "tomatoes diced canned"). No product found (e.g. lamb leg, which Vons doesn't sell) rejects with
  `no Vons product mapping for: X`. Env `MEALPREP_OFFLINE=1` (set by tests) disables the search.
- **Cookable:** `techniques.tag_file(path)` writes `technique:` onto untagged steps from keyword rules
  (`techniques.infer`: earliest-matching rule wins); at least half the steps must end with a known technique.

## Swapping a week's recipe (`mealprep swap`)

    scripts/mealprep swap korean-beef-bowls [--out OLD] [--week W] [--no-cart] [--fill]

Replaces the week's recipe (`--out` names which one when the week has 2) in the pins, the saved plan and the
Vons cart, in one step (code: `mealprep/swap.py`). It plans first (on failure the old pins come back and nothing
else changes), resolves the new shopping list, and only then runs `cart --undo` for the old fill and fills the
new plan, so a failed search never leaves the cart half-done. The cart is touched only if the week had been
filled (`--fill` fills anyway). Never checks out. A candidate/trial recipe may be swapped in (or `plan --pin`ned):
it plans as that week's trial. To just take a week's ingredients back out: `mealprep cart --undo --week W`.
`plan --pin` adds to a week's pins (two pins on a 1-recipe week is an error); `history.set_pins` replaces them.

## Food preferences in code

- **Red onion over yellow** (`foods.PREFERRED_ONION`): `foods.lookup` resolves any bulb onion name (onion, yellow/white
  onion, "shallot or yellow onion") to the `red onion` spec. Green onions, powder, pearl, fried, minced etc. keep their own.
- **Garlic is a jar staple**: the `garlic` spec pins Signature FARMS minced garlic (8 oz, then 32 oz), bought only when
  `mealprep pantry low garlic`; while `garlic: ok` in the pantry, recipes buy no garlic.
- **Staples match through aliases**: `plan.resolve_foods` checks the pantry by the food name and by its foods.json key,
  so `garlic raw` / `garlic cloves` count as the `garlic` staple.
