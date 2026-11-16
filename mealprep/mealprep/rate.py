"""Post-cook feedback: `mealprep rate` records how a recipe went, and feeds recipe choice (plan.py "rating" term).

    mealprep rate RECIPE [--week YYYY-MM-DD] [--taste 1-5] [--repeat y|n] [--difficulty 1-5]
                         [--held-up y|n] [--notes TEXT]
    mealprep rate RECIPE            no flags on a terminal: asks each question (Enter skips one)
    mealprep rate --paste 'MP1:...'  ingest the code the phone page's end-of-session form produced
    mealprep rate --show [RECIPE]    print the merged ratings

Rate twice if you like: right after cooking (difficulty, notes) and again after eating (taste, repeat,
held up by day 4). Each call is one row in the db `ratings` table; the rows of one (week, recipe) are merged
when read: a later non-empty field wins, notes accumulate. Mapping to the table: taste -> rating + taste,
difficulty -> effort, repeat -> would_repeat; "held up by day 4" is a note token (no column for it).
Time taken is not a rating: use `mealprep cooked --minutes N` (the phone form suggests the number).

The paste code is `MP1:` + urlsafe-base64 of compact JSON {"w": week, "r": [{"n": recipe, "t": taste,
"y": repeat, "d": difficulty, "h": held_up, "x": notes}]}, so it works offline: the phone makes it, you paste it.

From Python:
    rate_recipe(recipe, week, taste=None, repeat=None, difficulty=None, held_up=None, notes=None)
    merged(recipe=None) -> {(week, recipe): Rating}      summary(recipe) -> Summary | None
    encode(week, entries) / decode(code) -> (week, entries)
"""
from __future__ import annotations

import base64
import json
import re
import sys
from dataclasses import dataclass, field

from . import db

PREFIX = "MP1:"
HELD = re.compile(r"\s*\[held up by day 4: (yes|no)\]")


class RateError(Exception):
    """str(e) is one actionable line."""


@dataclass
class Rating:
    week: str
    recipe: str
    taste: int | None = None
    repeat: bool | None = None
    difficulty: int | None = None
    held_up: bool | None = None
    notes: list = field(default_factory=list)


@dataclass(frozen=True)
class Summary:
    recipe: str
    taste: float | None          # mean over weeks that have one
    repeat: bool | None          # the most recent answer
    held_up: bool | None
    difficulty: float | None
    last_week: str
    notes: tuple                 # most recent week that has notes, in order
    notes_week: str = ""


def _yn(v, name):
    if v is None or isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("y", "yes", "true", "1"):
        return True
    if s in ("n", "no", "false", "0"):
        return False
    raise RateError(f"{name}: expected y or n, got {v!r}")


def _scale(v, name):
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise RateError(f"{name}: expected a number 1-5, got {v!r}") from None
    if not 1 <= n <= 5:
        raise RateError(f"{name}: expected 1-5, got {n}")
    return n


def rate_recipe(recipe, week, taste=None, repeat=None, difficulty=None, held_up=None, notes=None, conn=None):
    """Record one rating event; returns False (and writes nothing) when every field is empty."""
    taste, difficulty = _scale(taste, "taste"), _scale(difficulty, "difficulty")
    repeat, held_up = _yn(repeat, "repeat"), _yn(held_up, "held-up")
    notes = (notes or "").strip()
    if held_up is not None:
        notes = (notes + f" [held up by day 4: {'yes' if held_up else 'no'}]").strip()
    if taste is None and difficulty is None and repeat is None and not notes:
        return False
    db.record_rating(week, recipe, taste or 0, taste=taste, effort=difficulty, would_repeat=repeat,
                     notes=notes or None, conn=conn)
    return True


def merged(recipe=None) -> dict:
    out: dict = {}
    for row in db.ratings(recipe):
        r = out.setdefault((row["week"], row["recipe"]), Rating(row["week"], row["recipe"]))
        if row["taste"]:
            r.taste = row["taste"]
        if row["effort"]:
            r.difficulty = row["effort"]
        if row["would_repeat"] is not None:
            r.repeat = bool(row["would_repeat"])
        text = row["notes"] or ""
        if m := HELD.search(text):
            r.held_up = m.group(1) == "yes"
            text = HELD.sub("", text)
        text = text.strip()
        if text and text not in r.notes:
            r.notes.append(text)
    return out


