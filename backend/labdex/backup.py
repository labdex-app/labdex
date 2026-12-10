"""Backups: the database plus the inventory YAML, as .tar.gz, encrypted with AES-256-GCM:

- with a passphrase (scrypt) when one is set for the backup, else
- to the vault's backup key (ECDH P-384 + HKDF-SHA384): written while the vault is sealed, and
  opened with the vault passphrase of the time (its wrapped keys travel in the file's header).

Unencrypted only when asked for explicitly. Files from 1.26 and older (LABDEX-BACKUP-1, scrypt
N=2^15) still open.

The database is in it twice on SQLite: labdex.db (a consistent snapshot of the
file) and database.json (a portable dump, see dbdump.py). On PostgreSQL only the
dump; it restores into either backend.

With Pulumi integrations, their stacks' state is in it too (pulumi-state.tar.gz; its secrets
are encrypted with each integration's state passphrase).

What a backup does NOT contain: secret.key. Secrets inside the database stay
encrypted with it, so a stolen backup doesn't reveal API keys or SSH keys, and
restoring them needs the original secret.key (keep it somewhere safe, offline).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import sqlite3
import tarfile
import tempfile
from datetime import datetime, UTC
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"LABDEX-BACKUP-1\n"  # 1.26 and older: salt, nonce, ciphertext; scrypt N=2^15
MAGIC2 = b"LABDEX-BACKUP-2\n"  # length-prefixed JSON header, then the ciphertext
PREFIX = "labdex-backup-"
SCRYPT_N = 2 ** 17
HKDF_INFO = b"labdex-backup-v2"


class BackupError(Exception):
    pass


def _key(passphrase: str, salt: bytes, n: int = 2 ** 15) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=8, p=1).derive(passphrase.encode())


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _pack(header: dict, key: bytes, data: bytes) -> bytes:
    nonce = os.urandom(12)
    header = {**header, "nonce": _b64(nonce)}
    raw = json.dumps(header, sort_keys=True).encode()
    head = MAGIC2 + len(raw).to_bytes(4, "big") + raw
    return head + AESGCM(key).encrypt(nonce, data, head)


def encrypt(data: bytes, passphrase: str) -> bytes:
    salt = os.urandom(16)
    return _pack({"mode": "passphrase", "kdf": f"scrypt:{SCRYPT_N}:8:1", "salt": _b64(salt)}, _key(passphrase, salt, SCRYPT_N), data)


def _shared(private, public) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA384(), length=32, salt=None, info=HKDF_INFO).derive(private.exchange(ec.ECDH(), public))


def encrypt_to_vault(data: bytes, recipient: dict) -> bytes:
    """Encrypt to the vault's backup key: only the public half is needed, so this works while
    the vault is sealed. The header carries the wrapped keys; the vault passphrase opens them."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    eph = ec.generate_private_key(ec.SECP384R1())
    key = _shared(eph, serialization.load_der_public_key(base64.b64decode(recipient["public"])))
    epk = eph.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return _pack({"mode": "vault", "epk": _b64(epk), "vault": {k: recipient[k] for k in ("private", "salt", "kdf", "wrapped")}}, key, data)


def _unpack(blob: bytes) -> tuple[dict, bytes, bytes]:
    n = int.from_bytes(blob[len(MAGIC2):len(MAGIC2) + 4], "big")
    end = len(MAGIC2) + 4 + n
    try:
        header = json.loads(blob[len(MAGIC2) + 4:end])
    except ValueError as exc:
        raise BackupError("the backup's header is damaged") from exc
    return header, blob[:end], blob[end:]


def encryption(blob: bytes) -> str:
    """passphrase, vault (the vault passphrase opens it) or '' (not encrypted)."""
    if blob.startswith(MAGIC):
        return "passphrase"
    if blob.startswith(MAGIC2):
        return _unpack(blob)[0].get("mode", "")
    return ""


def decrypt(blob: bytes, passphrase: str) -> bytes:
    if blob.startswith(MAGIC):
        body = blob[len(MAGIC):]
        salt, nonce, ct = body[:16], body[16:28], body[28:]
        try:
            return AESGCM(_key(passphrase, salt)).decrypt(nonce, ct, MAGIC)
        except Exception as exc:  # InvalidTag
            raise BackupError("wrong passphrase, or the file was modified") from exc
    if not blob.startswith(MAGIC2):
        raise BackupError("not an encrypted labdex backup")
    header, aad, ct = _unpack(blob)
    try:
        if header.get("mode") == "vault":
            from cryptography.hazmat.primitives import serialization
            from . import keyvault
            private = serialization.load_der_private_key(keyvault.open_backup_key(header["vault"], passphrase), None)
            key = _shared(private, serialization.load_der_public_key(base64.b64decode(header["epk"])))
        else:
            _, n, r, p = header["kdf"].split(":")
            key = Scrypt(salt=base64.b64decode(header["salt"]), length=32, n=int(n), r=int(r), p=int(p)).derive(passphrase.encode())
        return AESGCM(key).decrypt(base64.b64decode(header["nonce"]), ct, aad)
    except BackupError:
        raise
    except Exception as exc:  # InvalidTag, a damaged header
        what = "the vault passphrase (as it was when the backup was made)" if header.get("mode") == "vault" else "passphrase"
        raise BackupError(f"wrong {what}, or the file was modified") from exc


