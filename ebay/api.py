"""Minimal JSON client for eBay's REST APIs."""

import json
import urllib.error
import urllib.request

from . import auth, config


class EbayError(Exception):
    """An error reply from eBay. str() is eBay's own explanation in plain words (for people);
    `body` keeps the raw reply for the server log."""

    def __init__(self, status, body):
        super().__init__(readable(status, body))
        self.status = status
        self.body = body

    @property
    def about_item(self):
        """True when eBay refused this one request (a bad condition, category, specific...), so the
        next item may still go through. Sign-in trouble and eBay outages would fail every item."""
        return isinstance(self.status, int) and 400 <= self.status < 500 and self.status not in (401, 403, 429)


def readable(status, body):
    """eBay's error messages out of its JSON reply ({"errors": [{"message", "longMessage"}]}), joined;
    the raw body when it isn't that shape."""
    try:
        errors = json.loads(body).get("errors") or []
        texts = [e.get("longMessage") or e.get("message") for e in errors if isinstance(e, dict)]
        texts = list(dict.fromkeys(t.strip() for t in texts if t and t.strip()))
    except (ValueError, TypeError, AttributeError):
        texts = []
    if texts:
        return " ".join(t if t.endswith(".") else t + "." for t in texts)
    return "eBay answered %s: %s" % (status, (body or "").strip()[:300] or "no details")


class ReadOnly(EbayError):
    def __init__(self, what):
        Exception.__init__(self, "EBAY_READ_ONLY is set in .env, so %s was not sent to eBay." % what)
        self.status = None
        self.body = None


def check_writable(what):
    if config.READ_ONLY:
        raise ReadOnly(what)


def call(method, path, body=None, headers=None):
    if method != "GET":
        check_writable("%s %s" % (method, path.split("?")[0]))
    all_headers = {
        "Authorization": "Bearer " + auth.access_token(),
        "Accept": "application/json",
        "Content-Language": "en-US",
        "X-EBAY-C-MARKETPLACE-ID": config.MARKETPLACE_ID,
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        all_headers["Content-Type"] = "application/json"
    all_headers.update(headers or {})
    req = urllib.request.Request(
        config.app()["api_base"] + path, data=data, headers=all_headers, method=method
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise EbayError(e.code, e.read().decode())