def summaries() -> dict:
    by: dict = {}
    for (week, name), r in sorted(merged().items()):
        by.setdefault(name, []).append(r)
    out = {}
    for name, rs in by.items():
        mean = lambda xs: sum(xs) / len(xs) if xs else None
        tastes = [r.taste for r in rs if r.taste]
        # no taste given but "would repeat": count as a 4, so a favourite flagged only that way still recurs
        if not tastes:
            tastes = [4 for r in rs if r.repeat]
        reps = [r.repeat for r in rs if r.repeat is not None]
        helds = [r.held_up for r in rs if r.held_up is not None]
        withnotes = [r for r in rs if r.notes]
        out[name] = Summary(name, mean(tastes), reps[-1] if reps else None, helds[-1] if helds else None,
                            mean([r.difficulty for r in rs if r.difficulty]), rs[-1].week,
                            tuple(withnotes[-1].notes) if withnotes else (), withnotes[-1].week if withnotes else "")
    return out


def summary(recipe):
    return summaries().get(recipe)


def last_time(recipe, sums: dict | None = None) -> str:
    """'last time: too salty; thighs dry' for `mealprep plan`, or ''."""
    s = (sums if sums is not None else summaries()).get(recipe)
    if not s:
        return ""
    bits = list(s.notes)
    if s.held_up is False:
        bits.append("did not hold up to day 4")
    return ("last time: " + "; ".join(bits)) if bits else ""


# ---------------------------------------------------------------- lifecycle

GRADUATE_TASTE = 4        # taste >= this and repeat=y: candidate/trial -> library
RETIRE_TASTE = 2          # taste <= this, or repeat=n: -> retired (file moves to recipes/archive/)


def lifecycle_status(taste, repeat) -> str | None:
    """The status a trial recipe should have after a rating, from that week's merged answers:
    'retired' (repeat=n or taste <= 2), 'library' (taste >= 4 and repeat=y), 'trial' (rated, in between,
    or only one of the two answers), None (neither taste nor repeat given: no decision yet)."""
    if repeat is False or (taste is not None and taste <= RETIRE_TASTE):
        return "retired"
    if taste is not None and taste >= GRADUATE_TASTE and repeat is True:
        return "library"
    if taste is None and repeat is None:
        return None
    return "trial"


def advance(recipe, week, directory=None) -> str:
    """Apply the lifecycle after a rating of `recipe` for `week`: only candidate/trial recipes move.
    Returns a one-line message ('' when nothing changed). Retiring archives the file, never deletes it."""
    from . import recipe as recipe_mod
    try:
        path = recipe_mod.file_for(recipe, directory)
        status = recipe_mod.load_file(path).status
    except (FileNotFoundError, recipe_mod.RecipeError):
        return ""
    if status not in ("candidate", "trial"):
        return ""
    r = merged(recipe).get((week, recipe))
    new = lifecycle_status(r.taste, r.repeat) if r else None
    if new is None or new == status:
        return ""
    dest = recipe_mod.set_status(recipe, new, directory)
    return {"library": f"{recipe}: graduated to the library",
            "retired": f"{recipe}: retired, moved to {dest}",
            "trial": f"{recipe}: stays on trial for one more go"}[new]


# ---------------------------------------------------------------- paste code

def encode(week, entries) -> str:
    raw = json.dumps({"w": week, "r": entries}, separators=(",", ":"), ensure_ascii=False).encode()
    return PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode(code: str):
    code = code.strip()
    if not code.startswith(PREFIX):
        raise RateError(f"not a rating code (should start with {PREFIX})")
    body = re.sub(r"\s+", "", code[len(PREFIX):])
    try:
        d = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode())
        week, entries = d["w"], d["r"]
        assert isinstance(week, str) and all(isinstance(e, dict) and e.get("n") for e in entries)
    except Exception:
        raise RateError("could not read that rating code; copy the whole text from the phone page") from None
    return week, entries


