"""Every on-disk location mealprep uses. Never hardcode ~/.config/mealprep elsewhere.

MEALPREP_HOME overrides the base directory (tests set it to a tmp dir). Functions, not
constants, so the env var is read at call time. They only compute paths; use `ensure(p)` or
`home(create=True)` to make directories.
"""
import os
from pathlib import Path


def home(create: bool = False) -> Path:
    p = Path(os.environ.get("MEALPREP_HOME") or Path.home() / ".config" / "mealprep")
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def ensure(p: Path) -> Path:
    """Create the parent directory of file path `p` (or `p` itself if it has no suffix)."""
    (p if not p.suffix else p.parent).mkdir(parents=True, exist_ok=True)
    return p


def config_yaml() -> Path: return home() / "config.yaml"
def pantry_yaml() -> Path: return home() / "pantry.yaml"
def history_json() -> Path: return home() / "history.json"
def foods_json() -> Path: return home() / "foods.json"
def price_log() -> Path: return home() / "price_log.jsonl"
def fdc_db() -> Path: return home() / "fdc.sqlite"
def fdc_downloads() -> Path: return home() / "fdc"
def unit_overrides_yaml() -> Path: return home() / "unit_overrides.yaml"
def fdc_aliases_yaml() -> Path: return home() / "fdc_aliases.yaml"
def site_dir() -> Path: return home() / "site"
def mealprep_sqlite() -> Path: return home() / "mealprep.sqlite"
def logs_dir() -> Path: return home() / "logs"
def generate_log() -> Path: return home() / "generate_log.jsonl"
def archive_dir() -> Path: return home() / "archive"
def import_cache() -> Path: return home() / "import_cache"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def recipes_dir() -> Path:
    """The checked-in recipe library: <repo>/mealprep/recipes."""
    return Path(__file__).resolve().parents[1] / "recipes"


def plans_dir() -> Path: return home() / "plans"
def plan_json(week: str) -> Path: return plans_dir() / f"{week}.json"
def plan_orig_json(week: str) -> Path: return plans_dir() / f"{week}.orig.json"
