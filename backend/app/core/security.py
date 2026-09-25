"""Password hashing + stateless bearer tokens.

- Passwords: bcrypt (adaptive hash, salted, never stored plaintext).
- Tokens: HMAC-SHA256 signed `uid.exp` payloads — no session table needed.
  Signature key comes from SECRET_KEY; when unset we fall back to a random
  per-process key (tokens then die on restart — fine for dev, logged loudly).
"""

import base64
import hashlib
import hmac
import json
import secrets
import structlog
import time
from typing import Optional

import bcrypt

from app.core.config import settings

logger = structlog.get_logger()

TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 days


def _secret_key() -> bytes:
    key = settings.SECRET_KEY
    if not key:
        logger.warning("secret_key_unset", msg="SECRET_KEY empty — auth tokens will not survive restarts; set SECRET_KEY in .env for production use")
        return secrets.token_bytes(32)
    return key.encode("utf-8")


_SECRET = _secret_key()


# ---------------------------------------------------------------- passwords

def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("ascii"))
    except ValueError:
        return False


# ------------------------------------------------------------------- tokens

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: bytes) -> str:
    return _b64e(hmac.new(_SECRET, payload, hashlib.sha256).digest())


def create_token(user_id: int, ttl: int = TOKEN_TTL_SECONDS) -> str:
    payload = json.dumps({"uid": user_id, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode("utf-8")
    return f"{_b64e(payload)}.{_sign(payload)}"


def parse_token(token: str) -> Optional[int]:
    """Return user_id if the token is valid and unexpired, else None."""
    try:
        payload_b64, sig = token.split(".", 1)
        payload = _b64d(payload_b64)
        if not hmac.compare_digest(_sign(payload), sig):
            return None
        data = json.loads(payload)
        if int(data["exp"]) < time.time():
            return None
        uid = int(data["uid"])
        return uid if uid > 0 else None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
