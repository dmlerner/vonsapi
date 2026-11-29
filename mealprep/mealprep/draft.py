"""LLM-written DRAFT recipe: `mealprep draft "<idea>" [--out DIR] [--force]`.

The model (Claude, one call, structured JSON output) writes ONLY ingredients, quantities (grams or
common units) and steps. Macros are never taken from it: each ingredient is mapped to an FDC id in
code with the importer's `pick_fdc`, quantities are checked with `recipe.parse_qty`, and the file is
validated by `recipe.parse` and written by `importer.write_draft` as `draft: true` with the same
UNMAPPED/CHECK/QTY flags the importer uses. A human keeps (after review) or deletes the file.

With ANTHROPIC_API_KEY set the Anthropic SDK is used. Without it the call goes through `claude -p`
(the logged-in Claude plan, no key needed), with the same schema via `--json-schema`. Tests inject a
fake client via `draft_data(client=...)` or mock `subprocess.run`.
"""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

from . import config, importer, recipe

MODEL = "claude-opus-5-5"            # default; override per call (`model=`), `--model`, or env MEALPREP_DRAFT_MODEL


def default_model() -> str:
    return os.environ.get("MEALPREP_DRAFT_MODEL") or MODEL


@dataclass
class Brief:
    """What to draft. All fields optional, but at least one must be set. `avoid` is a list of existing
    recipe names (or free text) the new recipe must not resemble."""
    idea: str = ""
    cuisine: str = ""
    protein: str = ""
    technique: str = ""
    avoid: list[str] = field(default_factory=list)
    notes: str = ""
    base: str = ""            # adapt mode: text of a tested recipe to adapt (see importer.base_text)
    base_url: str = ""        # where that recipe came from; becomes the draft's `source`

    def is_empty(self) -> bool:
        return not (self.idea or self.cuisine or self.protein or self.technique or self.avoid or self.notes
                    or self.base)

    def describe(self) -> str:
        """Short one-line label, used as the draft's `source`."""
        if self.base:
            return f"adapted from {self.base_url or 'a tested recipe'}"
        parts = [self.idea] + [f"{k}={v}" for k, v in (("cuisine", self.cuisine), ("protein", self.protein),
                                                        ("technique", self.technique)) if v]
        return "; ".join(p for p in parts if p) or "open brief"

GUIDANCE = """\
You write meal-prep recipe drafts for one cook who makes a batch on Sunday and eats it for the week.
Rules:
- Food must keep in the fridge and reheat well on day 3-4: set keeps_days (3-4, never more than 4).
  Choose the protein the brief asks for, otherwise whatever suits the dish; no cut is preferred.
  Lean cuts (chicken breast, pork loin) are fine when cooked gently (sous-vide, poaching, braising, in
  a sauce) or sliced into a sauce; avoid dry high-heat cooking that turns them to leather on reheat.
  Fish/shrimp keep 2-3 days (avoid unless asked).
- Use only ingredients a US supermarket (Vons) stocks: no gochujang (use sriracha or chili-garlic sauce plus
  a little miso), no sumac, harissa, daikon or prosciutto; use "tofu extra firm", not a USDA tofu description.
- Prefer sturdy vegetables (cabbage, peppers, green beans, brussels sprouts, roasted roots, broccoli
  roasted not steamed) over delicate greens that go soft.
- Amounts are for the WHOLE batch of servings_basis servings (default 4). Give each qty as a
  string such as "600 g", "2 lb", "1.5 cup", "2 tbsp", "4 clove", "1 medium". Prefer grams for meat,
  produce and carbs.
- Name each food plainly the way USDA FoodData Central would ("beef ground 85% lean raw",
  "broccoli", "brown rice", "soy sauce", "olive oil"), one ingredient per entry, no prep words.
- category is one of protein, veg, carb, sauce (oils, sauces, spices, seasonings), other.
- Season every vegetable and every starch (rice, potato, quinoa, barley) on purpose: for each, list real
  spices, dried or fresh herbs, aromatics (garlic, ginger, shallot, chili) or an acid (lemon, lime, vinegar)
  as their own ingredients with amounts (e.g. "1 tsp" cumin, "2 clove" garlic), and name them in the step
  that seasons that vegetable or starch ("Toss {cauliflower} with {olive oil}, {cumin}, {turmeric} and
  {salt}"). Never "season to taste" or salt, pepper and oil alone. Choose the seasonings to suit the
  cuisine (e.g. cumin/coriander/turmeric for Indian, oregano/lemon for Greek, ginger/garlic/soy/sesame for
  East Asian, chili/cumin/lime for Mexican). Vegetables cooked in a seasoned sauce or stew may share
  its seasonings, but the step must name them together.
- Steps: short imperative sentences in order. Wrap an ingredient name in {braces} only when it is exactly
  one of your ingredient foods. minutes = elapsed time of the step, hands_on = minutes of active work.
- Do NOT state calories or macros anywhere; they are computed elsewhere.
"""

