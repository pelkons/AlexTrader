"""Single-user login for the site: scrypt password hash, signed session cookie, CSRF tokens.

The site can pause trading and close every position, so it is protected even in the dry run.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from ..db import DEFAULT_DB

STATE_DIR = Path(os.environ.get("TRADER_WEB_STATE", DEFAULT_DB.parent))
AUTH_FILE = STATE_DIR / "web_auth.json"
SESSION_DAYS = 30
COOKIE = "trader_session"

_failures: dict[str, list[float]] = {}
MAX_FAILURES, WINDOW_S = 8, 15 * 60


def _load() -> dict:
    if not AUTH_FILE.exists():
        raise RuntimeError("Пароль сайта не задан: выполните `trader web-password`")
    return json.loads(AUTH_FILE.read_text())


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 2**20).hex()


def set_password(password: str) -> None:
    if len(password) < 12:
        raise ValueError("пароль должен быть не короче 12 символов")
    salt = secrets.token_bytes(16)
    old = json.loads(AUTH_FILE.read_text()) if AUTH_FILE.exists() else {}
    data = {
        "salt": salt.hex(),
        "hash": _hash(password, salt),
        # a new password also logs out every existing session
        "secret": secrets.token_hex(32),
        "created": old.get("created") or int(time.time()),
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = AUTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.chmod(tmp, 0o600)
    tmp.replace(AUTH_FILE)


def throttled(client: str) -> bool:
    now = time.time()
    recent = [t for t in _failures.get(client, []) if now - t < WINDOW_S]
    _failures[client] = recent
    return len(recent) >= MAX_FAILURES


def check_password(password: str, client: str) -> bool:
    data = _load()
    ok = hmac.compare_digest(_hash(password, bytes.fromhex(data["salt"])), data["hash"])
    if not ok:
        _failures.setdefault(client, []).append(time.time())
    else:
        _failures.pop(client, None)
    return ok


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session() -> str:
    secret = _load()["secret"]
    payload = base64.urlsafe_b64encode(json.dumps(
        {"exp": int(time.time()) + SESSION_DAYS * 86400, "sid": secrets.token_hex(16)}
    ).encode()).decode()
    return f"{payload}.{_sign(payload, secret)}"


def read_session(cookie: str | None) -> dict | None:
    if not cookie or "." not in cookie:
        return None
    try:
        secret = _load()["secret"]
    except RuntimeError:
        return None
    payload, sig = cookie.rsplit(".", 1)
    if not hmac.compare_digest(_sign(payload, secret), sig):
        return None
    data = json.loads(base64.urlsafe_b64decode(payload))
    if data.get("exp", 0) < time.time():
        return None
    return data


def csrf_token(session: dict) -> str:
    return _sign("csrf:" + session["sid"], _load()["secret"])


def csrf_ok(session: dict, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(csrf_token(session), token)
