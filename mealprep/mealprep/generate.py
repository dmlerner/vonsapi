"""Batch-draft recipes to fill gaps in the library: `mealprep generate -n 5 [--protein P] [--cuisine C] [--dry-run]`.

Pipeline: coverage grid (library counted by main protein, cuisine tag, technique) -> briefs for the emptiest
cells (cells already rejected in generate_log.jsonl are skipped) -> `draft.draft_from_brief` into a staging
dir -> `evaluate()` (deterministic filter) -> survivors move to recipes/ with `status: candidate`, rejects to
recipes/rejected/ with a `# REJECTED <date>: <reasons>` header. Every outcome is appended to
`~/.config/mealprep/generate_log.jsonl`. Candidates are never planned (`recipe.Recipe.planned`).

Reusable filter (also for batch URL import and lint):

    evaluate(path_or_recipe, library, cfg, *, db=None) -> Verdict(ok, reasons, metrics)

Checks: parses; no UNMAPPED/QTY flag and every component mapped to FDC; sanity.check_grams; solve() feasible
for the config targets with max component deviation <= MAX_DEVIATION; keeps_days >= MIN_KEEPS_DAYS; not a
near-duplicate (ingredient-set Jaccard >= DUP_JACCARD and the same main protein) of any library recipe;
shoppable (every non-staple food has a foods.json mapping; a new one is auto-mapped by a read-only Vons search
via `foods.ensure_mapped` and remembered in the user foods.json, else the candidate is rejected); cookable
(`techniques.tag_file` fills each step's `technique:` from keyword rules, and at least half the steps must end
up with a known technique). Searching is skipped when env MEALPREP_OFFLINE is set (tests).
Extra checks plug in without editing this file: `CHECKS.append(fn)` or a `mealprep/lint.py` that defines
`checks(recipe, library, cfg) -> list[str]` (reasons; empty = pass); both run after the built-in checks.
"""
from __future__ import annotations

import datetime as dt
import importlib
import itertools
import json
import random
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import config as config_mod, draft as draft_mod, importer, paths, protein as protein_mod, recipe as recipe_mod
from . import foods as foods_mod, sanity, solve as solve_mod, techniques as techniques_mod

Brief = draft_mod.Brief
MAX_DEVIATION = 0.25        # largest single component move (fraction of the batch-scaled recipe amount)
MIN_KEEPS_DAYS = 3
DUP_JACCARD = 0.6

# The grid. A protein is a protein.py name; its display text goes into the brief.
# Only proteins Vons sells in usable form: lamb is out (only loin chops and one ground lamb; no leg/shoulder), and
# fish/shrimp can't keep 3+ days; legumes alone can't reach 45 g protein at 600 kcal (drafts bolt on chicken), so they
# are a side and carb, not a grid protein (first 10 generated drafts: 1 survived, 3 of the rejects
# were legume briefs). tests/test_generate.py checks each one has a commodity in the shipped foods.json.
PROTEINS = {"chicken": "chicken thighs", "beef": "beef", "pork": "pork", "turkey": "ground turkey",
            "soy": "tofu", "eggs": "eggs"}
# Techniques that make sense for the non-meat proteins (a grilled egg or sous-vide lentils is a wasted draft).
TECHNIQUES_FOR = {"eggs": ("sheet-pan", "one-pot", "roast"),
                  "soy": ("braise", "one-pot", "sheet-pan", "roast", "stir-fry")}
CUISINES = ("mexican", "indian", "asian", "italian", "greek", "mediterranean", "thai", "korean",
            "middle-eastern", "cajun")
# No grill: the archive README rejects grilling for batch cooking (VONS-6psctg).
TECHNIQUES = ("sous-vide", "braise", "sheet-pan", "pressure-cook", "one-pot", "roast", "stir-fry")


# ---------------------------------------------------------------- the filter

@dataclass
class Verdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def __bool__(self):
        return self.ok


CHECKS: list = []           # extra checks: fn(recipe, library, cfg) -> list[str] of reasons


