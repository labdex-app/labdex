"""Running tools on code from a repository (ansible-playbook, tofu) away from labdex's own secrets.

A playbook, an ansible.cfg, an inventory script or an OpenTofu provider is code that runs on the
labdex machine. Without this it would run with everything labdex has: `secret.key`, the agents'
signing key, the database and labdex's environment (database password, OIDC secret …). So such a
tool starts through a small launcher (confine_exec.py) that locks itself with Landlock before it
runs the tool. The tool can then read the system, Python and the folders of its own run, and write
only to its own folders; labdex's data folder is out of reach except for the folders a run names,
and a run may not name the ones labdex keeps for itself. Its environment starts empty, with only
what a tool needs.

LABDEX_PLUGIN_SANDBOX (the same switch as for isolated plugins): `on` (default) confines when the
kernel has Landlock and says so in the log when it hasn't; `strict` refuses to run without
Landlock; `off` runs the tools without Landlock (the environment is still cleaned).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .base import PluginError

LAUNCHER = Path(__file__).resolve().with_name("confine_exec.py")
SYSTEM_READ = ["/usr", "/lib", "/lib32", "/lib64", "/bin", "/sbin", "/etc", "/opt", "/proc"]
DEVICES = ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/tty"]
# Folders and files in the data folder that labdex keeps for itself: never readable by a run, even
# when a setting points there. A new folder labdex keeps secrets or other instances' data in goes here.
PROTECTED = {"secret.key", "agent-signing.key", "agent-ca.key", "agent-ca.pem", "agent-bundles", "backups", "git",
             "plugins", "plugin-data", "plugin-staging", "pulumi", "flux", "labdex.db", "labdex.db-wal", "labdex.db-shm"}
# What a tool may see of labdex's environment: never labdex's own settings (LABDEX_DB holds a
# password, LABDEX_SECRET_KEY the key to every stored credential).
ENV_KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
ENV_KEEP_PREFIXES = ("ANSIBLE_",)


def environment(extra: dict | None = None) -> dict:
    """A clean environment for a tool: the basics from labdex's own, then `extra`."""
    env = {k: v for k, v in os.environ.items() if k in ENV_KEEP or k.startswith(ENV_KEEP_PREFIXES)}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env.update(extra or {})
    return env


def _data_dir() -> Path | None:
    from flask import current_app, has_app_context
    if not has_app_context():
        return None
    return Path(current_app.config["LABDEX_DATA_DIR"]).resolve()


def _sqlite_dir() -> Path | None:
    from flask import current_app
    uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if uri.startswith("sqlite:///"):
        return Path(uri.removeprefix("sqlite:///")).resolve().parent
    return None


def check_paths(paths) -> None:
    """Refuse folders a run must not get: the data folder itself, a folder that holds it or the
    database, and anything labdex keeps for itself inside it."""
    data = _data_dir()
    if data is None:
        return
    db = _sqlite_dir()
    for raw in paths:
        p = Path(raw).resolve()
        if p == data or data.is_relative_to(p):
            raise PluginError(f"{raw} holds labdex's data folder: a run can't be given it")
        if db is not None and (p == db or db.is_relative_to(p)):
            raise PluginError(f"{raw} holds labdex's database: a run can't be given it")
        if p.is_relative_to(data) and p.relative_to(data).parts[0] in PROTECTED:
            raise PluginError(f"{raw} is where labdex keeps its own files: a run can't be given it")


def carve(roots, hidden) -> list[str]:
    """`roots` with every path in `hidden` (folders or files) cut out. Landlock only grants, so a
    root that holds one (say /opt with the data in /opt/labdex/data) is replaced by its other
    entries, level by level down to the hidden path."""
    hidden = [Path(h).resolve() for h in hidden]
    out: list[str] = []
    todo = [Path(r) for r in roots]
    while todo:
        root = todo.pop()
        try:
            real = root.resolve()
        except OSError:
            continue
        if any(real == h or (h.is_dir() and real.is_relative_to(h)) for h in hidden):
            continue
        if not any(h != real and h.is_relative_to(real) for h in hidden):
            out.append(str(root))
            continue
        try:
            todo += list(real.iterdir())
        except OSError:
            continue
    return sorted(set(out))


def _database_files() -> list[Path]:
    from flask import current_app
    uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if not uri.startswith("sqlite:///"):
        return []
    db = Path(uri.removeprefix("sqlite:///")).resolve()
    return [db, *(db.with_name(db.name + s) for s in ("-wal", "-shm", "-journal"))]


def _python_roots() -> list[str]:
    from .sandbox import _python_roots as roots
    return roots()


def mode() -> str:
    from flask import current_app, has_app_context
    if not has_app_context():
        return "off"  # inside an isolated plugin's process: Landlock is on already
    return str(current_app.config.get("LABDEX_PLUGIN_SANDBOX", "on") or "on").strip().lower()


def command(cmd: list[str], *, read=(), write=(), own=(), log=None) -> list[str]:
    """`cmd`, started so that it can read the system, Python, `read` and `own`, and write only
    `write`. `read` and `write` are checked with check_paths first; `own` is for the plugin's own
    folder (signed code labdex installed), which may lie in labdex's plugins folder. Without Landlock (or with the sandbox off) the
    command is returned as it is, and the log says so."""
    from . import sandbox
    read, write = [str(p) for p in read if p], [str(p) for p in write if p]
    m = mode()
    if m == "off":
        return list(cmd)
    check_paths([*read, *write])
    if not sandbox.abi():
        if m == "strict":
            raise PluginError("this kernel has no Landlock, so tools that run a repository's code can't be confined "
                              "(LABDEX_PLUGIN_SANDBOX=strict)")
        if log:
            log("note: this kernel has no Landlock; the tool runs with a clean environment but could read labdex's files")
        return list(cmd)
    sandbox._harden()  # labdex's own memory and /proc/<pid>/environ: not readable by the tool
    exe = Path(cmd[0]).resolve()
    hidden = [p for p in (_data_dir(), *_database_files()) if p is not None]
    base = carve([*SYSTEM_READ, *_python_roots(), str(exe.parent)], hidden)
    spec = {"read": sorted({*base, *read, *(str(p) for p in own if p)}),
            "write": sorted({*write, "/dev/shm"}), "files_rw": DEVICES}
    return [sys.executable, "-I", str(LAUNCHER), json.dumps(spec), "--", *cmd]
