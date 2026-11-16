"""Pantry: staples (ok/low/out) and a stock list, in `paths.pantry_yaml()`.

    staples:
      olive oil: ok
      soy sauce: low
    stock:
      - {food: chicken thighs, grams: 907.2, where: freezer, added: 2026-10-20}

Food names are case-insensitive (stored lowercased, whitespace collapsed). Stock quantities are
grams internally; input may be "2 lb", "500 g", "8 oz" or a bare number (grams).
"""
import argparse
import datetime as dt
import re
from pathlib import Path

import yaml

from mealprep import paths
from mealprep.nutrition import MASS_G, normalize_unit

STATUSES = ("ok", "low", "out")
_QTY = re.compile(r"^\s*(\d+(?:\.\d+)?|\d+\s+\d+/\d+|\d+/\d+)\s*([A-Za-z.]*)\s*$")


def norm(food: str) -> str:
    return " ".join(str(food).lower().split())


def parse_mass(qty) -> float:
    """'2 lb' / '500g' / '1 1/2 kg' / 250 -> grams. Raises ValueError on non-mass units."""
    if isinstance(qty, (int, float)):
        return float(qty)
    m = _QTY.match(str(qty))
    if not m:
        raise ValueError(f"can't parse quantity {qty!r}")
    num = 0.0
    for part in m.group(1).split():
        if "/" in part:
            a, b = part.split("/")
            num += int(a) / int(b)
        else:
            num += float(part)
    unit = normalize_unit(m.group(2)) if m.group(2) else "g"
    if unit not in MASS_G:
        raise ValueError(f"{qty!r}: pantry stock is tracked by mass (g, kg, oz, lb)")
    return num * MASS_G[unit]


DEFAULT_STAPLES = Path(__file__).parent / "data" / "staples.yaml"


def default_staples() -> dict:
    """Shipped staples (always assumed ok until marked low/out in the user's pantry.yaml)."""
    data = yaml.safe_load(DEFAULT_STAPLES.read_text()) or {}
    return {norm(f): "ok" for f in data.get("staples") or []}


def load() -> dict:
    p = paths.pantry_yaml()
    data = yaml.safe_load(p.read_text()) if p.exists() else None
    data = data or {}
    staples = default_staples()
    staples.update({norm(k): str(v).lower() for k, v in (data.get("staples") or {}).items()})
    stock = []
    for e in data.get("stock") or []:
        e = dict(e)
        e["food"] = norm(e["food"])
        if "grams" not in e:
            e["grams"] = parse_mass(e.pop("qty", 0))
        stock.append(e)
    return {"staples": staples, "stock": stock}


def save(data: dict) -> None:
    p = paths.ensure(paths.pantry_yaml())
    defaults = default_staples()
    out = {"staples": {f: s for f, s in sorted(data["staples"].items()) if defaults.get(f) != s},
           "stock": [{**e, "grams": round(e["grams"], 1)} for e in data["stock"]]}
    p.write_text(yaml.safe_dump(out, sort_keys=False, default_flow_style=False))


# ---- staples
def set_staple(food: str, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    d = load()
    d["staples"][norm(food)] = status
    save(d)


def staple_status(food: str) -> str | None:
    return load()["staples"].get(norm(food))


def needed_staples() -> list[str]:
    """Staples marked low or out: they go on the next shopping list."""
    return sorted(f for f, s in load()["staples"].items() if s in ("low", "out"))


# ---- stock
def add_stock(food: str, qty, where: str = "", added: dt.date | None = None) -> None:
    """Add stock (e.g. pack leftovers). Merges into an existing entry of the same food and place."""
    g = parse_mass(qty)
    d = load()
    f, where = norm(food), where.strip()
    for e in d["stock"]:
        if e["food"] == f and e.get("where", "") == where:
            e["grams"] += g
            break
    else:
        d["stock"].append({"food": f, "grams": g, "where": where,
                           "added": added or dt.date.today()})
    save(d)


def in_stock(food: str) -> float:
    """Grams of `food` in stock (stock list only; staples are a separate ok/low/out flag)."""
    f = norm(food)
    return sum(e["grams"] for e in load()["stock"] if e["food"] == f)


def subtract(food: str, qty) -> float:
    """Use up `qty` of `food`, oldest entries first. Returns the shortfall in grams (0 if covered)."""
    need = parse_mass(qty)
    d = load()
    f = norm(food)
    for e in sorted((e for e in d["stock"] if e["food"] == f), key=lambda e: str(e.get("added", ""))):
        take = min(e["grams"], need)
        e["grams"] -= take
        need -= take
    d["stock"] = [e for e in d["stock"] if e["grams"] > 0.05]
    save(d)
    return max(need, 0.0)


# ---- CLI
def show() -> str:
    d = load()
    lines = ["staples:"]
    lines += [f"  {f}: {s}" for f, s in sorted(d["staples"].items())] or ["  (none)"]
    lines.append("stock:")
    lines += [f"  {e['food']}: {e['grams']:.0f} g" + (f" ({e['where']})" if e.get("where") else "")
              + (f" added {e['added']}" if e.get("added") else "") for e in d["stock"]] or ["  (none)"]
    return "\n".join(lines)


def _cmd(args):
    cmd = args.action
    if cmd is None or cmd == "show":
        print(show())
        return 0
    food = " ".join(args.food)
    if not food:
        print(f"pantry {cmd}: give a food name")
        return 2
    if cmd in STATUSES:
        set_staple(food, cmd)
        print(f"{norm(food)}: {cmd}")
    return 0


def register(sub):
    p = sub.add_parser("pantry", help="show the pantry, or mark a staple ok/low/out")
    p.add_argument("action", nargs="?", choices=["show", *STATUSES])
    p.add_argument("food", nargs="*")
    p.set_defaults(func=_cmd)
