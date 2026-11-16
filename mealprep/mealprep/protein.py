"""Main protein of a recipe, derived from its foods (no recipe yaml edits needed).

    main_protein(recipe) -> str     'chicken', 'beef', 'pork', 'turkey', 'lamb', 'fish', 'shrimp', 'soy',
                                    'eggs', 'legume', ... or the protein food's own name if nothing matches.

Rule: look at the protein-category components (all components if there are none); the one that
supplies the most protein (grams x protein per 100 g) is the main one; its food name is matched against
KEYWORDS (first hit wins). An optional `main_protein:` key on the recipe (a `main_protein` attribute, or the
raw yaml data via main_protein_override()) wins over the derivation. The planner (plan.py) penalises
two recipes with the same main protein in one week and the same protein two weeks running.
"""
from __future__ import annotations

import re

# (protein, words). Matched on whole words of the food name, in this order (specific before generic).
KEYWORDS = (
    ("shrimp", ("shrimp", "prawn", "prawns")),
    ("fish", ("salmon", "cod", "tilapia", "tuna", "halibut", "trout", "mahi", "fish", "sardine", "sardines",
              "haddock", "snapper", "whitefish", "pollock")),
    ("turkey", ("turkey",)),
    ("chicken", ("chicken", "hen")),
    ("duck", ("duck",)),
    ("lamb", ("lamb", "mutton")),
    ("pork", ("pork", "bacon", "ham", "sausage", "carnitas", "prosciutto")),
    ("beef", ("beef", "steak", "chuck", "brisket", "sirloin", "veal", "bison")),
    ("soy", ("tofu", "tempeh", "edamame", "soy", "soybean", "soybeans", "seitan")),
    ("eggs", ("egg", "eggs")),
    ("legume", ("beans", "bean", "lentil", "lentils", "chickpea", "chickpeas", "garbanzo", "peas")),
    ("dairy", ("cottage", "yogurt", "paneer", "cheese", "skyr", "quark")),
)


def _words(text: str) -> set:
    return set(re.findall(r"[a-z]+", str(text).lower()))


def classify(food: str) -> str | None:
    w = _words(food)
    for protein, words in KEYWORDS:
        if w & set(words):
            return protein
    return None


def main_protein_override(raw) -> str | None:
    """`main_protein:` from raw recipe data (a dict), normalized; None if absent."""
    v = raw.get("main_protein") if isinstance(raw, dict) else None
    return str(v).strip().lower() or None if v else None


def _protein_g(c) -> float:
    try:
        return c.grams * c.nutrients_100g.protein_g / 100.0
    except (AttributeError, TypeError):
        return 0.0


def main_protein(recipe) -> str:
    over = getattr(recipe, "main_protein", None)
    if over:
        return str(over).strip().lower()
    comps = list(recipe.components)
    pool = [c for c in comps if c.category == "protein"] or comps
    if not pool:
        return "unknown"
    # animal / soy / egg proteins outrank legumes and dairy when both are in the protein category
    ranked = sorted(pool, key=_protein_g, reverse=True)
    found = [(c, classify(c.food)) for c in ranked]
    for c, p in found:
        if p and p not in ("legume", "dairy"):
            return p
    for c, p in found:
        if p:
            return p
    return " ".join(sorted(_words(ranked[0].food))) or "unknown"
