"""HMAC-SHA256 over "<unix timestamp>.<message>", hex (contract §2). Same code as the marketplace."""
import hashlib
import hmac
import time

MAX_SKEW_SECONDS = 300


def sign(secret: str, timestamp: str, message: bytes) -> str:
    msg = str(timestamp).encode() + b"." + message
    return hmac.new((secret or "").encode(), msg, hashlib.sha256).hexdigest()


def verify(secret: str, timestamp: str, signature: str, message: bytes, max_skew: int = MAX_SKEW_SECONDS) -> bool:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - ts) > max_skew:
        return False
    return hmac.compare_digest(sign(secret, str(timestamp), message), signature or "")
