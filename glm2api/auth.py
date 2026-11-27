"""Admin authentication: secure password hashing + signed-cookie sessions.

No password is stored in plaintext or in env — on first run the dashboard shows a
setup screen to create the admin password (hashed with PBKDF2-HMAC-SHA256 and
stored in the /data SQLite DB).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

from . import db

_PBKDF2_ROUNDS = 200_000
SESSION_TTL = 7 * 24 * 3600  # 7 days
COOKIE_NAME = "glm2api_session"


# ---- password hashing -----------------------------------------------------
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), _PBKDF2_ROUNDS)
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# ---- admin password state -------------------------------------------------
def is_configured() -> bool:
    return db.get_setting("admin_password") is not None


def set_admin_password(password: str) -> None:
    db.set_setting("admin_password", hash_password(password))


def check_admin_password(password: str) -> bool:
    stored = db.get_setting("admin_password")
    return bool(stored) and verify_password(password, stored)


# ---- session signing ------------------------------------------------------
def _secret() -> bytes:
    s = db.get_setting("session_secret")
    if not s:
        s = os.urandom(32).hex()
        db.set_setting("session_secret", s)
    return s.encode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_session() -> str:
    payload = _b64(json.dumps({"exp": int(time.time()) + SESSION_TTL}).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def valid_session(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    payload, _, sig = token.partition(".")
    expected = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        return json.loads(_unb64(payload)).get("exp", 0) > time.time()
    except Exception:
        return False
