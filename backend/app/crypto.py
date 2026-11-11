import hashlib

from cryptography.fernet import Fernet

from .settings import get_settings


def _fernet() -> Fernet:
    return Fernet(get_settings().secrets_key.encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


def token_fingerprint(value: str) -> str:
    """Stable hash used to enforce one-agent-per-bot-token without storing plaintext."""
    key = get_settings().secrets_key.encode()
    return hashlib.blake2b(value.strip().encode(), key=key[:64], digest_size=32).hexdigest()


def mask(value: str) -> str:
    return "••••" + value[-4:] if len(value) > 4 else "••••"
