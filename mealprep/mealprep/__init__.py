"""mealprep: weekly meal-prep plan + Vons cart. See ../docs/design.md and ../README.md."""
import sys
from pathlib import Path

# `vons` lives in the repo root (two levels up); make it importable however we're launched.
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))
