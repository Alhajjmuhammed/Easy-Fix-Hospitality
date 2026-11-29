"""
Calls this add-on makes to the marketplace (stdlib urllib, signed per contract §2).

- post_event():  POST webhook body to /integrations/hooks/<link_id>/
- signed_get():  GET /integrations/hooks/<link_id>/status/ and .../statement/
"""
import json
import time
import urllib.error
import urllib.request

from django.conf import settings

from .signing import sign

USER_AGENT = "EasyFix-Restaurant-marketplace-link/2"


class MarketplaceError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _timeout():
    return getattr(settings, "MARKETPLACE_LINK_HTTP_TIMEOUT", 10)


def _open(req):
    try:
        with urllib.request.urlopen(req, timeout=_timeout()) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return exc.code, body
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise MarketplaceError(f"Could not reach EasyFix Marketplace: {getattr(exc, 'reason', exc)}") from exc


def _error_text(status, body: bytes) -> str:
    try:
        reason = (json.loads(body or b"{}") or {}).get("error", "")
    except ValueError:
        reason = ""
    return f"EasyFix Marketplace answered {status}: {reason or body[:200].decode(errors='replace')}"


def post_event(link, body: dict) -> tuple[int, str]:
    """Send one webhook. Returns (status, error text); never raises for HTTP errors."""
    raw = json.dumps(body, separators=(",", ":"), default=str).encode()
    ts = str(int(time.time()))
    req = urllib.request.Request(
        link.hook_url(), data=raw, method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-EasyFix-Timestamp": ts,
            "X-EasyFix-Signature": sign(link.inbound_secret, ts, raw),
        },
    )
    status, resp_body = _open(req)
    return status, ("" if 200 <= status < 300 else _error_text(status, resp_body))


def signed_get(link, suffix: str, query: str = "") -> dict:
    """GET a marketplace endpoint signed over "GET <path>?<query>" exactly as sent."""
    path = link.hook_path(suffix) + (f"?{query}" if query else "")
    ts = str(int(time.time()))
    req = urllib.request.Request(
        link.marketplace_url.rstrip("/") + path, method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "X-EasyFix-Timestamp": ts,
            "X-EasyFix-Signature": sign(link.inbound_secret, ts, f"GET {path}".encode()),
        },
    )
    status, body = _open(req)
    if not 200 <= status < 300:
        raise MarketplaceError(_error_text(status, body), status=status)
    try:
        return json.loads(body or b"{}")
    except ValueError as exc:
        raise MarketplaceError("EasyFix Marketplace sent an unreadable answer.") from exc


def fetch_status(link) -> dict:
    return signed_get(link, "status/")


def fetch_statement(link, date_from, date_to) -> dict:
    return signed_get(link, "statement/", f"from={date_from.isoformat()}&to={date_to.isoformat()}")
