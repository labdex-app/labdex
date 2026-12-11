"""Sites: the parts of one infrastructure (`home`, `public`), each with its own hosts, networks,
integrations and credentials. Zones, naming rules, features, users and notification channels are
shared by every site.

Everything derived from the inventory (DNS records, firewall aliases, the Ansible inventory, DHCP)
can be built for one site: inside `scoped("home")` the generators only see that site's hosts and
networks. Integrations run scoped to their site, so the home firewall never gets public nodes and a
public DNS provider never gets home records, unless a custom alias names them on purpose.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar

from .models import DEFAULT_SITE, Host, Integration, Network, Site, db

SITE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
COLOUR_RE = re.compile(r"^#[0-9a-f]{6}$")

_scope: ContextVar[str | None] = ContextVar("labdex_site_scope", default=None)


# ------------------------------------------------------------------- scope
@contextmanager
def scoped(site: str | None):
    """Generators inside see only `site` ('' or None = every site)."""
    token = _scope.set(site or None)
    try:
        yield
    finally:
        _scope.reset(token)


def current() -> str | None:
    """The site the generators are limited to right now (None = every site)."""
    return _scope.get()


def hosts(q):
    """Limit a select(Host) to the current scope."""
    s = current()
    return q.where(Host.site == s) if s else q


def networks(q):
    """Limit a select(Network) to the current scope, plus the networks of shared sites."""
    s = current()
    return q.where(Network.site.in_([s, *shared_codes()])) if s else q


def shared_codes() -> list[str]:
    """Sites whose networks every site can use (a mesh VPN that spans the others)."""
    return list(db.session.scalars(db.select(Site.code).where(Site.shared.is_(True))))


def network_open_to(net_site: str, host_site: str) -> bool:
    """Can a host of host_site have an address in a network of net_site?"""
    return net_site == host_site or net_site in shared_codes()


def in_scope(site: str) -> bool:
    s = current()
    return not s or site == s


def integrations(q):
    """Limit a select(Integration) to the current scope: its own integrations and those of every site ('')."""
    s = current()
    return q.where(Integration.site.in_((s, ""))) if s else q


def integration_in_scope(site: str | None) -> bool:
    """An integration (or its job) belongs here: it's of the current site, or of every site."""
    s = current()
    return not s or not site or site == s


# ------------------------------------------------------------ site paths
# The read endpoints that answer for one site under /api/sites/<site>/…, the way the UI's
# /sites/<site>/… pages ask for them. Everything else (users, zones, settings) is shared.
SITE_PATHS = frozenset({
    "agents", "aliases", "dashboard", "discovery", "dns", "history", "hosts", "integrations", "jobs", "lint", "nav",
    "networks", "patches", "search", "services", "topology", "workloads",
})


class SitePaths:
    """WSGI middleware: GET /api/sites/home/hosts?zone=X is GET /api/hosts?zone=X scoped to `home`.

    Rewriting before Flask routes the request keeps one handler per endpoint, and its endpoint name
    (permissions, caching) stays what it is without the site. /api/sites/<code>/export and /git stay
    the site admin's routes. The API hook (api/__init__.py) checks the site and sets the scope.
    """

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path.startswith("/api/sites/") and environ.get("REQUEST_METHOD") in ("GET", "HEAD"):
            parts = path.split("/")  # ['', 'api', 'sites', code, resource, ...]
            if len(parts) >= 5 and parts[3] and parts[4] in SITE_PATHS:
                environ["labdex.site"] = parts[3].lower()
                environ["PATH_INFO"] = "/api/" + "/".join(parts[4:])
        return self.app(environ, start_response)


# ------------------------------------------------------------------- sites
def all_sites() -> list[Site]:
    return list(db.session.scalars(db.select(Site).order_by(Site.position, Site.code)))


def codes() -> list[str]:
    return [s.code for s in all_sites()]


def default() -> str:
    """Where new hosts and networks go when nothing says otherwise: the first site."""
    first = db.session.scalar(db.select(Site.code).order_by(Site.position, Site.code).limit(1))
    return first or DEFAULT_SITE


def ensure_default() -> None:
    """Every inventory has at least one site."""
    if db.session.scalar(db.select(db.func.count()).select_from(Site)) == 0:
        db.session.add(Site(code=DEFAULT_SITE, name="Home", position=0))
        db.session.flush()


def exists(code: str) -> bool:
    return db.session.get(Site, code) is not None


def resolve(value, fallback: str | None = None) -> str:
    """The site a host or network names, or `fallback` (default: the first site)."""
    v = str(value or "").strip().lower()
    return v or fallback or default()


def usage(code: str) -> dict:
    count = lambda m, col: db.session.scalar(db.select(db.func.count()).select_from(m).where(col == code)) or 0
    return {"hosts": count(Host, Host.site), "networks": count(Network, Network.site), "integrations": count(Integration, Integration.site)}


