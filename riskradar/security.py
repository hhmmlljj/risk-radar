"""Encryption of stored API keys, signed tokens for sessions / magic links / feedback links."""
import base64
import hashlib
import hmac
import json
import time

from cryptography.fernet import Fernet

from .config import settings


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(("enc:" + settings.secret_key).encode()).digest())
    return Fernet(key)


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode()).decode()


def email_hash(email: str) -> str:
    return hashlib.sha256(("email:" + email.strip().lower()).encode()).hexdigest()


def sign(payload: dict, ttl_seconds: int | None = None) -> str:
    body = dict(payload)
    if ttl_seconds:
        body["exp"] = int(time.time()) + ttl_seconds
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{mac}"


def verify(token: str) -> dict | None:
    try:
        raw, mac = token.rsplit(".", 1)
    except ValueError:
        return None
    expected = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except Exception:
        return None
    if "exp" in body and body["exp"] < time.time():
        return None
    return body


def mask(secret: str) -> str:
    """For display/logging: never show an API key."""
    return "****" + secret[-4:] if len(secret) > 8 else "****"
