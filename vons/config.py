"""Per-user settings: ~/.config/vons/config.yaml (copy config.example.yaml from the repo root).

Everything account- or household-specific lives there, not in the code: the login email, the
store and ZIP the search API is scoped to, where the automation Chrome listens, the mail tool that
reads the emailed sign-in code. VONS_HOME moves the whole ~/.config/vons directory (tests use it).
Delivery-slot and checkout settings stay in delivery.yaml (calendar_slots.py, checkout.py); the
CVV stays in secrets.yaml (0600).
"""
import os
from functools import lru_cache
from pathlib import Path

import yaml

CONF = Path(os.environ.get("VONS_HOME") or Path.home() / ".config" / "vons")
CONFIG_FILE = CONF / "config.yaml"

DEFAULTS = {
    "account_email": None,      # the vons.com login (passwordless: the code is emailed here)
    "store_id": None,           # your Vons store number (vons.com > store details, or `vons doctor` hint)
    "zip": None,                # delivery ZIP the store serves
    "timezone": "America/Los_Angeles",
    "chrome_cdp": "http://localhost:9333",   # Chrome started with --remote-debugging-port, signed in to vons.com
    # A CLI with `search QUERY -n N` and `show ID` subcommands, used to read Vons's emailed sign-in code
    # and order receipts. Optional: without it, `vons login` asks you to paste the code.
    "mail_command": None,
    # Direct (no-app) search mimics the Android app. These ids are what the app sends; any stable
    # value works. Unset ones get a fresh random value per run.
    "app_user_id": "",
    "app_visitor_id": None,
    "app_uuid": None,
    "app_sid": None,
    "wineshop_store_id": "",
    # `vons payment add` reads the card to save from here (yaml: number, expiry, cvv, name_on_card,
    # billing_zip, network). Keep it 0600, outside the repo.
    "card_file": "~/.config/vons/card.yaml",
    # Google OAuth client (desktop app JSON) for the optional calendar features (`vons slots --pick`,
    # `vons calendar-sync`). Unset = calendar features off; checkout falls back to the earliest slot.
    "google_oauth_client": None,
}


class ConfigError(RuntimeError):
    pass


@lru_cache(maxsize=None)
def load(path=None):
    path = Path(path) if path else CONFIG_FILE
    cfg = dict(DEFAULTS)
    try:
        cfg.update(yaml.safe_load(path.read_text()) or {})
    except FileNotFoundError:
        pass
    return cfg


def get(key):
    return load()[key]


def require(key):
    v = load().get(key)
    if v in (None, ""):
        raise ConfigError(f"set `{key}:` in {CONFIG_FILE} (see config.example.yaml)")
    return str(v)


def path(key):
    v = load().get(key)
    return Path(os.path.expanduser(v)) if v else None
