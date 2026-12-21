"""Revealing single values of SOPS files in a site's repository (sopsreveal.py). Administrators
only, from a browser session that proved who it is in the last 5 minutes, one value at a time,
each reveal written to the history (who, which file and key, which commit; never the value).
Off unless LABDEX_SOPS_REVEAL lists files."""
from __future__ import annotations

import time

from flask import g, jsonify, session

from .. import audit, rbac, sopsreveal
from ..models import db
from . import body, bp, err

STEP_UP_SECONDS = 300


def _step_up_needed() -> str:
    """'' when fine, else how to prove it: 'password' (confirm it) or 'sign-in' (sign in again)."""
    p = g.principal
    if p.user and p.user.password_hash:
        return "" if time.time() - float(session.get("reauth_at") or 0) <= STEP_UP_SECONDS else "password"
    return "" if time.time() - float(session.get("fresh_at") or 0) <= STEP_UP_SECONDS else "sign-in"


def _gate():
    if not sopsreveal.enabled():
        return err(404, "revealing SOPS values is off (LABDEX_SOPS_REVEAL)")
    rbac.require_admin()
    if g.principal.via != "session":
        return err(403, "only a browser session reveals SOPS values")
    return None


@bp.get("/sops")
def sops_files():
    if not sopsreveal.enabled():
        return jsonify({"enabled": False, "files": []})
    refused = _gate()
    if refused:
        return refused
    return jsonify({"enabled": True, "key_ref": sopsreveal.key_ref(), "step_up": _step_up_needed(), "files": sopsreveal.listing()})


@bp.post("/sops/reveal")
def sops_reveal():
    """{site, path, key: [names…]}: one value."""
    refused = _gate()
    if refused:
        return refused
    how = _step_up_needed()
    if how:
        return err(403, "confirm who you are first", [{"field": "step_up", "message": how}])
    d = body()
    site, path, key = str(d.get("site") or "").strip().lower(), str(d.get("path") or "").strip().lstrip("/"), d.get("key")
    try:
        value, commit = sopsreveal.reveal(site, path, key)
    except sopsreveal.RevealError as exc:
        audit.record("reveal", "sops", f"{site}:{path}", summary=f"SOPS reveal refused for {path}#{_label(key)}: {exc.message}")
        db.session.commit()
        return err(exc.status, exc.message)
    audit.record("reveal", "sops", f"{site}:{path}", summary=f"revealed {path}#{_label(key)} at {commit[:10]}")
    db.session.commit()
    return jsonify({"value": value, "commit": commit})


def _label(key) -> str:
    return ".".join(str(k) for k in key) if isinstance(key, list) else "?"
