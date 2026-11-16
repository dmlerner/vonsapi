# Meal prep Sunday: design

Status: package scaffold + FDC loader/unit-to-gram built (2026-10-29); the rest is design only.
Code conventions for contributors (register(), paths, MEALPREP_HOME, tests): `../README.md`.

## Goal

Every Sunday, produce a cooking plan and a Vons cart for one batch of prepped meals:

- **Defaults (all configurable):** 4 servings per person per recipe, 1–2 people, 1–2 recipes
  (4–16 servings), about 600 kcal each, high protein, low glycemic load, vegetable in every serving.
  Targets are in [Nutrition targets](#nutrition-targets).
- **Output:** the recipes, amounts scaled to the batch, a shopping list minus what's already in
  stock, and that list put in the Vons cart. The user places the order; this never touches checkout.
- **Staples:** keep track of what we have, so the plan doesn't buy olive oil every week.

## Nutrition targets

Fixed parts of the day (example): a daily protein shake and a serving of yogurt cover a fixed share of
the day's protein; a prepped meal covers one meal on 4 days a week, eaten whenever in the day.

Defaults per prepped serving (`config.yaml`, can be overridden per person):

- **kcal** 600 ± 5%.
- **Protein** ≥ 45 g, aiming for 50 (about a third of the calories); the rest of the day needs
  only a modest amount more.
- **Carbs.** Both the amount and the kind are capped: net carbs ≤ 35 g, fiber ≥ 8 g, added sugar
  ≤ 6 g. Carbs come mainly from vegetables, legumes and intact whole grains (farro, barley, brown
  rice) rather than white rice, pasta or bread. Sweet sauces (teriyaki, gochujang, BBQ) get a
  smaller amount or a sugar-free swap. The solver treats these as hard constraints, not
  preferences.
  FDC's generic foods (Foundation, SR Legacy) have no added-sugar field, so **added sugar is
  counted as the total sugar of the sauce and condiment components** (from the product label or
  FDC Branded) and as zero for whole foods. That is what we want to cap anyway.
- **Saturated fat** ≤ 10 g.
- **Vegetables** ≥ 150 g per serving, raw weight as listed in the recipe.
- **Second person:** their own kcal target; the protein floor, carb cap and the other limits
  scale with it (default: the first eater's targets × their kcal / 600, each overridable). It's the same
  recipe, so the per-serving check runs once per person on the same batch. Container weights
  per person come from weighing the cooked food, see [Portioning](#cook-day-phone-view).

## Prior art

Earlier attempts drove vons.com through screenshots and OCR and died on the bot wall; vonsapi now has a real API client, so none of that carries over except the inventory model (name, category, confidence that it's in stock) and the "avoid repeats in the last N days" selector.

## Main decision: where recipes come from

| option | pros | cons |
|---|---|---|
| A. LLM writes recipes every week | zero curation, endless variety | macros are guesses (LLMs are often off by 20–40%), not reproducible, against this repo's no-AI-in-the-loop rule |
| B. API (Spoonacular, Edamam) | nutrition included | free tiers are tiny (Spoonacular 50–150 points/day, sources disagree), results are mostly not meal-prep shaped, needs a network and a key |
| C. Bulk dataset (RecipeNLG 2.2 M, Food.com) | local, huge | license unclear, no reliable nutrition, mostly desserts and junk for this filter, needs heavy cleaning |
| **D. Our own small recipe library, nutrition computed locally** | deterministic, accurate macros, reuses what we liked | someone has to add recipes |

**Recommendation: D, with cheap ways to add recipes.**

- Recipes live as plain files in `mealprep/recipes/*.yaml`, one per recipe (format below).
- Ways to add one:
  1. `mealprep import <url>`: `recipe-scrapers` (MIT) reads the schema.org JSON-LD that almost
     every recipe site has, and `ingredient-parser-nlp` (MIT) turns "1 1/2 lb boneless chicken
     thighs, trimmed" into quantity, unit and food.
     `mealprep import --starter` / `--from-file` batch-imports URLs (curated list in `mealprep/data/import_sources.txt`),
     runs each through the `generate` filter and keeps survivors as `status: candidate` with `source_kind: tested` (human-tested for taste).
     `--adapt` first has the draft model adapt each page recipe to the macro targets (keep the dish, change protein/carb/veg amounts and swaps); code re-maps FDC and verifies, survivors are `source_kind: tested-adapted`.
  2. `mealprep draft "<idea>"` (or a brief: --cuisine/--protein/--technique/--avoid/--notes): an LLM may write a *draft* file once. A human keeps or deletes it.
     This is authoring, not planning: once it's a file, its macros come from the nutrition DB,
     not from the model. That keeps "hope AI is good at this" to the one place it's cheap to check.
  3. By hand.
  4. `mealprep generate`: batch version of 2. Fills the emptiest protein x cuisine x technique cells, filters
     drafts deterministically (`generate.evaluate`: FDC-mapped, sane grams, solvable within 25% deviation,
     keeps >= 3 days, not a near-duplicate) and keeps survivors as `status: candidate` (never planned until a
     human promotes them to `library`); rejects go to `recipes/rejected/` with the reason. See `../README.md`.
  5. Trial slot: every 2nd week (`trial_every_weeks`) one planned recipe is a candidate, marked NEW; rating it
     graduates it to `library` (taste >= 4 and repeat) or retires it to `recipes/archive/` (repeat=n or taste <= 2).
- Start with about 15–20 recipes. With 2 recipes a week and no repeats inside 3 weeks, that's enough.

## Nutrition: local USDA database

- **USDA FoodData Central** bulk CSVs (public domain / CC0): Foundation Foods + SR Legacy
  (about 8k generic foods, good macros). Load once into `~/.config/mealprep/fdc.sqlite`.
  Branded Foods (about 400k products, with UPCs) is optional and lets us match exact Vons products.
- **Open Food Facts** dump (ODbL) is a fallback for branded items if FDC Branded misses them.
- Each recipe ingredient maps to an FDC id once. The mapping is remembered in the recipe file,
  so it's fuzzy-matched once and then fixed, like `subs.json` in vonsapi.
- Unit to gram conversion uses FDC's portion table ("1 cup chopped" = 91 g) and a small
  override file for things like "1 medium onion".

## Hitting the macros: scale components, don't just multiply

A meal-prep recipe is really a few **components**: protein, vegetable, an optional carb, and
sauce/fat. Each recipe file lists them with a min/max range and a ratio.

```yaml
name: Korean beef bowls
servings_basis: 4
keeps_days: 4          # quality in the fridge, not just safety
freezes: true
components:
  protein:
    - {food: 93% lean ground beef, fdc: 173110, qty: 2 lb, scalable: true}
  veg:
    - {food: broccoli florets, fdc: 170379, qty: 1.5 lb, scalable: true, min_g_per_serving: 150}
    - {food: shredded carrot, fdc: 170393, qty: 1 cup}
  carb:
    - {food: brown rice, dry, fdc: 169703, qty: 3/4 cup, scalable: true, optional: true}
  sauce:                 # scales_with: protein (the default for sauce)
    - {food: soy sauce, fdc: 174277, qty: 1/3 cup}
    - {food: gochujang, qty: 1 tbsp}     # counts toward added sugar
    - {food: sesame oil, qty: 1 tbsp}
    - {food: garlic, qty: 4 clove}
steps:                 # structured so two recipes can be interleaved, see Cook-day view
  - {id: rice, do: "Start {brown rice} in the rice cooker", minutes: 45, hands_on: 2}
  - {id: veg, do: "Toss {broccoli florets} with oil, roast", minutes: 20, hands_on: 5, uses: {oven: 425}}
  - {id: beef, do: "Brown {93% lean ground beef} in the big skillet", minutes: 10, hands_on: 10}
  - {id: sauce, do: "Stir in {soy sauce}, {gochujang}, {sesame oil}, {garlic}", minutes: 3, after: [beef]}
  - {id: pack, do: portion, after: [rice, veg, sauce]}
tags: [asian, beef, bowl]
source: https://...
```

The unknowns are the amounts of the scalable components. Everything else scales with the batch
(`servings_basis` → servings), except sauce, which follows the protein it coats (`scales_with`),
so a recipe scaled up isn't under-sauced. The amounts come in two kinds, and the solver treats
them differently:

- **Whole packages:** anything bought for this batch in a fixed pack (meat, poultry, tofu, canned
  beans). The amount is a whole number of packs of one specific Vons product. You buy whole
  packages and the recipe is scaled to use them up; that is what makes it meal prep rather than
  recipe browsing. When the ratios can't absorb a whole pack, the rest goes to stock (below).
- **Continuous:** pantry staples (rice, oil, spices) and loose or weighed produce. These absorb
  the rounding that whole packages force.

**How far an amount may move (`flex`).** Each scalable or packaged component may sit within
±`flex` of its recipe amount *at the batch scale* (so the dish keeps its proportions; the whole
batch scaling up is not a deviation). Default ±30% (`DEFAULT_FLEX` in `solve.py`); a recipe
overrides it per ingredient with `flex: 0.5` (= ±50%, range 0 to 3; `0` pins it to the batch
scale). Sauce stays locked to what it `scales_with`. The plan reports deviation per component, the
largest single one (`max_deviation`), and their sum (`ratio_deviation`), all measured against the
batch-scaled recipe amount, so "-30% tofu, +21% edamame" reads as 30% max, not a vague 51%.
Set `flex` in a recipe only when it is infeasible under the default.

The packaged choices are few (1–3 components, a handful of candidate products each, 1–4 packs),
so the solver **enumerates every packaged combination** instead of solving once and rounding.
For each combination it sets the continuous amounts with a tiny linear program
(`scipy.optimize.linprog`: minimize deviation from the recipe's original ratios), checks the
hard constraints per serving and per person (kcal ± 5%, protein ≥ target, net carbs ≤ cap,
fiber, added sugar, saturated fat, veg ≥ minimum), and ranks the survivors by ratio deviation,
then by cart cost ([Cart price optimization](#cart-price-optimization)). Product and amount are
decided in one pass, with the FDC entry of the product actually chosen (90% lean, not 93%), so
there is no "pick, re-run, re-pick" loop.

If nothing survives, the plan names the constraint that fails and by how much, shows the nearest
combination, and stops; it never relaxes a constraint silently. Leftover from a pack (the 3 lb
value pack when 2.3 lb were needed) is added to `pantry.yaml` stock by `mealprep cooked`, so
next week's plan can use it up.

## Weekly plan

- Config: `eaters` (name, kcal, servings per week; default 4) and `recipes` (1 or 2). Two
  recipes for one person means 2 + 2 servings, not 8, unless asked for.
- Picking recipes follows fixed rules, no AI. The score adds up: preferred proteins, not cooked
  in the last N weeks, shares perishables with the other recipe (one bunch of cilantro, two
  recipes), and uses what's already in stock. Protein variety: each recipe's main protein is derived from its foods
  (`mealprep/protein.py`; optional `main_protein:` override); a penalty applies when both recipes of a week
  share one and when a recipe's protein was cooked last week (`protein_variety` in `config.yaml`). Pinned picks and skips are remembered in
  `~/.config/mealprep/history.json`.
- `mealprep plan` prints the recipes, macros per serving, a day-by-day eating order, and the
  shopping list. It also writes the phone view.

## Keeping it a week without freezing

USDA/FDA guidance for cooked leftovers is **3–4 days at ≤ 40 °F**. Cooking on Sunday makes Monday
day 1 and Thursday day 4, which is the edge. Four servings per person per week fits without a
freezer, given these rules:

- **The eating window is Sunday evening through Wednesday or Thursday,** at any time of day.
  The plan prints which container to eat on which day.
- **Every recipe has `keeps_days`** (quality, ≤ 4 for safety). Braises, chili, curries, stews,
  shredded or ground meat, and roasted root vegetables hold up best. Chicken breast is safe but
  dries out, so thighs are preferred. Fish and shrimp are 2–3 days, so they get eaten first or
  skipped. Crisp green vegetables go soft, so sturdy vegetables (cabbage, peppers, green beans,
  roasted roots) are preferred, or a raw component gets added on the day.
- **The planner orders servings by keeping time** (shortest first). If a serving would land past
  its recipe's `keeps_days`, the plan is refused, unless the recipe `freezes: true`; then just
  those containers are marked "freeze, move to fridge the night before". In practice that only
  happens when one person gets more than 4 servings a week.
- **Fast cooling is a cook-day step:** shallow containers, in the fridge within about an hour,
  and the fridge at 37 °F. Sauces and crunchy toppings are packed separately so they don't make
  things soggy.

## Cook-day phone view

`mealprep site` writes one static HTML page per week to `~/.config/mealprep/site/`. A home machine
serves it on the tailnet (`tailscale serve`), so the phone opens one bookmarked URL. No server
framework and no third-party host. It keeps working offline once loaded.

- **One step at a time:** big text, a big Done button, and a dimmed "next up" below. No
  scrolling through a wall of instructions.
- **"Get out" checklist first:** the equipment and every ingredient with its amount already
  scaled. Shopping-list items are ticked off here too.
- **Two recipes interleaved:** steps carry `minutes`, `hands_on`, `after` and `uses` (oven
  425 °F, big skillet). A small scheduler for one cook fills the passive gaps ("rice is going,
  now roast the veg"). It catches equipment clashes, such as two oven temperatures at once.
- **Timers:** they start with one tap, run as chips at the top ("Oven 12:04"), and buzz and
  vibrate at zero. A screen wake lock keeps the phone awake.
- **Progress:** a progress bar and an estimated finish time.
- **Cleanup** is slotted into the passive gaps as steps.
- **Portioning by weight:** the solver knows raw weights, not cooked ones (rice gains water,
  meat loses it), so the pack step asks for the weight of what's in the pot (tare the container)
  and splits it in proportion to each person's kcal: "Alex 4 × 430 g, guest 4 × 360 g".
  Anything packed separately (sauce, toppings) is weighed and split the same way. Then cooling,
  labels, and the day-by-day eating order.
- **Ingredient names in a step become amounts:** `{soy sauce}` renders as "80 ml soy sauce".
- **Your place survives** a reload or a locked phone (localStorage). The page is one file with
  its CSS and JS inline, no CDN, so it works offline once loaded.

Mealie and Tandoor have a cook mode, but neither interleaves recipes or runs timers like this,
so we don't need them for this part.

## Staples / inventory

Keep it simple, as one local file: `~/.config/mealprep/pantry.yaml`.

```yaml
staples:            # always assumed in stock unless marked out
  olive oil: ok
  soy sauce: low    # low → goes on next list
  cumin: ok
stock:              # perishable or countable, with dates
  - {food: chicken thighs, qty: 2 lb, where: freezer, added: 2026-10-20}
```

- After the user places the order, `mealprep received` marks bought items as in stock. It can
  read the Vons order through `vons order <n>`, so nothing is typed.
- After cooking, `mealprep cooked` subtracts what the plan used and adds pack leftovers to stock.
  Staples stay "ok" until marked low by hand. Guessing depletion from purchase cadence (vonsapi
  `history.py` knows it) is a later refinement, if marking by hand turns out to be a chore.
- `mealprep pantry` edits by hand: `pantry low soy sauce`, `pantry out cumin`.
- **Grocy** (MIT, self-hosted, has a REST API and barcode scanning) is the upgrade path if we
  want real quantities and expiry tracking. It isn't worth running at the start: it's one more
  server, and spices don't need gram-level tracking.

## Vons integration

- Each food maps to one of two things in `~/.config/mealprep/foods.json`:
  - **pinned:** one product id (bpn), or a ranked list of acceptable ones, for things where the
    product matters (nice cheese, Fage 2%, a particular hot sauce). Price plays no part here.
  - **commodity spec:** a description that the cheapest match fills each week (see below). This
    is only for things where any matching product is as good as another: plain cuts of meat and
    poultry, eggs, fresh vegetables, rice, dried or canned beans, canned tomatoes and similar.
- `mealprep cart` reads the cart first, then `Vons().set_qty(bpn, existing + n)` for each item:
  the usual order may already have Fage in it, and `set_qty` sets rather than adds. What it added
  is recorded per week in `history.json`, so running it twice changes nothing and
  `mealprep cart --undo` takes exactly those quantities back out. Nothing is written until every
  item has a product. This changes the live cart, so it says so first. No checkout.
- Out of stock: a pinned item goes through `vons oos --swap` (closest match). A commodity spec
  needs nothing, since its candidates are already filtered to in stock for delivery.
- The search API has no nutrition fields (checked 2026-10-29), so nutrition always comes from FDC.

## Cart price optimization

**The principle:** we eat what we want. Recipes and ingredients are chosen for taste and macros,
never for price, and quality items (cheese and the like) are bought as pinned. Price only decides
*which product* fills a slot when the options really are interchangeable. Thirty kinds of 93%
lean ground beef or a pound of broccoli crowns don't need brand loyalty, and their prices move
around week to week.

Checked 2026-10-29: each `vons.direct` search result has `price`, `basePrice` (on sale when
`price < basePrice`), `pricePer` + `unitOfMeasure` (OZ / LB / EA), `sellByWeight` (`I` = fixed
item, `P` = prepacked by weight, `W` = weighed at the counter), `averageWeight` and `itemSizeQty`.
That's enough to shop by unit price.

A commodity spec looks like this:

```yaml
ground beef lean:
  query: [ground beef 93% lean, ground beef 90% lean, ground beef 96% lean]
  shelf: Ground Beef
  accept: {lean_pct: [90, 96]}       # parsed from the name
  exclude: [patties, seasoned]       # wrong form, not lower quality
  unit: lb
broccoli:
  query: [broccoli crowns, broccoli florets]
  exclude: [steam, seasoned]
  unit: lb
```

- **Candidates:** the spec's queries, kept only if they're in stock for delivery, on the expected
  shelf, and not a wrong form. Organic vs. not is ignored: an organic product is just another
  candidate and wins when it's the cheapest.
- **Cost of the amount needed, not just unit price.** The cost term in the solver's ranking is
  the price of the whole packs actually bought (one product, or two pack sizes of it), with
  `pricePer` normalized to $/lb for comparison. Leftover beyond what the recipe uses counts at
  some fraction of its cost, more for perishables. So a 3 lb value pack beats 2 × 1.35 lb only
  when it's actually cheaper for this week.
- **Macros follow the pick.** Products are enumerated together with amounts (see
  [Hitting the macros](#hitting-the-macros-scale-components-dont-just-multiply)), each with its
  own FDC entry, so a cheaper 90% lean pack that breaks the saturated-fat cap is simply not a
  survivor. Nothing is picked and then re-checked.
- **Loose produce** (`sellByWeight: W`, priced each or by lb) is ordered in units:
  `ceil(grams needed / average weight)`.
- **Never trades what we eat for price.** No swapping a vegetable or protein for a cheaper one,
  and no recipe choice by sale price. Ingredients are only replaced when something is out of
  stock (`vons oos`), and then by the closest match, not the cheapest.
- **Remembering:** the winning bpn per spec is logged each week to `~/.config/mealprep/price_log.jsonl`.
  It's useful for spotting "this is usually $3.99/lb, $6.99 this week". A manual pin always beats
  the optimizer, and any spec can be turned into a pin if we find we care about the brand.
- **Not covered:** clipped for-U digital coupons don't appear in search results (that's
  unconfirmed; check whether the cart total reflects them).
- **Printout:** `mealprep cart --dry-run` shows the choice per food with runner-up and savings,
  e.g. `ground beef lean: Signature 90% 3 lb value pack $26.97 ($8.99/lb, sale) vs Open Nature 93% 1 lb $11.99`.

## Other tools considered

| tool | license / cost | use here |
|---|---|---|
| [Mealie](https://github.com/mealie-recipes/mealie) | AGPL, self-hosted, FastAPI + SQLite, OpenAPI | nice UI for browsing recipes, a URL importer, and meal plans, but nutrition is whatever the source page says and there's no macro solver. Possible later as a viewer that our YAML syncs into. |
| [Tandoor](https://github.com/TandoorRecipes/recipes) | AGPL, self-hosted, Postgres | the most features, with FDC food linking. Heavier. Same role as Mealie. |
| [Grocy](https://grocy.info) | MIT, self-hosted | pantry with quantities and expiry, see above |
| [Cooklang](https://cooklang.org) | MIT, plain-text recipe format + CLI | an alternative to YAML. Readable, but has no macro/component structure. |
| recipe-scrapers | MIT, Python | URL import |
| ingredient-parser-nlp | MIT, Python | parsing ingredient lines (it can also suggest FDC matches) |
| USDA FDC | CC0 bulk download, or an API with a free key | nutrition |
| Open Food Facts | ODbL dump or API | branded nutrition, barcodes |
| Spoonacular / Edamam | free tier too small | skip |
| TheMealDB | free, about 600 recipes, no nutrition | skip |

Recommendation: no server at the start. Plain files + SQLite + a CLI, consistent with vonsapi.
Mealie or Tandoor stays an option if a recipe UI on the phone turns out to matter.

## Testing and failure modes

- **Nutrition:** the three starter recipes are checked against a published label or a nutrition
  calculator, within 5%. Unit conversions get a table test (a cup of dry rice, a medium onion).
- **Solver:** synthetic recipes with known answers; an infeasible case that must stop with the
  right reason; the two-person check; a pack leftover that lands in the pantry.
- **Vons:** search and cart responses recorded once as JSON fixtures under `mealprep/tests/`,
  so tests never touch the network or the live cart. One opt-in live test for the cart round trip
  (`cart` then `cart --undo`).
- **Scheduler:** a two-recipe DAG with an oven clash, checked for order and total time.
- **Failures stop early, in words:** an ingredient with no FDC match, a spec with no in-stock
  candidate, or an expired Vons session each end the plan with one line saying what to do (fix
  the recipe's `fdc`, pin a product, `vons login`). The cart is never half-filled.

## Layout

```
mealprep/
  docs/design.md
  recipes/*.yaml            # library (checked in)
  mealprep/
    nutrition.py            # FDC sqlite load + lookup, unit→gram
    recipe.py               # load/validate YAML, per-serving macros
    solve.py                # LP scaling + package rounding
    plan.py                 # weekly selection, freeze schedule, prep order
    pantry.py               # staples/stock
    shop.py                 # list → vons bpns → cart (uses vons.client / vons.direct)
    importer.py             # url → draft yaml
~/.config/mealprep/         # config.yaml (kcal, servings, macro targets), pantry.yaml, history.json,
                            # foods.json, price_log.jsonl, fdc.sqlite, site/
```

It shares the vonsapi venv and imports `vons` directly.

## Build order

1. FDC loader + `recipe.py` macros for 3 hand-written recipes. Check the numbers against a
   known label.
2. The solver: packaged/continuous enumeration, macro, fiber and sugar constraints, the
   two-person check.
3. `plan` (selection, keeps_days ordering) + pantry file.
4. The Vons food mapping (pinned + commodity specs), price optimization, `cart` and `--undo`.
   From here the tool produces a plan and a cart every week.
5. Step scheduler + the phone view (portioning by weight).
6. URL importer, then the LLM draft helper.

## Quality lint

Deterministic rules in `mealprep/lint.py`, run as part of the candidate filter (`generate.evaluate`) and by
`mealprep lint`. A rule's severity is `reject` (in the verdict reasons), `warn` (CLI only) or `off`.

- `fish_keeps`: fish/shrimp main protein needs `keeps_days <= 2`. "Cook it last" is the planner's job: it eats
  shortest-keeping recipes first, which is what a 2-day keep implies.
- `crisp`: steps that rely on staying crisp (deep-fried, breaded, battered, tempura, crispy, crunchy) are rejected
  unless the recipe is tagged `crisp-ok`. "stir-fried" and "crisp-tender" are fine.
- `hands_on`: total hands-on minutes over `max_hands_on_minutes` (default 75).
- `equipment`: step `uses` keys (canonicalized; "big skillet" is the stovetop) and appliances named in step text
  (air fryer, slow cooker, smoker, ... or an owned-list appliance you removed) must be in config `equipment`.
- `unused_component` / `unlisted_food`: every component must be referenced as `{food}` in a step (reject); the
  reverse (placeholder not a component) already fails parsing, and a bare common food word in a step with no
  matching component is a warning.

Settings (`max_hands_on_minutes`, `max_fish_keeps_days`, `severity`) come from `~/.config/mealprep/lint.yaml`,
overridden by a `lint:` mapping on the config object. Follow-up for config.py's owner: accept a top-level `lint:`
key in config.yaml and expose it as `Config.lint`.