def _extra_checks():
    out = list(CHECKS)
    try:
        lint = importlib.import_module("mealprep.lint")
    except ModuleNotFoundError as e:
        if e.name != "mealprep.lint":
            raise
        lint = None
    if lint is not None and hasattr(lint, "checks"):
        out.append(lint.checks)
    return out


def _ingredient_keys(r) -> frozenset:
    return frozenset(c.fdc or c.food for c in r.components if c.category in ("protein", "veg", "carb"))


def jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def near_duplicate(r, library, threshold: float = DUP_JACCARD):
    """(other recipe name, jaccard) of the most similar same-main-protein library recipe, or None if below threshold."""
    mine, prot = _ingredient_keys(r), protein_mod.main_protein(r)
    best = None
    for o in library:
        if o.name == r.name or protein_mod.main_protein(o) != prot:
            continue
        j = jaccard(mine, _ingredient_keys(o))
        if j >= threshold and (best is None or j > best[1]):
            best = (o.name, j)
    return best


def _file_flags(path: Path) -> list[str]:
    """UNMAPPED/QTY notes the importer/drafter left on components (not visible on the parsed Recipe)."""
    try:
        data = yaml.safe_load(Path(path).read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    out = []
    for cat, items in (data.get("components") or {}).items():
        for it in items or []:
            note = str(it.get("note") or "")
            if note.startswith(("UNMAPPED", "QTY")) or "; UNMAPPED" in note or "; QTY" in note:
                out.append(f"{it.get('food')}: {note}")
    return out


def evaluate(path_or_recipe, library, cfg, *, db=None, max_deviation: float = MAX_DEVIATION,
             min_keeps_days: int = MIN_KEEPS_DAYS, dup_jaccard: float = DUP_JACCARD, search_fn=None) -> Verdict:
    """Deterministic candidate filter. `library`: Recipe objects to compare against (include candidates).
    A path may point at a recipe yaml, in which case file-level draft flags are checked too."""
    reasons: list[str] = []
    metrics: dict = {}
    if isinstance(path_or_recipe, recipe_mod.Recipe):
        r, path = path_or_recipe, None
    else:
        path = Path(path_or_recipe)
        try:
            techniques_mod.tag_file(path)       # fill step techniques from the step text before parsing
        except (OSError, yaml.YAMLError):
            pass
        try:
            r = recipe_mod.load_file(path, db)
        except (recipe_mod.RecipeError, OSError, yaml.YAMLError) as e:
            return Verdict(False, [f"does not parse: {e}"], metrics)
    metrics["name"] = r.name
    metrics["main_protein"] = protein_mod.main_protein(r)
    metrics["keeps_days"] = r.keeps_days

    flags = _file_flags(path) if path else []
    reasons += [f"unresolved draft flag: {f}" for f in flags]
    unmapped = [c.food for c in r.components if c.fdc is None and c.nutrients_100g.kcal == 0]
    flagged = " ".join(flags)
    reasons += [f"not mapped to FDC: {f}" for f in unmapped if f"{f}:" not in flagged]
    reasons += [f"implausible amount: {i}" for i in sanity.check_grams(r)]
    if r.keeps_days < min_keeps_days:
        reasons.append(f"keeps_days {r.keeps_days} < {min_keeps_days}")

    if not unmapped:    # macros of unmapped foods are zero; the solve would only add noise
        try:
            res = solve_mod.solve(r, cfg.eaters, db=db)
        except solve_mod.SolveError as e:
            reasons.append(f"solver error: {e}")
        else:
            if res.ok:
                metrics["max_deviation"] = round(res.max_deviation, 4)
                metrics["ratio_deviation"] = round(res.ratio_deviation, 4)
                s = res.people[0].serving
                metrics["per_serving"] = {"kcal": round(s.kcal), "protein_g": round(s.protein_g, 1),
                                          "net_carbs_g": round(s.net_carbs_g, 1)}
                if res.max_deviation > max_deviation:
                    worst = max(res.deviations.items(), key=lambda kv: abs(kv[1]))
                    reasons.append(f"needs {worst[1]:+.0%} on {worst[0]} to hit targets (limit {max_deviation:.0%})")
            else:
                reasons.append(f"infeasible for targets: {res.failing.describe()}")

    reasons += [f"no Vons product mapping for: {f}" for f in foods_mod.ensure_mapped(r.components, search_fn)]
    if bad := techniques_mod.untagged_problem(r.steps):
        reasons.append(bad)

    dup = near_duplicate(r, library, dup_jaccard)
    if dup:
        metrics["near_duplicate"] = {"recipe": dup[0], "jaccard": round(dup[1], 2)}
        reasons.append(f"near-duplicate of {dup[0]} (same main protein, ingredient overlap {dup[1]:.0%})")

    for check in _extra_checks():
        reasons += list(check(r, library, cfg))
    return Verdict(not reasons, reasons, metrics)


# ---------------------------------------------------------------- coverage and briefs

def recipe_cells(r) -> dict:
    tags = {t.lower() for t in r.tags} | {t.lower() for t in r.techniques} | {s.technique for s in r.steps if s.technique}
    return {"protein": protein_mod.main_protein(r),
            "cuisines": [c for c in CUISINES if c in tags],
            "techniques": [t for t in TECHNIQUES if t in tags]}


def coverage(library) -> dict:
    """{'protein': Counter, 'cuisine': Counter, 'technique': Counter} over the library (all statuses but retired)."""
    cov = {"protein": Counter(), "cuisine": Counter(), "technique": Counter()}
    for r in library:
        if r.status == "retired":
            continue
        c = recipe_cells(r)
        cov["protein"][c["protein"]] += 1
        cov["cuisine"].update(c["cuisines"])
        cov["technique"].update(c["techniques"])
    return cov


def cell_key(protein: str, cuisine: str, technique: str) -> str:
    return f"{protein}|{cuisine}|{technique}"


def read_log(path: Path | None = None) -> list[dict]:
    path = path or paths.generate_log()
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def append_log(entry: dict, path: Path | None = None):
    path = path or paths.generate_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def propose(library, n: int, *, protein: str = "", cuisine: str = "", technique: str = "", log=(),
            rng: random.Random | None = None) -> list:
    """Up to n (cell_key, Brief) for the emptiest cells. A cell's score is how many library recipes already
    cover its protein + cuisine + technique; each pick counts toward the next, so a batch spreads out.
    Cells whose earlier attempt was rejected (log) are skipped. --protein/--cuisine/--technique force an axis."""
    rng = rng or random.Random()
    cov = coverage(library)
    rejected = {e.get("cell") for e in log if e.get("outcome") == "rejected"}
    proteins = [protein] if protein else list(PROTEINS)
    cuisines = [cuisine] if cuisine else list(CUISINES)
    techs = [technique] if technique else list(TECHNIQUES)
    cells = [c for c in itertools.product(proteins, cuisines, techs) if cell_key(*c) not in rejected
             and (technique or c[2] in TECHNIQUES_FOR.get(c[0], techs))]
    rng.shuffle(cells)                                   # random tie-break
    chosen = []
    for _ in range(n):
        if not cells:
            break
        best = min(cells, key=lambda c: cov["protein"][c[0]] + cov["cuisine"][c[1]] + cov["technique"][c[2]])
        cells.remove(best)
        p, cu, t = best
        cov["protein"][p] += 1
        cov["cuisine"][cu] += 1
        cov["technique"][t] += 1
        avoid = [r.name for r in library if r.status != "retired"
                 and (protein_mod.main_protein(r) == p or cu in recipe_cells(r)["cuisines"])][:6]
        chosen.append((cell_key(*best), draft_mod.Brief(cuisine=cu, protein=PROTEINS.get(p, p), technique=t, avoid=avoid)))
    return chosen



# ---------------------------------------------------------------- the pipeline

@dataclass
class Outcome:
    cell: str
    brief: Brief
    outcome: str                 # candidate | rejected | error
    name: str = ""
    path: Path | None = None
    reasons: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def _finalize(staged: Path, status: str, brief: Brief, dest_dir: Path, header: str = "") -> Path:
    """Rewrite the staged yaml (status/tags or reject header) and move it into dest_dir."""
    data = yaml.safe_load(staged.read_text())
    if status == "candidate":
        data.pop("draft", None)
        data["status"] = "candidate"
        tags = list(data.get("tags") or [])
        for t in (brief.cuisine, brief.technique):
            if t and t.lower() not in [x.lower() for x in tags]:
                tags.append(t.lower())
        data["tags"] = tags
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)
    staged.write_text((header + "\n" if header else "") + text)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / staged.name
    if dest.exists():
        raise FileExistsError(dest)
    shutil.move(str(staged), str(dest))
    return dest