def to_dict(s: Site, with_usage: bool = False) -> dict:
    d = {"code": s.code, "name": s.name or s.code, "description": s.description or "", "colour": s.colour or "", "shared": bool(s.shared)}
    if with_usage:
        d["usage"] = usage(s.code)
    return d


def save(data: dict, existing: Site | None = None) -> Site:
    from .store import ValidationError
    errors = []
    code = str(data.get("code") or (existing.code if existing else "")).strip().lower()
    if existing is not None and code != existing.code:
        if not SITE_RE.match(code):
            errors.append({"field": "code", "message": "lowercase letters, digits and dashes, starting with a letter (max 32)"})
        elif exists(code):
            errors.append({"field": "code", "message": f"site '{code}' already exists"})
    elif existing is None:
        if not SITE_RE.match(code):
            errors.append({"field": "code", "message": "lowercase letters, digits and dashes, starting with a letter (max 32)"})
        elif exists(code):
            errors.append({"field": "code", "message": f"site '{code}' already exists"})
    colour = str(data.get("colour") or "").strip().lower()
    if colour and not COLOUR_RE.match(colour):
        errors.append({"field": "colour", "message": "#rrggbb, or empty"})
    if errors:
        raise ValidationError(errors)
    if existing is not None and code != existing.code:
        was = existing.code
        existing = rename(existing, code)
        g = data.get("git")
        if isinstance(g, dict) and g.get("path") == f"labdex/{was}.yaml":
            data = {**data, "git": {**g, "path": f"labdex/{code}.yaml"}}
        if str(data.get("name") or "").strip() == was.capitalize():  # the old code's default name follows too
            data = {**data, "name": ""}
    s = existing or Site(code=code, position=(db.session.scalar(db.select(db.func.max(Site.position))) or 0) + 1)
    s.name = str(data.get("name") or "").strip()[:64] or code.capitalize()
    s.description = str(data.get("description") or "")
    s.colour = colour
    if "shared" in data:
        shared = bool(data.get("shared"))
        if existing is not None and s.shared and not shared:
            used = sorted({i.host.name for n in db.session.scalars(db.select(Network).where(Network.site == s.code))
                           for i in n.interfaces if i.host.site != s.code})
            if used:
                raise ValidationError([{"field": "shared", "message": f"hosts of other sites have addresses in its networks ({', '.join(used[:3])}{', …' if len(used) > 3 else ''}); move them first"}])
        s.shared = shared
    if "git" in data:
        from . import gitsource
        old = s.git if existing else None
        s.git = gitsource.validate(code, data["git"] if isinstance(data["git"], dict) else None, old)
        keys = ("url", "branch", "path")
        if s.git is None or [s.git.get(k) for k in keys] != [(old or {}).get(k) for k in keys]:
            s.git_state = None  # another repository, branch or file: the next sync starts over
    if existing is None:
        db.session.add(s)
    db.session.flush()
    return s


def rename(s: Site, code: str) -> Site:
    """Give a site a new code. Its hosts, networks, integrations and the site: scopes of role
    bindings move along (also in integration selectors); a git file at the default path (labdex/<code>.yaml) follows the code,
    and its sync starts over there. The code is the primary key, so the site row is replaced."""
    from .models import RoleBinding
    old = s.code
    git = dict(s.git) if s.git else None
    moved = git is not None and git.get("path") == f"labdex/{old}.yaml"
    if moved:
        git["path"] = f"labdex/{code}.yaml"
    new = Site(code=code, name=code.capitalize() if (s.name or old.capitalize()) == old.capitalize() else s.name,
               description=s.description, colour=s.colour, position=s.position, shared=s.shared, git=git,
               git_state=None if moved else s.git_state)
    db.session.add(new)
    db.session.flush()
    for model in (Host, Network, Integration):
        db.session.execute(db.update(model).where(model.site == old).values(site=code))
    # site: scopes in role bindings and integration selectors (same syntax)
    for row, attr in [(rb, "scopes") for rb in db.session.scalars(db.select(RoleBinding))] + \
                     [(i, "selectors") for i in db.session.scalars(db.select(Integration))]:
        cur = list(getattr(row, attr) or [])
        upd = [f"site:{code}" if sc == f"site:{old}" else sc for sc in cur]
        if upd != cur:
            setattr(row, attr, upd)
    db.session.delete(s)
    db.session.flush()
    return new


def delete(s: Site) -> None:
    """Only an empty site goes, and never the last one."""
    from .store import ValidationError
    used = usage(s.code)
    if any(used.values()):
        what = ", ".join(f"{n} {k}" for k, n in used.items() if n)
        raise ValidationError([{"field": "code", "message": f"site '{s.code}' still has {what}; move or delete them first"}])
    if len(all_sites()) <= 1:
        raise ValidationError([{"field": "code", "message": "the last site can't be deleted"}])
    db.session.delete(s)
    db.session.flush()


def reorder(order: list[str]) -> None:
    pos = {c: i for i, c in enumerate(order)}
    for s in all_sites():
        s.position = pos.get(s.code, len(pos) + s.position)
    db.session.flush()