ADAPT_GUIDANCE = """\
ADAPT MODE: the user message contains a tested recipe from a cooking site. Keep the dish: its name (you may
add a word such as "high-protein"), cuisine, technique, flavour base, spices and sauce. Change only what is
needed to land near the nutrition targets for ONE serving: raise the protein amount, cut starchy carbs
(rice, pasta, potato, sugar, flour; swap to cauliflower rice, more veg or a smaller portion), add or raise
vegetables, trim added fat and sugar. Rescale everything to servings_basis 4 unless the source batch is
clearly different, and give amounts for the WHOLE batch. Keep the source's spices and aromatics at their
original strength (scaled to the batch size). Name each ingredient plainly as a US grocery product (olive oil, not cooking oil; all-purpose flour,
not plain flour; no prep words such as 'lean only'), and reference every ingredient in a step.
Keep keeps_days honest (<= 4). The code verifies every number afterwards, so do not fudge amounts.
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "servings_basis": {"type": "integer"},
        "keeps_days": {"type": "integer"},
        "freezes": {"type": "boolean"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "ingredients": {"type": "array", "items": {
            "type": "object",
            "properties": {"food": {"type": "string"},
                           "category": {"type": "string", "enum": list(recipe.CATEGORIES)},
                           "qty": {"type": "string"}},
            "required": ["food", "category", "qty"], "additionalProperties": False}},
        "steps": {"type": "array", "items": {
            "type": "object",
            "properties": {"do": {"type": "string"}, "minutes": {"type": "integer"}, "hands_on": {"type": "integer"}},
            "required": ["do", "minutes", "hands_on"], "additionalProperties": False}},
    },
    "required": ["name", "servings_basis", "keeps_days", "freezes", "tags", "ingredients", "steps"],
    "additionalProperties": False,
}


def targets_text(cfg: config.Config | None = None) -> str:
    cfg = cfg or config.load_config()
    lines = []
    for e in cfg.eaters:
        t = e.targets
        lines.append(f"- {e.name}: per serving about {t.kcal:g} kcal (+-{t.kcal_tol:.0%}), protein >= {t.protein_min:g} g "
                     f"(aim {t.protein_aim:g}), net carbs <= {t.net_carbs_max:g} g, fiber >= {t.fiber_min:g} g, "
                     f"added sugar <= {t.added_sugar_max:g} g, saturated fat <= {t.sat_fat_max:g} g, vegetables >= {t.veg_min_g:g} g")
    return "Nutrition targets the recipe should land near:\n" + "\n".join(lines)


def _avoid_text(name: str) -> str:
    """'name' plus, when it is a library recipe, its ingredient foods (best effort)."""
    try:
        r = recipe.load(name)
        foods = [c.food for c in r.components]
        return f"{r.name} (uses: {', '.join(foods)})"
    except Exception:
        return name


def as_brief(x) -> Brief:
    return x if isinstance(x, Brief) else Brief(idea=str(x))


def build_prompt(brief, cfg: config.Config | None = None) -> tuple[str, str]:
    """(system, user) prompts. `brief` is a Brief or a plain idea string."""
    b = as_brief(brief)
    lines = []
    if b.idea:
        lines.append(f"Recipe idea: {b.idea}")
    for label, v in (("Cuisine", b.cuisine), ("Main protein", b.protein), ("Technique", b.technique)):
        if v:
            lines.append(f"{label}: {v}")
    if b.avoid:
        lines.append("Must be clearly different (other main protein or flavor profile, not a variation) from these "
                     "existing recipes:\n" + "\n".join(f"- {_avoid_text(a)}" for a in b.avoid))
    if b.notes:
        lines.append(f"Notes: {b.notes}")
    if b.base:
        lines.append("Tested recipe to adapt (amounts are for the whole batch, in grams unless noted):\n" + b.base)
    if not lines:
        lines.append("Recipe idea: any good meal-prep recipe")
    guidance = GUIDANCE + ("\n" + ADAPT_GUIDANCE if b.base else "")
    return guidance + "\n" + targets_text(cfg), "\n".join(lines)


CLI_TIMEOUT_S = 600


def _call_claude_cli(system: str, user: str, model: str) -> dict:
    """One `claude -p` call (plan quota). Returns the schema-shaped dict or raises RecipeError."""
    cmd = ["claude", "-p", "--output-format", "json", "--model", model, "--effort", "medium",
           "--json-schema", json.dumps(SCHEMA), "--system-prompt", system, "--tools", "",
           "--no-session-persistence"]
    try:
        proc = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=CLI_TIMEOUT_S)
    except FileNotFoundError:
        raise recipe.RecipeError("no ANTHROPIC_API_KEY and no `claude` CLI on PATH")
    except subprocess.TimeoutExpired:
        raise recipe.RecipeError(f"`claude -p` timed out after {CLI_TIMEOUT_S} s")
    try:
        env = json.loads(proc.stdout)
    except ValueError:
        env = None
    if not isinstance(env, dict):
        raise recipe.RecipeError(f"`claude -p` gave no JSON (exit {proc.returncode}): {proc.stderr.strip()[:300]}")
    if env.get("is_error") or proc.returncode != 0:
        msg = str(env.get("result") or env.get("subtype") or proc.stderr).strip()
        if re.search(r"limit|quota|rate", msg, re.I):
            raise recipe.RecipeError(f"Claude plan quota exhausted, try later: {msg[:300]}")
        raise recipe.RecipeError(f"`claude -p` failed: {msg[:300]}")
    out = env.get("structured_output")
    if out is None:
        try:
            out = json.loads(env.get("result") or "")
        except ValueError as e:
            raise recipe.RecipeError(f"`claude -p` returned invalid JSON: {e}")
    if not isinstance(out, dict):
        raise recipe.RecipeError("`claude -p` returned no structured object")
    return out


def call_model(brief, client=None, cfg=None, model: str | None = None) -> dict:
    """One Claude call returning the schema-shaped dict. Without `client`: the SDK if ANTHROPIC_API_KEY
    is set, else `claude -p`."""
    system, user = build_prompt(brief, cfg)
    model = model or default_model()
    if client is None and not os.environ.get("ANTHROPIC_API_KEY"):
        return _call_claude_cli(system, user, model)
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    resp = client.messages.create(
        model=model, max_tokens=16000, system=system, thinking={"type": "adaptive"},
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": user}])
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise recipe.RecipeError(f"model stopped with {resp.stop_reason}")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except ValueError as e:
        raise recipe.RecipeError(f"model returned invalid JSON: {e}")


def to_recipe_data(raw: dict, brief, db=None) -> tuple[dict, list[str]]:
    """Map the model's ingredients/steps to a recipe dict (FDC ids from code); returns (data, flags)."""
    idea = as_brief(brief).describe()
    flags: list[str] = []
    components: dict[str, list] = {}
    used: set[str] = set()
    for ing in raw.get("ingredients", []):
        food = importer.clean_food(ing["food"]) or ing["food"].strip().lower()
        cat = ing["category"] if ing["category"] in recipe.CATEGORIES else importer.categorize(food)
        fdc, desc, ok = importer.pick_fdc(food, cat, db)
        base, n = food, 2
        while food in used:
            food, n = f"{base} {n}", n + 1
        used.add(food)
        item: dict = {"food": food}
        notes = []
        if fdc is None:
            item["per_100g"] = {"kcal": 0}
            notes.append("UNMAPPED no FDC match (nutrients count as 0): set fdc or per_100g")
        else:
            item["fdc"] = fdc
            if not ok:
                notes.append(f"CHECK weak FDC match -> {desc!r}")
        qty = str(ing["qty"]).strip()
        try:
            recipe.parse_qty(qty, fdc, db)
        except recipe.RecipeError:
            notes.append(f"QTY could not convert {qty!r} to grams: assumed 1 g, fix qty")
            qty = "1 g"
        item["qty"] = qty
        if cat in ("protein", "veg", "carb"):
            item["scalable"] = True
        if notes:
            item["note"] = "; ".join(notes)
            flags += [f"{food}: {m}" for m in notes]
        components.setdefault(cat, []).append(item)
    if not components.get("protein"):
        flags.append("recipe: no protein component (the solver expects one); recategorize by hand")
    names = {i["food"] for items in components.values() for i in items}

    def fix_refs(text):                      # {x} must be an ingredient; otherwise drop the braces
        return re.sub(r"\{([^{}]*)\}", lambda m: m.group(0) if m.group(1) in names else m.group(1), text)

    steps = []
    for i, s in enumerate(raw.get("steps", []), 1):
        minutes = max(int(s.get("minutes", 0)), 0)
        steps.append({"id": f"s{i}", "do": fix_refs(s["do"]), "minutes": minutes,
                      "hands_on": max(min(int(s.get("hands_on", 0)), minutes), 0)})
    note = (f"DRAFT written by `mealprep draft` from the idea {idea!r}. The model wrote ingredients, amounts and steps only;"
            " FDC ids and macros come from the nutrition DB. Review every flag, check amounts, then remove `draft: true`.")
    data = {"draft": True, "name": raw["name"].strip(), "servings_basis": max(int(raw.get("servings_basis", 4)), 1),
            "keeps_days": min(max(int(raw.get("keeps_days", 4)), 1), 4), "freezes": bool(raw.get("freezes", False)),
            "components": components, "steps": steps, "tags": [t.lower() for t in raw.get("tags", [])],
            "source": f"mealprep draft: {idea}", "notes": "\n".join([note] + [f"- {f}" for f in flags])}
    b = as_brief(brief)
    if b.base:                               # adapted from a page: keep the page as the source
        data["source"], data["source_kind"] = b.base_url, "tested-adapted"
        data["notes"] = data["notes"].replace(note, f"DRAFT adapted by `mealprep import --adapt` from the tested recipe at "
                                              f"{b.base_url}. The model rescaled/swapped ingredients to hit the targets; "
                                              "FDC ids and macros come from the nutrition DB. Review every flag, then remove `draft: true`.")
    return data, flags


