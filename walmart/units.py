"""Package sizes and unit prices out of product names ("... - 32 Oz", "Gallon, 128 fl oz", "18 Count").

Sizes are {kind: amount} with kind "mass" (ounces), "vol" (fluid ounces) or "ct" (count), so a
Vons "FAGE ... 32 Oz" and a Walmart "FAGE ..., 32 oz Tub" compare directly, and a quantity can be
scaled by the size ratio.
"""
import math
import re

_UNIT = {"oz": ("mass", 1.0), "ounce": ("mass", 1.0), "ounces": ("mass", 1.0),
         "lb": ("mass", 16.0), "lbs": ("mass", 16.0), "pound": ("mass", 16.0), "pounds": ("mass", 16.0),
         "g": ("mass", 0.035274), "kg": ("mass", 35.274),
         "floz": ("vol", 1.0), "gal": ("vol", 128.0), "gallon": ("vol", 128.0), "qt": ("vol", 32.0),
         "quart": ("vol", 32.0), "pt": ("vol", 16.0), "pint": ("vol", 16.0), "l": ("vol", 33.814),
         "liter": ("vol", 33.814), "liters": ("vol", 33.814), "litre": ("vol", 33.814), "litres": ("vol", 33.814),
         "ml": ("vol", 0.033814),
         "ct": ("ct", 1.0), "count": ("ct", 1.0), "pk": ("ct", 1.0), "pack": ("ct", 1.0), "each": ("ct", 1.0)}
_NUM = r"(\d+(?:\.\d+)?|\d*\.\d+)"
_SIZE = re.compile(_NUM + r"\s*[- ]?\s*(floz|oz|ounces?|lbs?|pounds?|gal|gallon|qt|quart|pt|pint|liters?|litres?|ml|kg|l|g|ct|count|pk|pack)\b")
_PACKOF = re.compile(r"(?:pack|case|box)\s+of\s+(\d+)")


def _norm(text):
    t = text.lower().replace("’", "'")
    t = re.sub(r"fl\.?\s*oz\.?", "floz", t)
    t = re.sub(r"fluid\s+ounces?", "floz", t)
    t = re.sub(r"\bhalf[- ]gallon\b", "0.5 gal", t)
    return re.sub(r"(?<![\d.] )(?<![\d.])\bgallon\b", "1 gal", t)   # a bare "Gallon" is one gallon


def parse_size(name):
    """{kind: amount} from every size mentioned in `name`; the part after ' - ' (Vons style) first."""
    t = _norm(name)
    segs = t.rsplit(" - ", 1)
    out = {}
    for seg in reversed(segs) if len(segs) == 2 else segs:
        for amt, unit in _SIZE.findall(seg):
            kind, mult = _UNIT[unit]
            out.setdefault(kind, float(amt) * mult)
        m = _PACKOF.search(seg)
        if m:
            out.setdefault("ct", float(m.group(1)))
    return out


def size_ratio(a, b):
    """(kind, a_amount / b_amount) for the first kind both sizes have, else None. Count first: when both
    name a count, any weight/volume may be per piece on one side and per box on the other."""
    for kind in ("ct", "mass", "vol"):
        if kind in a and kind in b and b[kind] > 0 and a[kind] > 0:
            return kind, a[kind] / b[kind]
    return None


def size_penalty(a, b):
    """0 for the same size, growing with |log ratio|, capped; a small flat penalty when unknown."""
    r = size_ratio(a, b)
    if r is None:
        return 0.15
    return min(1.5, abs(math.log(r[1])))   # 2x the size: -0.69; 3x: -1.1 (a 6 oz pack vs an 18 oz one)


_PER = re.compile(r"(\d+(?:\.\d+)?)\s*(¢|cents?)?\s*/\s*(fl\.?\s*oz|oz|lb|ct|count|ea|each|g|ml|l|qt|pt|gal)", re.I)
_PER_DOLLAR = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s*/\s*(fl\.?\s*oz|oz|lb|ct|count|ea|each|g|ml|l|qt|pt|gal)", re.I)


def parse_unit_price(text):
    """'15.4 ¢/oz' -> (0.154, 'oz'); '$2.50/lb' -> (2.5, 'lb'); None if it isn't one."""
    if not text:
        return None
    m = _PER_DOLLAR.search(text)
    if m:
        return float(m.group(1)), re.sub(r"[ .]", "", m.group(2).lower())
    m = _PER.search(text)
    if m:
        amt = float(m.group(1)) / (100 if m.group(2) else 1)
        return amt, re.sub(r"[ .]", "", m.group(3).lower())
    return None
