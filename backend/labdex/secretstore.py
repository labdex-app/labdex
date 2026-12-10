"""Secret references: what plugins and Ansible variables point at instead of holding a value.

Since 1.18 every secret lives in the vault (keyvault.py). A reference names an entry and a field:

    vault:hosts/srv-pm-pve-01/root#password     a field of an entry
    vault:wifi/iot                              an entry with one field (or a field named value)
    grafana-admin                               the older "global secret": vault:global/grafana-admin#value

Plugins store {"$ref": "<reference>"} in a secret setting; Ansible variables hold
{$secret: "<reference>"}. Values are read only while a job runs, from an unsealed vault.

The global secrets of 1.17 and before (the Secret table, encrypted with secret.key) move into
the vault as global/<name> the first time an administrator unseals it (migrate_legacy); until
then they still resolve from the old table.
"""
from __future__ import annotations

import re

from flask import current_app, has_request_context

from .models import Secret, VaultEntry, db

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")  # an older global secret's name
GLOBAL = "global/"


class RefError(Exception):
    """A reference that can't be used: unknown, sealed, or not allowed."""


# ---------------------------------------------------------------------------- parsing
def target(ref: str) -> tuple[str, str]:
    """(path, field) a reference points at; field '' = the entry's only field."""
    ref = str(ref or "").strip()
    if ref.startswith("vault:"):
        path, _, field = ref[6:].partition("#")
        return path.strip().strip("/").lower(), field.strip()
    return GLOBAL + ref.lower(), "value"


def label(ref: str) -> str:
    path, field = target(ref)
    return f"{path}#{field}" if field else path


def entry(ref: str) -> VaultEntry | None:
    return db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == target(ref)[0]))


def _field(e: VaultEntry, field: str) -> str | None:
    names = list(e.fields or [])
    if field:
        return field if field in names else None
    return names[0] if len(names) == 1 else ("value" if "value" in names else None)


def _legacy(ref: str) -> Secret | None:
    if str(ref).startswith("vault:"):
        return None
    return db.session.scalar(db.select(Secret).where(Secret.name == str(ref).lower()))


def exists(ref: str) -> bool:
    """Whether the reference points at something (no unsealing needed: field names are plain)."""
    e = entry(ref)
    if e is not None:
        return _field(e, target(ref)[1]) is not None
    return _legacy(ref) is not None


def reveal(ref: str) -> str | None:
    """The value, for a job that runs now. Never send it to a client. None: no such secret.
    Raises RefError when the vault is sealed."""
    from . import keyvault
    e = entry(ref)
    if e is not None:
        field = _field(e, target(ref)[1])
        if field is None:
            return None
        try:
            return keyvault.read(e)[field]
        except keyvault.Sealed:
            raise RefError(f"the vault is sealed, so {label(ref)} can't be read: an administrator unseals it") from None
    old = _legacy(ref)
    return None if old is None else current_app.extensions["labdex"]["vault"].decrypt(old.value)


# ----------------------------------------------------------------------------- rights
def may_reference(ref: str, principal=None) -> bool:
    """Pointing something at a secret makes labdex hand it out (to a plugin, to Ansible): only
    for those who may reveal it themselves (secret:apply on the entry)."""
    if principal is None:
        if not has_request_context():
            return True  # labdex itself (an import from the command line, a migration)
        from flask import g
        principal = getattr(g, "principal", None)
        if principal is None:
            return True
    from . import keyvault
    e = entry(ref)
    if e is not None:
        return principal.can("secret", "apply", keyvault.facts(e))
    return bool(principal.is_admin)  # an old global secret not moved yet


def check_new(old_refs, new_refs, field: str, must_exist: bool = True) -> list[dict]:
    """Errors for references that are new in this save: unknown ones (unless they may come later,
    like in Ansible variables, where lint points them out), and ones the caller may not hand out.
    References someone else saved before stay when others edit."""
    errors = []
    for ref in sorted(set(new_refs) - set(old_refs)):
        if not exists(ref):
            if must_exist:
                errors.append({"field": field, "message": f"no secret {label(ref)} in the vault"})
        elif not may_reference(ref):
            errors.append({"field": field, "message": f"pointing at {label(ref)} needs secret:apply on it"})
    return errors