def draft_data(brief, client=None, db=None, cfg=None, model: str | None = None) -> tuple[dict, list[str]]:
    b = as_brief(brief)
    return to_recipe_data(call_model(b, client, cfg, model), b, db)


def draft_recipe(brief, out_dir=None, client=None, db=None, force: bool = False, cfg=None, model: str | None = None):
    """Ask the model, map, validate, write. Returns (path, Recipe, flags). Raises RecipeError or
    FileExistsError (never exits)."""
    b = as_brief(brief)
    data, flags = draft_data(b, client, db, cfg, model)
    path, r = importer.write_draft(data, out_dir, db, force, where=f"draft {b.describe()!r}")
    return path, r, flags


def draft_from_brief(brief: Brief, out_dir=None, *, model: str | None = None, force: bool = False,
                     client=None, db=None, cfg=None):
    """Batch entry point (used by `mealprep generate`): one model call from a Brief, returns the written
    Path of the draft yaml (`draft: true`; macros computed locally from FDC, never by the model).
    Raises recipe.RecipeError (empty brief, model/quota/CLI failure, invalid recipe), FileExistsError
    (same name already on disk and not `force`) or anthropic.* errors; never calls sys.exit.
    Flags (UNMAPPED/CHECK/QTY) are in the file's `notes`. `out_dir` default: the recipes library; `model`
    default: env MEALPREP_DRAFT_MODEL or `MODEL`."""
    b = as_brief(brief)
    if b.is_empty():
        raise recipe.RecipeError("empty brief: give an idea, cuisine, protein, technique, avoid or notes")
    return draft_recipe(b, out_dir, client, db, force, cfg, model)[0]