def generate(n: int, cfg, *, protein: str = "", cuisine: str = "", technique: str = "", recipes_dir: Path | None = None,
             staging: Path | None = None, model: str | None = None, client=None, db=None,
             draft_fn=None, rng: random.Random | None = None, today: dt.date | None = None,
             log_path: Path | None = None, say=print) -> list[Outcome]:
    """Draft up to n recipes, filter, file them. `draft_fn(brief, out_dir)` -> Path replaces the model call
    (tests); default `draft.draft_from_brief`. Stops early if the plan quota is exhausted."""
    recipes_dir = recipes_dir or paths.recipes_dir()
    today = today or dt.date.today()
    staging = staging or Path(tempfile.mkdtemp(prefix="stage-", dir=str(paths.ensure(paths.home() / "generate_staging"))))
    staging.mkdir(parents=True, exist_ok=True)
    library = recipe_mod.load_all(db, recipes_dir, include_unplanned=True)
    briefs = propose(library, n, protein=protein, cuisine=cuisine, technique=technique,
                     log=read_log(log_path), rng=rng)
    draft_fn = draft_fn or (lambda b, out: draft_mod.draft_from_brief(b, out, model=model, client=client, db=db, cfg=cfg))
    results: list[Outcome] = []
    for cell, brief in briefs:
        o = Outcome(cell, brief, "error")
        try:
            staged = draft_fn(brief, staging)
        except (recipe_mod.RecipeError, FileExistsError) as e:
            o.reasons = [f"draft failed: {e}"]
            quota = "quota" in str(e).lower()
        except Exception as e:                                   # anthropic.* errors
            if not type(e).__module__.startswith("anthropic"):
                raise
            o.reasons, quota = [f"draft failed: {e}"], False
        else:
            quota = False
            v = evaluate(staged, library, cfg, db=db)
            o.metrics, o.reasons = v.metrics, v.reasons
            o.name = v.metrics.get("name", "")
            if v.ok:
                o.outcome, dest_dir, header = "candidate", recipes_dir, ""
            else:
                o.outcome, dest_dir = "rejected", recipes_dir / "rejected"
                header = f"# REJECTED {today.isoformat()} by mealprep generate: " + "; ".join(v.reasons)
            try:
                o.path = _finalize(staged, o.outcome, brief, dest_dir, header)
            except FileExistsError as e:
                o.outcome, o.reasons = "error", [*o.reasons, f"target exists: {e}"]
            if o.outcome == "candidate":
                library.append(recipe_mod.load_file(o.path, db))
        append_log({"ts": dt.datetime.now().isoformat(timespec="seconds"), "cell": cell, "brief": vars(brief),
                    "outcome": o.outcome, "name": o.name, "path": str(o.path or ""), "reasons": o.reasons,
                    "metrics": o.metrics}, log_path)
        results.append(o)
        say(f"{o.outcome:9} {cell}: {o.name or '-'}" + (f"  [{'; '.join(o.reasons)}]" if o.reasons else ""))
        if quota:
            say("stopping: Claude plan quota exhausted")
            break
    return results


