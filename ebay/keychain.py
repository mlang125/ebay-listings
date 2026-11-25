"""Read and write secrets: the macOS login Keychain on the Mac, or a locked-down JSON file on a server.

On a server (no Keychain), set SECRETS_FILE in .env to a file only the app's user can read, e.g.
/etc/ebay-listings/secrets.json (outside the app folder, so backups and the repo never hold it). It maps
the same names the Keychain uses (account -> secret). deploy/export_secrets.py writes it from the Keychain.
"""

import json
import os
import subprocess
import tempfile

from . import config

SERVICE = "ebay-listings"
SECRETS_FILE = config._ENV_VALUES.get("SECRETS_FILE") or None


def _read_file():
    try:
        with open(SECRETS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def get(account):
    if SECRETS_FILE:
        return _read_file().get(account) or None
    result = subprocess.run(
        ["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def put(account, secret):
    if SECRETS_FILE:
        values = _read_file()
        values[account] = secret
        # Written to a private temp file and renamed, so a crash never leaves half a file (or a readable one).
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SECRETS_FILE), prefix=".secrets-")
        with os.fdopen(fd, "w") as f:
            json.dump(values, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SECRETS_FILE)
        return
    # -U updates the item if it already exists.
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", SERVICE, "-a", account, "-w", secret],
        check=True,
        capture_output=True,
    )