def _cmd_draft(args):
    b = Brief(idea=args.idea or "", cuisine=args.cuisine or "", protein=args.protein or "",
              technique=args.technique or "", avoid=args.avoid or [], notes=args.notes or "")
    try:
        if b.is_empty():
            raise recipe.RecipeError("give an idea or at least one of --cuisine/--protein/--technique/--avoid/--notes")
        path, r, flags = draft_recipe(b, args.out, force=args.force, model=args.model)
    except Exception as e:
        if type(e).__module__.startswith("anthropic") or isinstance(e, (recipe.RecipeError, FileExistsError)):
            print(f"mealprep draft: {e}", file=sys.stderr)
            return 1
        raise
    print(f"wrote {path} (draft, {len(r.components)} components, {r.servings_basis} servings)")
    for f in flags:
        print(f"  FLAG {f}")
    print(f"macros come from FDC, not the model; review, delete the file or remove `draft: true`; check: mealprep macros {path}")


def register(sub):
    p = sub.add_parser("draft", help="have Claude write a DRAFT recipe file from an idea (macros computed locally)")
    p.add_argument("idea", nargs="?", help="free-text idea (optional when other brief options are given)")
    p.add_argument("--cuisine")
    p.add_argument("--protein", help="main protein, e.g. 'pork loin'")
    p.add_argument("--technique", help="e.g. sous-vide, braise, sheet pan")
    p.add_argument("--avoid", action="append", metavar="RECIPE", help="existing recipe name to differ from (repeatable)")
    p.add_argument("--notes")
    p.add_argument("--model", help=f"model id (default env MEALPREP_DRAFT_MODEL or {MODEL})")
    p.add_argument("--out", help="output directory (default: the recipes library)")
    p.add_argument("--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(func=_cmd_draft)