def reevaluate_rejected(cfg, *, recipes_dir: Path | None = None, db=None, today: dt.date | None = None,
                        search_fn=None, say=print) -> list[Outcome]:
    """Run the current filter again over recipes/rejected/ (no model calls): a rejection caused by since-fixed
    filter/mapping bugs gets its recipe back as a candidate. Still-rejected files get a fresh header in place."""
    recipes_dir = recipes_dir or paths.recipes_dir()
    today = today or dt.date.today()
    rej = recipes_dir / "rejected"
    library = recipe_mod.load_all(db, recipes_dir, include_unplanned=True)
    out: list[Outcome] = []
    for f in sorted(rej.glob("*.y*ml")):
        v = evaluate(f, library, cfg, db=db, search_fn=search_fn)
        o = Outcome("reevaluate", Brief(), "candidate" if v.ok else "rejected", v.metrics.get("name", ""), f,
                    v.reasons, v.metrics)
        if v.ok:
            data = yaml.safe_load(f.read_text())
            data.pop("draft", None)
            data["status"] = "candidate"
            f.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120))
            o.path = recipes_dir / f.name
            if o.path.exists():
                o.outcome, o.reasons = "rejected", ["target exists"]
            else:
                shutil.move(str(f), str(o.path))
                library.append(recipe_mod.load_file(o.path, db))
        else:
            body = f.read_text().split("\n")
            body = [ln for ln in body if not ln.startswith("# REJECTED")]
            f.write_text(f"# REJECTED {today.isoformat()} by mealprep generate --reevaluate: "
                         + "; ".join(v.reasons) + "\n" + "\n".join(body))
        out.append(o)
        say(f"{o.outcome:9} {f.name}" + (f"  [{'; '.join(o.reasons)}]" if o.reasons else ""))
    return out


