"""Plausibility check for ingredient amounts: catches unit bugs (a jalapeno that solves to 1 g,
"2 lb" parsed as 2 g, a bare number that was meant as a count).

    mealprep sanity [recipe ...]      check recipes/*.yaml (exit 1 if anything is implausible)

From Python (pure functions, no DB needed; reuse them in the candidate filter):
    check_amount(food, category, grams) -> str | None     reason it is implausible, or None
    check_grams(recipe, grams=None)     -> [Issue]        every component of a Recipe; `grams` = a
                                                          component-ordered sequence (a solver candidate)
    check_recipes(recipes=None)         -> [Issue]        whole library (default recipe.load_all())

Amounts are grams for the WHOLE batch (any servings count), so the bands are wide: they only catch
order-of-magnitude mistakes. The first matching keyword group wins, else the category band applies.
Note: recipe.parse_qty treats a bare YAML number as grams (`qty: 1` is 1 g); write "1 each" for a count.
"""
import unicodedata
from dataclasses import dataclass

# (keywords matched as substrings of the lowercase food name, min g, max g)
KEYWORD_BANDS = (
    (("chillies", "chilies", "chiles"), 3, 400),                            # fresh/dried whole chilies, not cayenne powder
    (("bay leaf",), 0.1, 20),
    (("powder", "cumin", "oregano", "thyme", "paprika", "turmeric", "cinnamon", "pepper flake", "cayenne",
      "rosemary", "nutmeg", "salt", "spice", "seasoning", "coriander", "clove", "cardamom", "masala",
      "anise", "mustard seed", "garam", "dried basil", "dried dill", "dried parsley", "dried mint", "dried chive",
      "ground ginger"), 0.05, 80),
    (("garlic",), 2, 150),
    (("ginger", "cilantro", "parsley", "basil", "mint", "dill", "chive", "lemongrass"), 1, 400),   # a tsp is 2 g
    (("jalapeno", "serrano", "habanero", "chili", "chile", "scallion", "green onion"), 3, 400),
    (("oil", "vinegar", "juice", "honey", "syrup", "soy sauce", "mustard", "paste", "sesame", "fish sauce",
      "worcestershire", "hot sauce", "sriracha"), 3, 500),
)
# protein floor 30 g: a secondary protein (4 slices of bacon, an egg, 2 oz of lentils) is a real ingredient
# sauce ceiling 3000 g: stock/water for a stew is 1-2 kg
CATEGORY_BANDS = {"protein": (30, 5000), "veg": (10, 4000), "carb": (15, 2000), "sauce": (0.05, 3000),
                  "other": (1, 2000)}
DEFAULT_BAND = (0.3, 5000)


@dataclass(frozen=True)
class Issue:
    recipe: str
    food: str
    category: str
    grams: float
    message: str

    def __str__(self):
        return f"{self.recipe}: {self.food} ({self.category}) {self.grams:g} g: {self.message}"


def band(food: str, category: str = "") -> tuple[float, float]:
    name = unicodedata.normalize("NFKD", food.lower()).encode("ascii", "ignore").decode()      # jalapeño -> jalapeno
    for words, lo, hi in KEYWORD_BANDS:
        if any(w in name for w in words):
            return lo, hi
    return CATEGORY_BANDS.get(category, DEFAULT_BAND)


def check_amount(food: str, category: str, grams: float) -> str | None:
    """None if `grams` of `food` (whole batch) is plausible, else why not."""
    lo, hi = band(food, category)
    if not grams == grams or grams <= 0:
        return f"amount {grams:g} g is not positive"
    if grams < lo:
        return f"{grams:g} g is below the plausible minimum {lo:g} g (unit bug? a bare number is grams)"
    if grams > hi:
        return f"{grams:g} g is above the plausible maximum {hi:g} g (unit bug?)"
    return None


def check_grams(recipe, grams=None) -> list[Issue]:
    """Issues for a Recipe; `grams` optionally replaces the recipe's amounts (component order)."""
    amounts = recipe.grams if grams is None else grams
    out = []
    for c, g in zip(recipe.components, amounts):
        if (why := check_amount(c.food, c.category, float(g))):
            out.append(Issue(recipe.name, c.food, c.category, float(g), why))
    return out


def check_recipes(recipes=None) -> list[Issue]:
    if recipes is None:
        from . import recipe
        recipes = recipe.load_all()
    return [i for r in recipes for i in check_grams(r)]


# ---------------------------------------------------------------- CLI

def _cmd(args):
    from . import recipe
    recipes = [recipe.load(n) for n in args.recipe] if args.recipe else recipe.load_all()
    issues = check_recipes(recipes)
    for i in issues:
        print(i)
    print(f"{len(recipes)} recipes, {len(issues)} implausible amounts")
    return 1 if issues else 0


def register(sub):
    p = sub.add_parser("sanity", help="flag implausible ingredient gram amounts (unit bugs) in recipes")
    p.add_argument("recipe", nargs="*")
    p.set_defaults(func=_cmd)
