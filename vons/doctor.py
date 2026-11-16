"""Connectivity check for the "vons.com doesn't load on home internet" problem.

Times DNS, TCP, TLS and a handful of real endpoints (anonymous, no cookies), so a bad moment
can be told apart: whole site unreachable (network/DNS/Imperva) vs one backend hanging (Vons).
Appends one JSON line per run to ~/.config/vons/doctor.jsonl for comparing over time.
"""
import json
import socket
import ssl
import time
from datetime import datetime

import requests

from .client import KEY_AUTOSUGGEST, KEY_SEARCH
from . import config
from .session import CONF, UA

HOST = "www.vons.com"


def probes(store=None, zip_=None):
    """The endpoints to time, scoped to your store and ZIP (config.yaml `store_id`, `zip`)."""
    store, zip_ = store or config.require("store_id"), zip_ or config.require("zip")
    return {
        "home page": ("https://www.vons.com/", {}),
        "store flags": (f"https://www.vons.com/abs/pub/xapi/preload/webpreload/storeflags/{store}?zipcode={zip_}", {}),
        "autosuggest": (f"https://www.vons.com/abs/pub/xapi/search/autosuggest?q=milk&storeId={store}&banner=vons",
                        {"ocp-apim-subscription-key": KEY_AUTOSUGGEST}),
        "product search": ("https://www.vons.com/abs/pub/xapi/pgmsearch/v1/search/products?pageurl=https://www.vons.com"
                           "&url=https://www.vons.com&request-id=1&pagename=search&rows=1&start=0&search-type=keyword"
                           f"&storeid={store}&q=milk&dvid=web-4.1search&channel=delivery&banner=vons",
                           {"ocp-apim-subscription-key": KEY_SEARCH}),
    }


def _timed(fn):
    t = time.time()
    try:
        return fn(), round(time.time() - t, 2), None
    except Exception as e:
        return None, round(time.time() - t, 2), f"{type(e).__name__}: {e}"[:200]


def run(timeout=15):
    rec = {"at": datetime.now().isoformat(timespec="seconds")}
    try:
        rec["public_ip"] = requests.get("https://ifconfig.me/ip", timeout=5).text.strip()
    except Exception:
        rec["public_ip"] = None
    addrs, rec["dns_s"], rec["dns_err"] = _timed(lambda: sorted({a[4][0] for a in socket.getaddrinfo(HOST, 443)}))
    rec["addrs"] = addrs
    if addrs:
        def tls():
            with socket.create_connection((addrs[0], 443), timeout=timeout) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST):
                    return True
        _, rec["tls_s"], rec["tls_err"] = _timed(tls)
    rec["probes"] = {}
    for name, (url, headers) in probes().items():
        r, secs, err = _timed(lambda: requests.get(url, headers={"User-Agent": UA, **headers}, timeout=timeout))
        rec["probes"][name] = {"status": r.status_code if r is not None else None, "s": secs, "err": err,
                               "imperva_block": bool(r is not None and "Incapsula" in r.text[:3000])}
    CONF.mkdir(parents=True, exist_ok=True)
    with open(CONF / "doctor.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def report(rec):
    print(f"{rec['at']}  public IP {rec['public_ip']}")
    print(f"  DNS  {rec['dns_s']}s  {rec['addrs'] or rec['dns_err']}")
    if "tls_s" in rec:
        print(f"  TLS  {rec['tls_s']}s  {'ok' if not rec['tls_err'] else rec['tls_err']}")
    for name, p in rec["probes"].items():
        state = p["err"] or ("BLOCKED by Imperva" if p["imperva_block"] else f"HTTP {p['status']}")
        print(f"  {name:15s} {p['s']:6.2f}s  {state}")
