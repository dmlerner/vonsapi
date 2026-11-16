"""`mealprep library`: how the recipe library breaks down by lifecycle status and main protein.

    mealprep library [--list]

Statuses: library (planned), trial and candidate (the trial slot draws from these), retired (the files in
recipes/archive/ plus any top-level file marked retired). recipes/rejected/ is not counted.
`--list` also prints every recipe name under its status.

From Python: counts() -> {status: Counter(protein)}; entries() -> [(status, protein, name)].
"""
from __future__ import annotations

from collections import Counter

from . import protein as protein_mod
from . import recipe as recipe_mod

ORDER = ("library", "trial", "candidate", "retired")


def entries(directory=None) -> list:
    out = []
    for r in recipe_mod.load_all(directory=directory, include_unplanned=True):
        out.append((r.status, protein_mod.main_protein(r), r.name))
    arch = recipe_mod.archive_dir(directory)
    if arch.exists():
        for f in sorted(arch.glob("*.y*ml")):
            try:
                r = recipe_mod.load_file(f)
            except Exception:                    # an archived file that no longer parses is still retired
                out.append(("retired", "?", f.stem))
                continue
            out.append(("retired", protein_mod.main_protein(r), r.name))
    return out


def counts(directory=None) -> dict:
    by = {s: Counter() for s in ORDER}
    for status, protein, _ in entries(directory):
        by[status][protein] += 1
    return by


def format_library(directory=None, *, names: bool = False) -> str:
    rows = entries(directory)
    by = counts(directory)
    L = [f"Recipes: {len(rows)} ({', '.join(f'{sum(by[s].values())} {s}' for s in ORDER)})"]
    proteins = sorted({p for _, p, _ in rows})
    if proteins:
        w = max(len(p) for p in proteins)
        L += ["", f"{'protein':<{w}}  " + "  ".join(f"{s:>9}" for s in ORDER)]
        for p in proteins:
            L.append(f"{p:<{w}}  " + "  ".join(f"{by[s][p]:>9}" for s in ORDER))
    if names:
        for s in ORDER:
            ns = sorted(n for st, _, n in rows if st == s)
            if ns:
                L += ["", f"{s}:"] + [f"  {n}" for n in ns]
    return "\n".join(L)


def _cmd(args):
    try:
        print(format_library(names=args.list))
    except recipe_mod.RecipeError as e:
        print(f"mealprep library: {e}")
        return 1
    return 0


def register(sub):
    p = sub.add_parser("library", help="count recipes by status (library/trial/candidate/retired) and protein")
    p.add_argument("--list", action="store_true", help="also list recipe names under each status")
    p.set_defaults(func=_cmd)
