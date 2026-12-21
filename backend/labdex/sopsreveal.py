"""Reveal single values from SOPS files in a site's git repository (break-glass passwords and the
like), off unless the operator lists the files.

    LABDEX_SOPS_REVEAL          site:path entries, comma separated (home:ansible/breakglass.sops.yaml);
                                empty: the whole feature is off
    LABDEX_SOPS_REVEAL_KEY_REF  vault reference of the age private key that opens them
                                (default vault:labdex/sops-reveal#age_key)

The list lives in the environment, not in the database, so nobody signed in to labdex can widen
it. The age key sits in the KV vault, so it's only usable while the vault is unsealed, and it
should be a key of its own that is a recipient of these files only, never the key that opens a
whole repository or the cluster's secrets. Each reveal decrypts one value at the site's last
synced commit, in a private temporary folder that is removed straight after; the value is never
logged, only who revealed which key of which file at which commit.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml
from flask import current_app

from . import gitsource, secretstore
from .models import Site, db

DEFAULT_KEY_REF = "vault:labdex/sops-reveal#age_key"
TIMEOUT = 30
SUFFIXES = {".yaml": "yaml", ".yml": "yaml", ".json": "json"}


class RevealError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.message, self.status = message, status


def allowed() -> dict[str, list[str]]:
    """{site: [paths]} from LABDEX_SOPS_REVEAL; entries that don't parse are ignored."""
    out: dict[str, list[str]] = {}
    for item in current_app.config.get("LABDEX_SOPS_REVEAL") or []:
        site, _, path = item.partition(":")
        path = path.strip().lstrip("/")
        if not site.strip() or not path or ".." in Path(path).parts or Path(path).suffix not in SUFFIXES:
            continue
        out.setdefault(site.strip().lower(), []).append(path)
    return out


def enabled() -> bool:
    return bool(allowed())


def key_ref() -> str:
    return current_app.config.get("LABDEX_SOPS_REVEAL_KEY_REF") or DEFAULT_KEY_REF


def _site(code: str, path: str) -> tuple[Site, dict, str]:
    if path not in allowed().get(code, []):
        raise RevealError("that file isn't listed in LABDEX_SOPS_REVEAL", 404)
    site = db.session.get(Site, code)
    cfg = gitsource.config(site) if site else None
    if cfg is None:
        raise RevealError(f"site '{code}' has no git repository", 404)
    commit = (site.git_state or {}).get("commit") or ""
    if not commit:
        raise RevealError("the site hasn't synced with git yet", 409)
    return site, cfg, commit


def _read(code: str, cfg: dict, commit: str, path: str) -> str:
    r = gitsource._git(code, cfg, "show", f"{commit}:{path}", check=False)
    if r.returncode != 0:
        raise RevealError(f"{path} isn't in the repository at {commit[:10]}", 404)
    return r.stdout


def _keys(node, prefix=()) -> list[list]:
    """Paths to the encrypted values (key names stay readable in a SOPS file, values don't)."""
    if isinstance(node, dict):
        return [k for name, v in node.items() if not (not prefix and name == "sops") for k in _keys(v, (*prefix, name))]
    if isinstance(node, list):
        return [k for i, v in enumerate(node) for k in _keys(v, (*prefix, i))]
    return [list(prefix)] if isinstance(node, str) and node.startswith("ENC[") else []


def listing() -> list[dict]:
    """Every listed file with its encrypted keys, or why it can't be read."""
    out = []
    for code, paths in sorted(allowed().items()):
        for path in paths:
            item = {"site": code, "path": path, "keys": [], "commit": "", "error": ""}
            try:
                _, cfg, commit = _site(code, path)
                item["commit"] = commit
                data = yaml.safe_load(_read(code, cfg, commit, path))
                if not isinstance(data, dict) or "sops" not in data:
                    raise RevealError("not a SOPS file")
                item["keys"] = _keys(data)
            except RevealError as exc:
                item["error"] = exc.message
            except gitsource.GitError as exc:
                current_app.logger.warning("SOPS listing: git couldn't read %s of site %s: %s", path, code, exc)
                item["error"] = "git couldn't read the repository (see the server log)"
            except yaml.YAMLError:
                item["error"] = "not a SOPS file"
            out.append(item)
    return out


def _clean_key(key) -> list:
    if not isinstance(key, list) or not key or len(key) > 16:
        raise RevealError("key: a list of names (and list positions)")
    for k in key:
        if isinstance(k, bool) or not isinstance(k, str | int) or (isinstance(k, str) and not k):
            raise RevealError("key: a list of names (and list positions)")
    return key


def reveal(code: str, path: str, key) -> tuple[str, str]:
    """(value, commit) of one encrypted key. Raises RevealError."""
    key = _clean_key(key)
    site, cfg, commit = _site(code, path)
    text = _read(code, cfg, commit, path)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise RevealError("not a SOPS file") from None
    if not isinstance(data, dict) or key not in _keys(data):
        raise RevealError("no such encrypted key in that file", 404)
    sops = shutil.which("sops")
    if not sops:
        raise RevealError("sops isn't installed in this labdex instance (build the image with ANSIBLE=1)", 501)
    ref = key_ref()
    try:
        age_key = secretstore.reveal(ref)
    except secretstore.RefError:
        raise RevealError(f"the vault is sealed, so {secretstore.label(ref)} can't be read: an administrator unseals it", 423) from None
    if not age_key:
        raise RevealError(f"no age key at {secretstore.label(ref)} in the vault", 409)
    with tempfile.TemporaryDirectory(prefix="labdex-sops-") as tmp:
        tmpp = Path(tmp)
        os.chmod(tmpp, 0o700)
        # fixed names: nothing from the request ends up in a path (sops picks the format by suffix)
        keyf, src = tmpp / "key.txt", tmpp / ("file.json" if SUFFIXES[Path(path).suffix] == "json" else "file.yaml")
        for f, body in ((keyf, age_key.strip() + "\n"), (src, text)):
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(body)
        # only this key: nothing from labdex's own environment (another SOPS_AGE_KEY, a key service)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SOPS_", "AWS_", "GOOGLE_", "AZURE_", "VAULT_"))}
        env.update(SOPS_AGE_KEY_FILE=str(keyf), SOPS_DISABLE_VERSION_CHECK="1", HOME=tmp, XDG_CONFIG_HOME=tmp)
        extract = "".join(f"[{json.dumps(k)}]" for k in key)
        try:
            r = subprocess.run([sops, "--decrypt", "--extract", extract, str(src)], capture_output=True, text=True,
                               env=env, timeout=TIMEOUT, cwd=tmp)
        except subprocess.TimeoutExpired:
            raise RevealError(f"sops took longer than {TIMEOUT} s", 504) from None
    if r.returncode != 0:
        # sops names the file and the recipients, never a value; it goes to the server log only
        current_app.logger.warning("SOPS reveal: sops failed on %s of site %s: %s", path, code, (r.stderr or "").strip()[:500])
        raise RevealError("sops couldn't decrypt it: is the reveal key a recipient of this file? (details in the server log)", 502)
    value = r.stdout
    return (value[:-1] if value.endswith("\n") else value), commit
