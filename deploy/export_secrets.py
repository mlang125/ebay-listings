"""Print the server's secrets file (JSON) from this Mac's Keychain, for deploy/move.sh to pipe straight to
the server (never written to disk here). The Claude key is left out on purpose: the server gets its own
key with a monthly spending limit (deploy/README.md), so a break-in there can't run up an unlimited bill.

    .venv/bin/python deploy/export_secrets.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ebay import config, keychain  # noqa: E402

NAMES = [config.ENV + "-cert-id", config.ENV + "-refresh-token", config.ENV + "-scopes",
         "usps-client-id", "usps-client-secret"]

found = {name: keychain.get(name) for name in NAMES}
missing = [n for n in NAMES[:2] if not found[n]]
if missing:
    raise SystemExit("Not in the Keychain: %s. Run `cli.py login` first." % ", ".join(missing))
json.dump({k: v for k, v in found.items() if v}, sys.stdout, indent=1)
