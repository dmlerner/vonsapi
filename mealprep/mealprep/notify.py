"""Email the user via a configurable mail command (weekly.yaml `mail_command`, called as
`<cmd> send --to X --subject S --body-file F`). Never raises: returns (sent, detail).

    send(subject, body, to, runner=subprocess.run, mail_command=None) -> (bool, str)

Tests inject `runner`; nothing in the test suite sends mail.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from pathlib import Path



def send(subject: str, body: str, to: str | None = None, runner=subprocess.run,
         mail_command: str | None = None) -> tuple[bool, str]:
    if not to:
        return False, "no recipient: set `to:` in weekly.yaml"
    cmd = mail_command
    if not cmd:
        return False, "no mail command: set `mail_command:` in weekly.yaml (called as `<cmd> send --to X --subject S --body-file F`)"
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(body)
            name = f.name
        try:
            p = runner([*map(os.path.expanduser, shlex.split(cmd)), "send", "--to", to, "--subject", subject, "--body-file", name],
                       capture_output=True, text=True, timeout=120)
        finally:
            Path(name).unlink(missing_ok=True)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    return p.returncode == 0, out[:300]