def check_moved(old_refs, new_refs, changed: list[str], field: str) -> list[dict]:
    """Errors for references that stay while the save changes where they go (a URL, an address,
    a playbook, the hosts an integration covers): that hands the secret to somewhere new, so it
    takes secret:apply on it, like pointing at it for the first time. Typing the secret again
    (or pointing at another one you may hand out) also works."""
    if not changed:
        return []
    what = ", ".join(sorted(set(changed))[:5])
    return [{"field": field, "message": f"changing {what} sends {label(ref)} somewhere new: that needs secret:apply on it "
                                        "(or enter the secret again)"}
            for ref in sorted(set(old_refs) & set(new_refs)) if exists(ref) and not may_reference(ref)]


# ------------------------------------------------------- secrets typed into a form
OWNED_PREFIX = "labdex/"  # where secrets typed into labdex's own forms are kept


def owner_path(*parts: str) -> str:
    """A vault path for a secret typed into a form, like labdex/integrations/technitium/token."""
    clean = []
    for part in parts:
        p = re.sub(r"[^a-z0-9._-]+", "-", str(part).lower()).strip("-._")[:64] or "x"
        clean.append(p if p[0].isalnum() else "x" + p[:63])
    return OWNED_PREFIX + "/".join(clean)


def store_typed(owner: str, key: str, value: str, was, actor: str) -> str:
    """Keeps a secret typed into a form in the vault and returns the reference to store instead.
    The entry the setting pointed at before is updated when it is this owner's own; else a new
    one is made. Raises RefError when the vault is sealed or not set up."""
    from . import keyvault
    st = keyvault.status()
    if not st["initialized"]:
        raise RefError("secrets are kept in the vault: set it up first (Vault page), then enter this again")
    if st["sealed"]:
        raise RefError("the vault is sealed: an administrator unseals it, then enter this again")
    base = owner_path(*owner.split("/"), key)
    if isinstance(was, dict) and isinstance(was.get("$ref"), str):
        path, _ = target(was["$ref"])
        e = entry(was["$ref"])
        if e is not None and (path == base or path.startswith(base + "-")):
            keyvault.update(e, actor, fields={"value": value})
            return f"vault:{e.path}#value"
    path, n = base, 1
    while db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == path)) is not None:
        n += 1
        path = f"{base}-{n}"
    keyvault.create(path, {"value": value}, actor, description=f"entered in labdex's form for {owner} ({key})")
    return f"vault:{path}#value"


def _owned_objects():
    """(object, attribute, owner) for everything that keeps secret settings."""
    from .models import HostModule, Integration, JobTemplate, NotificationChannel
    for i in db.session.scalars(db.select(Integration)):
        yield i, "settings", f"integrations/{i.name}"
    for hm in db.session.scalars(db.select(HostModule)):
        yield hm, "settings", f"integrations/{hm.integration.name}/hosts/{hm.host_name}"
    for ch in db.session.scalars(db.select(NotificationChannel)):
        yield ch, "settings", f"notifications/{ch.name}"
    for t in db.session.scalars(db.select(JobTemplate)):
        yield t, "params", f"templates/{t.name}"


def inline_count() -> int:
    """Secret settings still encrypted with secret.key (moved into the vault at the next unseal)."""
    from .security import is_inline
    return sum(1 for obj, attr, _ in _owned_objects() for v in (getattr(obj, attr) or {}).values() if is_inline(v))


def migrate_inline(actor: str) -> tuple[list[str], list[str]]:
    """Moves secret settings typed in before 1.27 (encrypted with secret.key) into the unsealed
    vault under labdex/…, leaving references. Returns (moved, unreadable): values that no longer
    decrypt (secret.key changed) stay and have to be entered again."""
    from .security import Tampered, is_inline
    fernet = current_app.extensions["labdex"]["vault"]
    moved, bad = [], []
    for obj, attr, owner in list(_owned_objects()):
        values = dict(getattr(obj, attr) or {})
        changed = False
        for k, v in values.items():
            if not is_inline(v):
                continue
            try:
                plain = fernet.decrypt(v)
            except Tampered:
                bad.append(f"{owner}#{k}")
                continue
            values[k] = {"$ref": store_typed(owner, k, plain, None, actor)}
            moved.append(f"{owner}#{k}")
            changed = True
        if changed:
            setattr(obj, attr, values)
    if moved:
        db.session.flush()
    return moved, bad


# ------------------------------------------------------------------- who uses what
def refs_in_settings(settings: dict) -> set[str]:
    return _refs_in_settings(settings)


def _refs_in_settings(settings: dict) -> set[str]:
    return {v["$ref"] for v in (settings or {}).values() if isinstance(v, dict) and isinstance(v.get("$ref"), str)}


