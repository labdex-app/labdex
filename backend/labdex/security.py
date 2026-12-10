"""Secrets: the app key, encryption of stored credentials, passwords and API tokens."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from werkzeug.security import check_password_hash, generate_password_hash

TOKEN_PREFIX = "ldx_"


def load_secret_key(data_dir: Path) -> str:
    """LABDEX_SECRET_KEY, or a random key created once in the data directory."""
    env = os.environ.get("LABDEX_SECRET_KEY", "")
    if env:
        return env
    path = data_dir / "secret.key"
    if path.exists():
        return path.read_text().strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    return key


class Tampered(Exception):
    """A value encrypted with the app key doesn't decrypt: the key changed or the value was edited."""


class Vault:
    """Encrypts with a key derived from the app key (secret.key): only what labdex must read without
    the sealed vault (one-off job parameters, two-factor secrets). Stored secret settings live in
    the KV vault (keyvault.py) as references; {"$enc": …} values from before 1.27 move there at the
    next unseal (secretstore.migrate_inline).

    New values are AES-256-GCM ({"$aes": …}); the Fernet (AES-128) values of older versions are
    still read."""

    AAD = b"labdex-app-key-v1"

    def __init__(self, secret_key: str):
        raw = hashlib.sha256(b"labdex-vault:" + secret_key.encode()).digest()
        self._f = Fernet(base64.urlsafe_b64encode(raw))
        self._k = hashlib.sha384(b"labdex-app-key-aes256:" + secret_key.encode()).digest()[:32]

    def encrypt(self, value: str) -> dict:
        nonce = os.urandom(12)
        return {"$aes": base64.b64encode(nonce + AESGCM(self._k).encrypt(nonce, value.encode(), self.AAD)).decode()}

    def decrypt(self, stored) -> str:
        """Raises Tampered instead of handing back a wrong or empty value."""
        if isinstance(stored, dict) and "$aes" in stored:
            try:
                raw = base64.b64decode(stored["$aes"])
                return AESGCM(self._k).decrypt(raw[:12], raw[12:], self.AAD).decode()
            except (InvalidTag, ValueError) as exc:
                raise Tampered("a stored secret doesn't decrypt: secret.key changed or the value was edited; enter it again") from exc
        if isinstance(stored, dict) and "$enc" in stored:
            try:
                return self._f.decrypt(stored["$enc"].encode()).decode()
            except InvalidToken as exc:
                raise Tampered("a stored secret doesn't decrypt: secret.key changed or the value was edited; enter it again") from exc
        return stored or ""


def is_inline(stored) -> bool:
    """A secret encrypted with the app key rather than a vault reference."""
    return isinstance(stored, dict) and ("$enc" in stored or "$aes" in stored)


# -------------------------------------------------------------------- passwords
MIN_PASSWORD = 10
# example and default passwords people copy from compose files and guides
KNOWN_PASSWORDS = {"change-me-please", "change-me-too", "changeme", "change-me", "changemeplease", "password", "password123",
                   "passw0rd", "administrator", "labdex-admin", "admin12345", "1234567890", "0123456789", "qwertyuiop",
                   "letmein123", "correct horse battery staple", "correcthorsebatterystaple"}


def password_problem(password: str, username: str = "") -> str:
    """Why a new password is refused, or '' when it's fine."""
    p = password or ""
    if len(p) < MIN_PASSWORD:
        return f"at least {MIN_PASSWORD} characters"
    low = p.lower()
    if low in KNOWN_PASSWORDS or low.startswith(("change-me", "changeme")):
        return "this is an example password from the docs; pick your own"
    if username and low == username.lower():
        return "not the user name"
    if len(set(p)) < 4:
        return "too few different characters"
    return ""


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify_password(stored: str, password: str) -> bool:
    return bool(stored) and check_password_hash(stored, password)


# ----------------------------------------------------------------------- tokens
def new_token() -> tuple[str, str, str]:
    """Returns (full token shown once, lookup prefix, hash to store)."""
    prefix = secrets.token_hex(4)
    secret = secrets.token_urlsafe(32)
    full = f"{TOKEN_PREFIX}{prefix}_{secret}"
    return full, prefix, hash_token(full)


def hash_token(full: str) -> str:
    return hashlib.sha256(full.encode()).hexdigest()


def split_token(full: str) -> str | None:
    """The lookup prefix of a token, or None if it doesn't look like ours."""
    if not full.startswith(TOKEN_PREFIX):
        return None
    parts = full[len(TOKEN_PREFIX):].split("_", 1)
    return parts[0] if len(parts) == 2 and len(parts[0]) == 8 else None


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# ------------------------------------------------------------ two-factor sign-in (TOTP)
# RFC 6238 with the parameters every authenticator app understands: HMAC-SHA1, 30 s, 6 digits.
# SHA-1 is fine here: HMAC keyed with a 160-bit secret, valid for 30 seconds.
TOTP_STEP, TOTP_DIGITS, TOTP_WINDOW = 30, 6, 1


def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def _b32(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp(secret: str, at: float | None = None, step: int = 0) -> str:
    import struct
    import time
    counter = int((time.time() if at is None else at) // TOTP_STEP) + step
    mac = hmac.new(_b32(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % 10 ** TOTP_DIGITS
    return str(code).zfill(TOTP_DIGITS)


def totp_counter(secret: str, code: str, at: float | None = None) -> int | None:
    """The time step the code belongs to (one step of clock drift either way), or None.
    Callers keep the last used step, so a code works once."""
    import time
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS:
        return None
    now = time.time() if at is None else at
    for step in range(-TOTP_WINDOW, TOTP_WINDOW + 1):
        if hmac.compare_digest(totp(secret, now, step), code):
            return int(now // TOTP_STEP) + step
    return None


def totp_uri(secret: str, account: str, issuer: str = "Labdex") -> str:
    from urllib.parse import quote
    return f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}"


def new_recovery_codes(n: int = 10) -> list[str]:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return ["-".join("".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(2)) for _ in range(n)]


def hash_recovery(code: str) -> str:
    return hashlib.sha384(b"labdex-recovery:" + "".join(str(code).lower().split()).replace("-", "").encode()).hexdigest()
