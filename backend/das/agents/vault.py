"""Encryption of "bring your own" API keys.

A key typed into the app is encrypted (Fernet: AES-128-CBC + HMAC-SHA256) before it is written to PostgreSQL and is
decrypted only in the worker, in memory, at the moment a model is called. The API never returns it; the UI shows
only the last four characters. The encryption key is derived from AGENT_KEY_SECRET (or SESSION_SECRET when that is
unset), which lives in the environment and never in the database, so a database dump or backup alone does not
reveal provider keys. Changing that secret makes stored keys unreadable: they must be entered again.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from ..config import get_settings


class KeyUnreadable(Exception):
    pass


def _fernet() -> Fernet:
    s = get_settings()
    secret = s.agent_key_secret or s.session_secret
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("das-agent-keys:" + secret).encode()).digest()))


def seal(api_key: str) -> tuple[str, str]:
    """(ciphertext, hint)"""
    k = api_key.strip()
    return _fernet().encrypt(k.encode()).decode(), ("…" + k[-4:]) if len(k) >= 12 else "…"


def unseal(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except (InvalidToken, ValueError) as e:
        raise KeyUnreadable("the stored API key cannot be decrypted (the server secret changed); enter the key again") from e
