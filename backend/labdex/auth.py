"""Who is calling: session cookie, API token, or a trusted SSO header.

- Session: username/password login (plus a TOTP code where two-factor sign-in is on) or OpenID
  Connect. The cookie is HttpOnly, SameSite=Strict, Secure over HTTPS, and holds only a random
  session id; the session itself is a row on the server (UserSession), so signing out, signing
  out everywhere and changing the password end it for real.
- Token: `Authorization: Bearer ldx_…`; stored hashed, optionally read-only or expiring.
- SSO: a forward-auth proxy (e.g. Authentik via Traefik) sets LABDEX_SSO_HEADER;
  it's only trusted when the request comes straight from LABDEX_TRUSTED_PROXIES.

State-changing requests authenticated by cookie or SSO must carry
`X-Requested-With: labdex`, which browsers can't send cross-site without a
CORS preflight that labdex never allows.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import time
from collections import defaultdict
from datetime import timedelta

from flask import current_app, g, request, session
from flask.sessions import SecureCookieSessionInterface

from . import security
from .models import ApiToken, Group, User, UserSession, db, utcnow
from .rbac import Principal

CSRF_HEADER = ("X-Requested-With", "labdex")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# ------------------------------------------------------------- brute force
_failures: dict[str, list[float]] = defaultdict(list)
WINDOW, LIMIT = 300, 5


USER_LIMIT = 20  # failures for one username from anywhere, per WINDOW


def throttled(key: str, limit: int = LIMIT) -> int:
    """Seconds to wait before another attempt (0 = allowed)."""
    now = time.monotonic()
    recent = [t for t in _failures.get(key, []) if now - t < WINDOW]
    if recent:
        _failures[key] = recent
    else:
        _failures.pop(key, None)
    if len(recent) < limit:
        return 0
    return int(WINDOW - (now - recent[-limit])) + 1


def record_failure(key: str) -> None:
    if len(_failures) > 10000:  # random usernames must not grow this forever
        now = time.monotonic()
        for k in [k for k, v in _failures.items() if not v or now - v[-1] >= WINDOW]:
            _failures.pop(k, None)
    _failures[key].append(time.monotonic())


def client_ip() -> str:
    """The caller's address. Behind a trusted proxy: the last address in X-Forwarded-For that
    isn't one of the proxies (so one client's failures don't lock out everyone behind it)."""
    addr = request.remote_addr or ""
    if not _trusted_proxy():
        return addr
    nets = [ipaddress.ip_network(n, strict=False) for n in current_app.config.get("LABDEX_TRUSTED_PROXIES") or []]
    for hop in reversed([h.strip() for h in request.headers.get("X-Forwarded-For", "").split(",") if h.strip()]):
        try:
            ip = ipaddress.ip_address(hop)
        except ValueError:
            break
        if not any(ip in n for n in nets):
            return str(ip)
    return addr


def clear_failures(key: str) -> None:
    _failures.pop(key, None)


# ------------------------------------------------------------- resolution
def _trusted_proxy() -> bool:
    nets = current_app.config.get("LABDEX_TRUSTED_PROXIES") or []
    try:
        addr = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(n, strict=False) for n in nets)


def _sso_principal() -> Principal | None:
    header = current_app.config.get("LABDEX_SSO_HEADER")
    if not header or not request.headers.get(header) or not _trusted_proxy():
        return None
    username = request.headers[header].strip().lower()[:64]
    user = db.session.scalar(db.select(User).where(User.username == username))
    if user is None:
        if not current_app.config.get("LABDEX_SSO_AUTOCREATE"):
            return None
        user = User(username=username, display_name=username)
        db.session.add(user)
    gheader = current_app.config.get("LABDEX_SSO_GROUPS_HEADER")
    if gheader and request.headers.get(gheader):
        names = {n.strip() for n in request.headers[gheader].replace(";", ",").split(",") if n.strip()}
        user.groups = list(db.session.scalars(db.select(Group).where(Group.name.in_(names))))
    db.session.commit()
    return Principal(user, via="sso") if user.active else None


def _token_principal() -> Principal | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    full = auth[7:].strip()
    prefix = security.split_token(full)
    if prefix is None:
        return None
    tok = db.session.scalar(db.select(ApiToken).where(ApiToken.prefix == prefix))
    if tok is None or not security.same(tok.token_hash, security.hash_token(full)):
        return None
    if tok.expires_at and tok.expires_at < utcnow():
        return None
    if not tok.user.active:
        return None
    now = utcnow()
    if tok.last_used_at is None or now - tok.last_used_at > timedelta(minutes=5):
        tok.last_used_at = now
        db.session.commit()
    p = Principal(tok.user, via="token", read_only=tok.read_only, label=f"{tok.user.username} (token {tok.name})")
    p.token_id = tok.id
    p.token_secrets = bool(tok.secrets)
    return p


def _session_principal() -> Principal | None:
    sid = session.get("sid")
    if not sid:
        return None
    row = db.session.scalar(db.select(UserSession).where(UserSession.sid_hash == _sid_hash(sid)))
    now = utcnow()
    if row is None or row.expires_at < now:
        session.clear()
        return None
    user = row.user
    if not user.active or session.get("pwv") != _password_version(user):
        session.clear()
        return None
    if now - row.last_seen_at > timedelta(minutes=5):
        row.last_seen_at = now
        db.session.commit()
    p = Principal(user, via="session")
    p.session_pwv = session.get("pwv") or ""
    p.session_id = row.id
    p.pending = pending(user, row)
    return p