# ---------------------------------------------------------------- CLI

def _cmd(args):
    try:
        cfg = config_mod.load_config()
        if getattr(args, "reevaluate", False):
            res = reevaluate_rejected(cfg)
            print(f"{sum(o.outcome == 'candidate' for o in res)} of {len(res)} rejected recipe(s) now pass.")
            return 0
        if args.dry_run:
            library = recipe_mod.load_all(include_unplanned=True)
            for cell, b in propose(library, args.n, protein=args.protein or "", cuisine=args.cuisine or "",
                                   technique=args.technique or "", log=read_log()):
                print(f"{cell}\n    {b.describe()}  avoid: {', '.join(b.avoid) or '-'}")
            return 0
        res = generate(args.n, cfg, protein=args.protein or "", cuisine=args.cuisine or "",
                       technique=args.technique or "", model=args.model)
    except (recipe_mod.RecipeError, config_mod.ConfigError, FileNotFoundError) as e:
        print(f"mealprep generate: {e}", file=sys.stderr)
        return 1
    kept = sum(o.outcome == "candidate" for o in res)
    print(f"{kept} candidate(s) kept, {sum(o.outcome == 'rejected' for o in res)} rejected, "
          f"{sum(o.outcome == 'error' for o in res)} error(s). Candidates are not planned until promoted (status: library).")
    return 0 if res and kept + sum(o.outcome == "rejected" for o in res) else 1


def register(sub):
    p = sub.add_parser("generate", help="batch-draft recipes for the emptiest library cells; keep filtered survivors as candidates")
    p.add_argument("-n", type=int, default=5, help="how many drafts (each is one Claude call)")
    p.add_argument("--dry-run", action="store_true", help="print the briefs only, no model calls")
    p.add_argument("--protein", choices=sorted(PROTEINS), help="force a protein")
    p.add_argument("--cuisine", choices=CUISINES, help="force a cuisine")
    p.add_argument("--technique", choices=TECHNIQUES, help="force a technique")
    p.add_argument("--model", help="draft model (default env MEALPREP_DRAFT_MODEL or draft.MODEL)")
    p.add_argument("--reevaluate", action="store_true",
                   help="re-run the filter over recipes/rejected/ (no model calls); passing ones become candidates")
    p.set_defaults(func=_cmd)