def apply_code(code: str, log=print) -> int:
    week, entries = decode(code)
    n = 0
    for e in entries:
        if rate_recipe(e["n"], week, e.get("t"), e.get("y"), e.get("d"), e.get("h"), e.get("x")):
            n += 1
            log(f"rated {e['n']} ({week})")
            if msg := advance(e["n"], week):
                log(msg)
    if not n:
        log("nothing to record: every field in that code was empty")
    return 0


# ---------------------------------------------------------------- CLI

def _resolve_recipe(name):
    from . import recipe as recipe_mod
    slug = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    names = [r.name for r in recipe_mod.load_all(include_unplanned=True)]   # candidates/trials get rated too
    for n in names:
        if n == name or slug(n) == slug(name):
            return n
    raise RateError(f"no recipe {name!r}; known: {', '.join(sorted(names)) or '(none)'}")


def _default_week(recipe):
    from . import history
    planned = db.planned_by_week()
    weeks = sorted(w for w, rs in planned.items() if recipe in rs)
    return weeks[-1] if weeks else history.next_cook_day().isoformat()


def _ask(prompt, conv, name):
    while True:
        s = input(prompt + " ").strip()
        if not s:
            return None
        try:
            return conv(s, name) if conv is not str else s
        except RateError as e:
            print(e)


def format_show(recipe=None) -> str:
    rows = [r for r in sorted(merged(recipe).values(), key=lambda r: (r.recipe, r.week))]
    if not rows:
        return "no ratings yet"
    yn = {True: "yes", False: "no", None: "-"}
    return "\n".join(f"{r.recipe}  {r.week}  taste {r.taste or '-'}  repeat {yn[r.repeat]}  difficulty {r.difficulty or '-'}"
                     f"  held up {yn[r.held_up]}" + (f"  notes: {'; '.join(r.notes)}" if r.notes else "") for r in rows)


def _cmd(args):
    try:
        if args.paste:
            return apply_code(args.paste)
        if args.show:
            print(format_show(_resolve_recipe(args.recipe) if args.recipe else None))
            return 0
        if not args.recipe:
            raise RateError("give a recipe name (or --paste 'MP1:...', or --show)")
        recipe = _resolve_recipe(args.recipe)
        week = args.week or _default_week(recipe)
        vals = dict(taste=args.taste, repeat=args.repeat, difficulty=args.difficulty, held_up=args.held_up,
                    notes=args.notes)
        if all(v is None for v in vals.values()):
            if not sys.stdin.isatty():
                raise RateError("nothing to record: pass --taste/--repeat/--difficulty/--held-up/--notes")
            print(f"Rating {recipe} (cooked {week}). Enter skips a question.")
            vals = dict(taste=_ask("Taste 1-5?", _scale, "taste"),
                        repeat=_ask("Cook it again (y/n)?", _yn, "repeat"),
                        difficulty=_ask("Difficulty 1-5?", _scale, "difficulty"),
                        held_up=_ask("Held up to day 4 (y/n, skip if not eaten yet)?", _yn, "held-up"),
                        notes=_ask("Notes?", str, "notes"))
        if not rate_recipe(recipe, week, **vals):
            print("nothing to record")
            return 0
        print(f"rated {recipe} ({week}); summary: {format_show(recipe).splitlines()[-1]}")
        if msg := advance(recipe, week):
            print(msg)
        return 0
    except RateError as e:
        print(f"mealprep rate: {e}")
        return 1
    except Exception as e:                      # recipe library errors etc.
        if type(e).__name__ in ("RecipeError", "ConfigError"):
            print(f"mealprep rate: {e}")
            return 1
        raise


def register(sub):
    p = sub.add_parser("rate", help="record how a recipe went (taste, repeat, difficulty, notes); feeds recipe choice")
    p.add_argument("recipe", nargs="?")
    p.add_argument("--week", help="cook date YYYY-MM-DD (default: the latest plan containing the recipe)")
    p.add_argument("--taste", type=int, help="1-5")
    p.add_argument("--repeat", help="y/n: cook it again?")
    p.add_argument("--difficulty", type=int, help="1-5")
    p.add_argument("--held-up", dest="held_up", help="y/n: still good on day 4?")
    p.add_argument("--notes")
    p.add_argument("--paste", metavar="CODE", help="ingest the code from the phone page")
    p.add_argument("--show", action="store_true", help="print merged ratings (of RECIPE if given)")
    p.set_defaults(func=_cmd)