def is_encrypted(blob: bytes) -> bool:
    return blob.startswith((MAGIC, MAGIC2))


def snapshot_db(dest: Path) -> bool:
    """Copy the live SQLite database with the online backup API (consistent while running)."""
    from .models import db
    if db.engine.url.get_backend_name() != "sqlite":
        return False
    raw = db.engine.raw_connection()
    try:
        src = raw.driver_connection
        out = sqlite3.connect(dest)
        with out:
            src.backup(out)
        out.close()
    finally:
        raw.close()
    return True


def create(version: str, passphrase: str = "", unencrypted: bool = False) -> tuple[str, bytes, dict]:
    """(filename, bytes, manifest). Encrypted with the passphrase, else to the vault's backup
    key; without either, refused unless unencrypted=True."""
    recipient = None
    if not passphrase:
        from . import keyvault
        recipient = keyvault.backup_recipient()
        if recipient is None and not unencrypted:
            raise BackupError("backups are encrypted: set up the vault (its passphrase then opens every backup), "
                              "or give the backup a passphrase of its own")
    from . import inventory
    now = datetime.now(UTC)
    files: dict[str, bytes] = {"inventory.yaml": inventory.export_yaml().encode()}
    with tempfile.TemporaryDirectory(prefix="labdex-backup-") as tmp:
        dbfile = Path(tmp) / "labdex.db"
        if snapshot_db(dbfile):
            files["labdex.db"] = dbfile.read_bytes()
    from . import dbdump
    from .models import db
    with db.engine.connect() as conn:
        files["database.json"] = dbdump.dumps(conn)
    state = pulumi_state()
    if state:
        files["pulumi-state.tar.gz"] = state
    manifest = {
        "labdex": version, "created": now.isoformat(), "host": socket.gethostname(),
        "files": {n: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()},
        "secrets": "in the vault, sealed with its passphrase; older inline values are encrypted with secret.key, which is not in this backup",
    }
    files["manifest.json"] = json.dumps(manifest, indent=2).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), int(now.timestamp()), 0o600
            tar.addfile(info, io.BytesIO(data))
    data = buf.getvalue()
    name = f"{PREFIX}{now.strftime('%Y%m%d-%H%M%S')}.tar.gz"
    if passphrase:
        data, name, how = encrypt(data, passphrase), name + ".enc", "passphrase"
    elif recipient is not None:
        data, name, how = encrypt_to_vault(data, recipient), name + ".enc", "vault"
    else:
        how = ""
    manifest["encrypted"], manifest["encryption"] = bool(how), how or "none"
    return name, data, manifest


def pulumi_state() -> bytes:
    """The Pulumi integrations' stacks (data/pulumi/<integration>/.pulumi/…) as one .tar.gz,
    without the provider plugins and work folders Pulumi re-creates. b'' when there are none.
    Restore by unpacking it into the data folder: tar -xzf pulumi-state.tar.gz -C /data"""
    from flask import current_app, has_app_context
    if not has_app_context():
        return b""
    root = Path(current_app.config.get("LABDEX_DATA_DIR", "./data")) / "pulumi"
    if not root.is_dir():
        return b""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root.parent)
            if not path.is_file() or path.is_symlink() or {"home", "work"} & set(rel.parts[2:3]):
                continue
            tar.add(path, arcname=str(rel), recursive=False)
    return buf.getvalue() if any(root.rglob("*.json")) else b""


MAX_UNPACKED = 4 * 1024 ** 3  # a gzip bomb stops here


def open_archive(blob: bytes, passphrase: str = "") -> dict[str, bytes]:
    """Decrypt if needed and return the files, checking the manifest hashes."""
    if is_encrypted(blob):
        if not passphrase:
            raise BackupError("this backup is encrypted to the vault; give the vault passphrase" if encryption(blob) == "vault"
                              else "this backup is encrypted; give the passphrase")
        blob = decrypt(blob, passphrase)
    out, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        for m in tar:
            if not m.isfile() or "/" in m.name or m.name.startswith(".") or len(out) >= 32:
                raise BackupError(f"unexpected entry {m.name!r} in the archive")
            data = tar.extractfile(m).read(MAX_UNPACKED + 1 - total)
            total += len(data)
            if total > MAX_UNPACKED:
                raise BackupError("the archive unpacks to more than a backup can hold")
            out[m.name] = data
    manifest = json.loads(out.get("manifest.json", b"{}"))
    for n, meta in (manifest.get("files") or {}).items():
        if hashlib.sha256(out.get(n, b"")).hexdigest() != meta["sha256"]:
            raise BackupError(f"{n} doesn't match its checksum")
    return out