def all_refs() -> list[tuple[str, str]]:
    """(reference, who) for every reference labdex holds."""
    from . import ansiblevault
    from .models import Feature, Host, HostModule, Integration
    out = []
    for i in db.session.scalars(db.select(Integration)):
        out += [(r, i.name) for r in _refs_in_settings(i.settings)]
    for hm in db.session.scalars(db.select(HostModule)):
        out += [(r, f"{hm.integration.name}@{hm.host_name}") for r in _refs_in_settings(hm.settings)]
    for f in db.session.scalars(db.select(Feature)):
        out += [(r, f"feature {f.path}") for r in ansiblevault.refs(f.vars or {})]
    for h in db.session.scalars(db.select(Host).where(Host.vars.is_not(None))):
        out += [(r, f"host {h.name}") for r in ansiblevault.refs(h.vars or {})]
    from .models import JobTemplate, NotificationChannel
    for ch in db.session.scalars(db.select(NotificationChannel)):
        out += [(r, f"notification channel {ch.name}") for r in _refs_in_settings(ch.settings)]
    for t in db.session.scalars(db.select(JobTemplate)):
        out += [(r, f"job template {t.name}") for r in _refs_in_settings(t.params)]
    return out


def used_by(path: str) -> list[str]:
    """Who points at the vault entry at this path."""
    return sorted({who for ref, who in all_refs() if target(ref)[0] == path})


def rename(old_path: str, new_path: str) -> int:
    """An entry moved: every reference to it follows (written as vault:<new>#<field>)."""
    from . import ansiblevault
    from .models import Feature, Host, HostModule, Integration

    def moved(ref):
        path, field = target(ref)
        return f"vault:{new_path}#{field}" if field else f"vault:{new_path}"

    n = 0

    def fix_settings(obj, attr="settings"):
        nonlocal n
        current = getattr(obj, attr)
        if not current:
            return
        changed = {}
        for k, v in current.items():
            if isinstance(v, dict) and isinstance(v.get("$ref"), str) and target(v["$ref"])[0] == old_path:
                changed[k] = {"$ref": moved(v["$ref"])}
        if changed:
            setattr(obj, attr, {**current, **changed})
            n += len(changed)

    def fix_vars(obj):
        nonlocal n
        if obj.vars and any(target(r)[0] == old_path for r in ansiblevault.refs(obj.vars)):
            def swap(ref):
                nonlocal n
                if target(ref)[0] != old_path:
                    return {ansiblevault.REF: ref}
                n += 1
                return {ansiblevault.REF: moved(ref)}
            obj.vars = ansiblevault.replace(obj.vars, swap)

    for i in db.session.scalars(db.select(Integration)):
        fix_settings(i)
    for hm in db.session.scalars(db.select(HostModule)):
        fix_settings(hm)
    for f in db.session.scalars(db.select(Feature)):
        fix_vars(f)
    for h in db.session.scalars(db.select(Host).where(Host.vars.is_not(None))):
        fix_vars(h)
    from .models import JobTemplate, NotificationChannel
    for ch in db.session.scalars(db.select(NotificationChannel)):
        fix_settings(ch)
    for t in db.session.scalars(db.select(JobTemplate)):
        fix_settings(t, "params")
    return n


# ----------------------------------------------------------- the older global secrets
def migrate_legacy(actor: str) -> list[str]:
    """Moves the global secrets of 1.17 and before into the (unsealed) vault as global/<name>,
    field value. References by bare name keep working: they mean exactly that entry."""
    from . import keyvault
    moved = []
    fernet = current_app.extensions["labdex"]["vault"]
    for s in db.session.scalars(db.select(Secret).order_by(Secret.name)):
        path = GLOBAL + s.name
        if db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == path)) is None:
            keyvault.create(path, {"value": fernet.decrypt(s.value)}, actor, description=s.description or "")
        db.session.delete(s)
        moved.append(s.name)
    if moved:
        db.session.flush()
    return moved


def legacy_count() -> int:
    return len(list(db.session.scalars(db.select(Secret.id))))


# ------------------------------------------------- /api/secrets: global/ entries by name
def put(name: str, value: str, description: str | None, actor: str) -> VaultEntry:
    from . import keyvault
    e = entry(name)
    if e is None:
        return keyvault.create(GLOBAL + name, {"value": value}, actor, description=description or "")
    keyvault.update(e, actor, fields={"value": value} if value else None, description=description)
    return e


def to_dict(e: VaultEntry) -> dict:
    return {"name": e.path[len(GLOBAL):], "ref": f"vault:{e.path}#value", "description": e.description or "",
            "updated_at": e.updated_at.isoformat() + "Z" if e.updated_at else None, "updated_by": e.updated_by or "", "used_by": used_by(e.path)}