def _password_version(user: User) -> str:
    """Changes when the password changes, so old sessions end."""
    return security.hash_token(user.password_hash or user.username)[:12]


def _sid_hash(sid: str) -> str:
    return hashlib.sha384(b"labdex-session:" + sid.encode()).hexdigest()


# ------------------------------------------------------------- second factor
def mfa_policy() -> str:
    """Who must use two-factor sign-in with a password: admins (default), everyone, or off."""
    v = str(current_app.config.get("LABDEX_MFA") or "admins").strip().lower()
    return v if v in ("admins", "everyone", "off") else "admins"


def mfa_enabled(user: User) -> bool:
    return bool(user.mfa and user.mfa.get("secret"))


def mfa_required(user: User) -> bool:
    from . import demo
    if demo.enabled():
        return False  # everyone shares the demo account
    policy = mfa_policy()
    return policy == "everyone" or (policy == "admins" and bool(user.is_admin))


def pending(user: User, row: UserSession | None) -> str:
    """What a signed-in browser session must do before anything else: '' (nothing),
    'password_change' (the bootstrap administrator) or 'mfa_setup' (an administrator without a
    second factor). OpenID Connect sessions leave the second factor to the provider."""
    if row is not None and row.via == "password":
        if user.must_change_password:
            return "password_change"
        if not row.mfa and mfa_required(user):
            return "mfa_setup"
    return ""


def check_code(user: User, code: str) -> bool:
    """A TOTP code (each one works once) or an unused recovery code (then used up)."""
    if not mfa_enabled(user):
        return False
    vault = current_app.extensions["labdex"]["vault"]
    m = dict(user.mfa)
    try:
        secret = vault.decrypt(m["secret"])
    except security.Tampered:
        return False
    step = security.totp_counter(secret, code)
    if step is not None:
        if step <= int(m.get("step") or 0):
            return False  # replayed
        user.mfa = {**m, "step": step}
        return True
    h = security.hash_recovery(code)
    left = list(m.get("recovery") or [])
    for i, stored in enumerate(left):
        if hmac.compare_digest(stored, h):
            user.mfa = {**m, "recovery": left[:i] + left[i + 1:]}
            return True
    return False


def resolve() -> Principal:
    for fn in (_token_principal, _sso_principal, _session_principal):
        p = fn()
        if p is not None:
            return p
    return Principal(None)


def load_principal() -> None:
    g.principal = resolve()


def csrf_ok() -> bool:
    if request.method in SAFE_METHODS:
        return True
    p = g.get("principal")
    if p is not None and p.via == "token":
        return True
    return request.headers.get(CSRF_HEADER[0]) == CSRF_HEADER[1]


# ---------------------------------------------------------------- sessions
def login_session(user: User, via: str = "password", mfa: bool = False) -> UserSession:
    """A new server-side session for this browser (a fresh id: no fixation)."""
    now = utcnow()
    db.session.execute(db.delete(UserSession).where(UserSession.user_id == user.id, UserSession.expires_at < now))
    sid = secrets.token_urlsafe(32)
    row = UserSession(user=user, sid_hash=_sid_hash(sid), via=via, mfa=bool(mfa or via == "oidc"),
                      ip=client_ip()[:64], agent=(request.headers.get("User-Agent") or "")[:256],
                      created_at=now, last_seen_at=now, expires_at=now + current_app.permanent_session_lifetime)
    db.session.add(row)
    session.clear()
    session.permanent = True
    session["sid"] = sid
    session["pwv"] = _password_version(user)
    user.last_login = now
    return row


def current_session() -> UserSession | None:
    p = g.get("principal")
    sid = getattr(p, "session_id", None) if p is not None else None
    return db.session.get(UserSession, sid) if sid else None


def logout_session() -> None:
    row = current_session()
    if row is not None:
        db.session.delete(row)
        db.session.commit()
    session.clear()


def end_sessions(user: User, keep: int | None = None) -> int:
    """Sign the user out everywhere (but the session `keep`)."""
    q = db.delete(UserSession).where(UserSession.user_id == user.id)
    if keep:
        q = q.where(UserSession.id != keep)
    return db.session.execute(q).rowcount or 0


def user_count() -> int:
    return db.session.scalar(db.select(db.func.count()).select_from(User))


# ---------------------------------------------------------------- cookies
def https_request() -> bool:
    """Whether the browser reached labdex over HTTPS: directly, through a trusted proxy that
    says so (X-Forwarded-Proto), or as the public URL in the settings says."""
    if request.is_secure:
        return True
    if _trusted_proxy() and request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https":
        return True
    from . import naming
    try:
        return (naming.get_setting("public_url") or "").startswith("https://")
    except Exception:  # no database yet
        return False


def cookie_secure() -> bool:
    """LABDEX_COOKIE_SECURE true/false wins; unset, cookies are Secure whenever the request came
    over HTTPS (see https_request), so nobody has to remember the setting behind a proxy."""
    forced = current_app.config.get("SESSION_COOKIE_SECURE")
    if forced is not None:
        return bool(forced)
    return https_request()


class SessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app) -> bool:
        return cookie_secure()
