from __future__ import annotations

from datetime import timedelta

import time

from flask import current_app, g, jsonify, session

from .. import audit, auth, demo, oidc, rbac, security, store
from ..models import ApiToken, User, db, utcnow
from . import body, bp, err


def me_dict(p: rbac.Principal) -> dict:
    u = p.user
    return {
        "id": u.id, "username": u.username, "display_name": u.display_name or u.username,
        "is_admin": p.is_admin, "via": p.via, "read_only": p.read_only,
        "groups": [gr.name for gr in u.groups], "permissions": p.summary(),
        "has_password": bool(u.password_hash),
        "mfa": {"enabled": auth.mfa_enabled(u), "required": auth.mfa_required(u) and p.via == "session",
                "recovery_left": len((u.mfa or {}).get("recovery") or [])},
        "pending": getattr(p, "pending", "") or "",
    }


@bp.get("/auth/status", endpoint="auth_status")
def auth_status():
    p = g.principal
    return jsonify({
        "setup_required": auth.user_count() == 0,
        "user": me_dict(p) if p.user else None,
        "sso": bool(current_app.config.get("LABDEX_SSO_HEADER")),
        "oidc": oidc.public_info(),
        "demo": demo.info(),
    })


@bp.post("/auth/setup", endpoint="auth_setup")
def auth_setup():
    if auth.user_count() > 0:
        return err(409, "setup is already done")
    data = body()
    user = _new_user(data, admin=True)
    db.session.flush()
    audit.record("create", "user", user.username, None, {"username": user.username, "is_admin": True},
                 summary="first administrator (setup)", actor=(user.username, "user"))
    row = auth.login_session(user)
    db.session.commit()
    return jsonify(_signed_in(user, row)), 201


def _signed_in(user: User, row) -> dict:
    p = rbac.Principal(user, via="session")
    p.pending = auth.pending(user, row)
    return me_dict(p)


def _new_user(data: dict, admin=False) -> User:
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))
    errors = []
    if not username or not username.replace("-", "").replace("_", "").replace(".", "").isalnum() or len(username) > 64:
        errors.append({"field": "username", "message": "letters, digits, '.', '-' and '_'"})
    elif db.session.scalar(db.select(User).where(User.username == username)):
        errors.append({"field": "username", "message": "already taken"})
    problem = security.password_problem(password, username)
    if problem:
        errors.append({"field": "password", "message": problem})
    if errors:
        raise store.ValidationError(errors)
    user = User(username=username, display_name=str(data.get("display_name") or username)[:128],
                password_hash=security.hash_password(password), is_admin=admin)
    db.session.add(user)
    return user


_DUMMY: list[str] = []


def _dummy_hash() -> str:
    if not _DUMMY:
        _DUMMY.append(security.hash_password("not-a-real-password"))
    return _DUMMY[0]


@bp.post("/auth/login", endpoint="auth_login")
def auth_login():
    """{username, password[, code]}. With two-factor sign-in on and no code, the answer is
    {"mfa_required": true}: send the code to /auth/login/mfa (or the whole thing again with code)."""
    data = body()
    username = str(data.get("username", "")).strip().lower()
    key, ukey = f"{auth.client_ip()}|{username}", f"*|{username}"
    wait = max(auth.throttled(key), auth.throttled(ukey, auth.USER_LIMIT))
    if wait:
        return err(429, f"too many attempts; try again in {wait} s")
    user = db.session.scalar(db.select(User).where(User.username == username))
    password = str(data.get("password", ""))
    if user is None:
        security.verify_password(_dummy_hash(), password)  # same cost as a real check
    if user is None or not user.active or not security.verify_password(user.password_hash, password):
        auth.record_failure(key)
        auth.record_failure(ukey)
        return err(401, "wrong username or password")
    if auth.mfa_enabled(user):
        if not data.get("code"):
            session.clear()
            session["mfa_uid"], session["mfa_at"] = user.id, time.time()
            return jsonify({"mfa_required": True})
        if not auth.check_code(user, str(data["code"])):
            auth.record_failure(key)
            auth.record_failure(ukey)
            db.session.commit()
            return err(401, "wrong code")
    auth.clear_failures(key)
    row = auth.login_session(user, mfa=auth.mfa_enabled(user))
    audit.record("login", "user", user.username, summary="logged in" + (" with a second factor" if row.mfa else ""),
                 actor=(user.username, "user"))
    db.session.commit()
    return jsonify(_signed_in(user, row))


MFA_PENDING_SECONDS = 300


@bp.post("/auth/login/mfa", endpoint="auth_login_mfa")
def auth_login_mfa():
    """{code}: the second step of a sign-in that answered mfa_required (within 5 minutes)."""
    uid, at = session.get("mfa_uid"), float(session.get("mfa_at") or 0)
    if not uid or time.time() - at > MFA_PENDING_SECONDS:
        session.clear()
        return err(401, "sign in again")
    user = db.session.get(User, uid)
    if user is None or not user.active:
        session.clear()
        return err(401, "sign in again")
    key = f"*|{user.username}|mfa"
    wait = auth.throttled(key)
    if wait:
        return err(429, f"too many attempts; try again in {wait} s")
    if not auth.check_code(user, str(body().get("code") or "")):
        auth.record_failure(key)
        db.session.commit()
        return err(401, "wrong code")
    auth.clear_failures(key)
    row = auth.login_session(user, mfa=True)
    audit.record("login", "user", user.username, summary="logged in with a second factor", actor=(user.username, "user"))
    db.session.commit()
    return jsonify(_signed_in(user, row))


@bp.post("/auth/logout")
def auth_logout():
    auth.logout_session()
    return "", 204


@bp.get("/auth/me")
def auth_me():
    return jsonify(me_dict(g.principal))


@bp.post("/auth/password")
def auth_password():
    p = g.principal
    if p.via != "session":
        return err(403, "change your password in the browser session")
    data = body()
    if not security.verify_password(p.user.password_hash, str(data.get("current", ""))):
        return err(422, "validation failed", [{"field": "current", "message": "wrong password"}])
    new = str(data.get("new", ""))
    problem = security.password_problem(new, p.user.username)
    if not problem and security.verify_password(p.user.password_hash, new):
        problem = "that's the current password"
    if problem:
        return err(422, "validation failed", [{"field": "new", "message": problem}])
    row = auth.current_session()
    p.user.password_hash = security.hash_password(new)
    p.user.must_change_password = False
    ended = auth.end_sessions(p.user, keep=row.id if row else None)
    audit.record("update", "user", p.user.username, summary="changed own password" + (f"; signed out {ended} other session(s)" if ended else ""))
    session["pwv"] = auth._password_version(p.user)
    db.session.commit()
    return "", 204


# ------------------------------------------------------------- two-factor sign-in
@bp.post("/auth/mfa/setup", endpoint="auth_mfa_setup")
def auth_mfa_setup():
    """A new TOTP secret to scan; it counts once /auth/mfa/enable gets a code from it."""
    p = g.principal
    if p.via not in ("session", "sso") or p.user is None:
        return err(403, "set up two-factor sign-in in the browser")
    if auth.mfa_enabled(p.user):
        return err(409, "two-factor sign-in is on already; turn it off first to set up a new device")
    secret = security.new_totp_secret()
    session["mfa_setup"] = secret  # in the signed cookie until confirmed, never in the database
    return jsonify({"secret": secret, "uri": security.totp_uri(secret, p.user.username)})


@bp.post("/auth/mfa/enable", endpoint="auth_mfa_enable")
def auth_mfa_enable():
    """{code} from the authenticator: turns it on and returns 10 recovery codes (shown once)."""
    p = g.principal
    secret = session.get("mfa_setup")
    if p.via not in ("session", "sso") or p.user is None or not secret:
        return err(409, "start with /auth/mfa/setup")
    step = security.totp_counter(secret, str(body().get("code") or ""))
    if step is None:
        return err(422, "validation failed", [{"field": "code", "message": "that code doesn't match; check the clock of your phone"}])
    codes = security.new_recovery_codes()
    vault = current_app.extensions["labdex"]["vault"]
    p.user.mfa = {"secret": vault.encrypt(secret), "step": step, "recovery": [security.hash_recovery(c) for c in codes],
                  "since": utcnow().isoformat() + "Z"}
    session.pop("mfa_setup", None)
    row = auth.current_session()
    if row is not None:
        row.mfa = True
    audit.record("update", "user", p.user.username, summary="turned on two-factor sign-in")
    db.session.commit()
    return jsonify({"recovery_codes": codes})


@bp.post("/auth/mfa/recovery", endpoint="auth_mfa_recovery")
def auth_mfa_recovery():
    """{code}: 10 new recovery codes (the old ones stop working)."""
    p = g.principal
    if p.via not in ("session", "sso") or not auth.mfa_enabled(p.user):
        return err(409, "two-factor sign-in isn't on")
    if not auth.check_code(p.user, str(body().get("code") or "")):
        db.session.commit()
        return err(422, "validation failed", [{"field": "code", "message": "wrong code"}])
    codes = security.new_recovery_codes()
    p.user.mfa = {**p.user.mfa, "recovery": [security.hash_recovery(c) for c in codes]}
    audit.record("update", "user", p.user.username, summary="made new recovery codes")
    db.session.commit()
    return jsonify({"recovery_codes": codes})


@bp.post("/auth/mfa/disable", endpoint="auth_mfa_disable")
def auth_mfa_disable():
    """{code}: turns two-factor sign-in off (refused where it is required)."""
    p = g.principal
    if p.via not in ("session", "sso") or not auth.mfa_enabled(p.user):
        return err(409, "two-factor sign-in isn't on")
    if auth.mfa_required(p.user) and p.via == "session":
        return err(409, "administrators need two-factor sign-in; set up a new device instead (an administrator can reset it)")
    if not auth.check_code(p.user, str(body().get("code") or "")):
        db.session.commit()
        return err(422, "validation failed", [{"field": "code", "message": "wrong code"}])
    p.user.mfa = None
    audit.record("update", "user", p.user.username, summary="turned off two-factor sign-in")
    db.session.commit()
    return "", 204


# -------------------------------------------------------------------- sessions
@bp.get("/auth/sessions")
def list_sessions():
    """Your browser sessions (this one marked current)."""
    from ..models import UserSession
    p = g.principal
    if p.user is None:
        return err(403, "no user")
    mine = getattr(p, "session_id", None)
    rows = db.session.scalars(db.select(UserSession).where(UserSession.user_id == p.user.id, UserSession.expires_at > utcnow())
                              .order_by(UserSession.last_seen_at.desc()))
    return jsonify([{"id": r.id, "via": r.via, "ip": r.ip, "agent": r.agent, "current": r.id == mine,
                     "created_at": r.created_at.isoformat() + "Z", "last_seen_at": r.last_seen_at.isoformat() + "Z",
                     "expires_at": r.expires_at.isoformat() + "Z"} for r in rows])


@bp.delete("/auth/sessions")
def end_all_sessions():
    """Sign out everywhere else (?all=1: this browser too)."""
    from flask import request
    p = g.principal
    if p.user is None or p.via == "token":
        return err(403, "only from a browser session")
    keep = None if request.args.get("all") else getattr(p, "session_id", None)
    n = auth.end_sessions(p.user, keep=keep)
    audit.record("update", "user", p.user.username, summary=f"signed out {n} session(s)")
    db.session.commit()
    if keep is None:
        session.clear()
    return jsonify({"ended": n})


@bp.delete("/auth/sessions/<int:sid>")
def end_one_session(sid):
    from ..models import UserSession
    p = g.principal
    row = db.session.get(UserSession, sid)
    if row is None or p.user is None or row.user_id != p.user.id:
        return err(404, "no such session")
    db.session.delete(row)
    audit.record("update", "user", p.user.username, summary="signed out a session")
    db.session.commit()
    return "", 204


# -------------------------------------------------------------------- tokens
TOKEN_DAYS, MAX_TOKEN_DAYS = 90, 366
def token_dict(t: ApiToken) -> dict:
    return {"id": t.id, "name": t.name, "prefix": f"ldx_{t.prefix}_…", "read_only": t.read_only, "secrets": bool(t.secrets),
            "expires_at": t.expires_at.isoformat() + "Z" if t.expires_at else None,
            "created_at": t.created_at.isoformat() + "Z",
            "last_used_at": t.last_used_at.isoformat() + "Z" if t.last_used_at else None}


@bp.get("/auth/tokens")
def list_tokens():
    return jsonify([token_dict(t) for t in g.principal.user.tokens])


@bp.post("/auth/tokens")
def create_token():
    p = g.principal
    if p.via == "token":
        return err(403, "tokens can't create tokens")
    data = body()
    name = str(data.get("name", "")).strip()[:64]
    if not name:
        return err(422, "validation failed", [{"field": "name", "message": "required"}])
    try:
        days = int(data.get("expires_days") or TOKEN_DAYS)
    except (TypeError, ValueError):
        days = 0
    if not 1 <= days <= MAX_TOKEN_DAYS:
        return err(422, "validation failed", [{"field": "expires_days", "message": f"1 to {MAX_TOKEN_DAYS} days"}])
    full, prefix, hashed = security.new_token()
    read_only = bool(data.get("read_only"))
    tok = ApiToken(user=p.user, name=name, prefix=prefix, token_hash=hashed, read_only=read_only,
                   secrets=bool(data.get("secrets")) and not read_only, expires_at=utcnow() + timedelta(days=days))
    db.session.add(tok)
    audit.record("create", "token", f"{p.user.username}/{name}",
                 summary=f"API token {'(read-only) ' if tok.read_only else ''}{'(may reveal secrets) ' if tok.secrets else ''}created, "
                         f"expires in {days} days")
    db.session.commit()
    return jsonify({**token_dict(tok), "token": full}), 201


@bp.delete("/auth/tokens/<int:token_id>")
def delete_token(token_id):
    tok = db.session.get(ApiToken, token_id)
    if tok is None or (tok.user_id != g.principal.user.id and not g.principal.is_admin):
        return err(404, "no such token")
    audit.record("delete", "token", f"{tok.user.username}/{tok.name}", summary="API token revoked")
    db.session.delete(tok)
    db.session.commit()
    return "", 204


# ------------------------------------------------------------------ OpenID Connect
@bp.get("/auth/oidc/login", endpoint="auth_oidc_login")
def auth_oidc_login():
    """Off to the provider. The flow's state lives in a short cookie of its own (SameSite=Lax:
    it must come back with the provider's redirect, which the Strict session cookie doesn't)."""
    from flask import redirect, request
    if not oidc.enabled():
        return err(404, "single sign-on isn't set up")
    reauth = None
    if request.args.get("reauth"):  # confirming who you are before a vault reveal
        reauth = getattr(g.principal, "session_id", None)
        if reauth is None or not g.principal.user.oidc_subject:
            return redirect("/?sso_error=" + _q("only a single sign-on session can confirm this way"))
    try:
        url, cookie = oidc.start(str(request.args.get("next") or "/"), reauth_session=reauth)
    except oidc.OidcError as exc:
        return redirect(f"/?sso_error={_q(str(exc))}")
    resp = redirect(url)
    resp.set_cookie(oidc.COOKIE, cookie, max_age=600, httponly=True, samesite="Lax", secure=auth.cookie_secure(),
                    path="/api/auth/oidc")
    return resp


@bp.get("/auth/oidc/callback", endpoint="auth_oidc_callback")
def auth_oidc_callback():
    from flask import request
    if not oidc.enabled():
        return err(404, "single sign-on isn't set up")
    ip = auth.client_ip()
    wait = auth.throttled(f"{ip}|oidc")
    if wait:
        return _land(f"/?sso_error={_q(f'too many attempts; try again in {wait} s')}")
    try:
        claims, nxt = oidc.finish(dict(request.args), request.cookies.get(oidc.COOKIE, ""))
        if claims.get("_reauth"):
            return _oidc_reauth(claims, nxt)
        with db.session.no_autoflush:
            user = oidc.user_for(claims)
        new = user in db.session.new
    except oidc.OidcError as exc:
        db.session.rollback()
        auth.record_failure(f"{ip}|oidc")
        resp = _land(f"/?sso_error={_q(str(exc))}")
        resp.delete_cookie(oidc.COOKIE, path="/api/auth/oidc")
        return resp
    db.session.flush()
    if new:
        audit.record("create", "user", user.username, None, {"username": user.username, "via": "oidc"},
                     summary=f"account created at its first sign-in ({oidc.public_info()['name']})", actor=(user.username, "user"))
    auth.login_session(user, via="oidc")
    db.session.commit()
    resp = _land(nxt)
    resp.delete_cookie(oidc.COOKIE, path="/api/auth/oidc")
    return resp


def _oidc_reauth(claims: dict, nxt: str):
    """The provider confirmed a fresh sign-in for an existing session: mark it, make nothing new.
    (The Strict session cookie doesn't come along on this cross-site hop: the session is named in
    the signed flow cookie instead, and must belong to the same subject.)"""
    from ..models import UserSession
    row = db.session.get(UserSession, int(claims["_reauth"]))
    if row is None or row.expires_at < utcnow() or row.user.oidc_subject != oidc.subject(claims):
        raise oidc.OidcError("that sign-in was for someone else")
    row.reauth_at = utcnow()
    audit.record("update", "user", row.user.username, summary="confirmed who they are with single sign-on",
                 actor=(row.user.username, "user"))
    db.session.commit()
    resp = _land(nxt)
    resp.delete_cookie(oidc.COOKIE, path="/api/auth/oidc")
    return resp


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s[:300])


def _land(to: str):
    """A page that moves on by itself: the hop to labdex is then same-site, so the Strict
    session cookie set here goes along."""
    from flask import make_response
    import html
    t = html.escape(to, quote=True)
    resp = make_response(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={t}">'
                         f'<title>labdex</title><a href="{t}">Continue</a>')
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/admin/sso")
def admin_sso():
    """How sign-in is set up (configured through the environment)."""
    rbac.require_admin()
    c = oidc.config()
    return jsonify({"oidc": {"enabled": oidc.enabled(), "name": oidc.public_info()["name"], "issuer": c["issuer"] or "", "client_id": c["client_id"] or "",
                             "confidential": bool(c["client_secret"]), "redirect_uri": oidc.redirect_uri(), "autocreate": bool(c["autocreate"]),
                             "groups_claim": c["groups_claim"] or "groups", "admin_groups": c["admin_groups"] or "", "only": bool(c["only"])},
                    "header": current_app.config.get("LABDEX_SSO_HEADER") or ""})


# -------------------------------------------------------------------- your sidebar
SIDEBAR_KINDS = {"host", "network", "zone", "service", "page", "view", "change"}
MAX_PINS = 30


def _default_sidebar() -> dict:
    """The pages an administrator chose for everyone: {hidden, order}. Pins stay personal."""
    import json
    from .. import naming
    try:
        d = json.loads(naming.get_setting("sidebar_default") or "{}")
    except ValueError:
        d = {}
    return {"hidden": list(d.get("hidden") or []), "order": list(d.get("order") or [])}


def _sidebar(u: User) -> dict:
    s = (u.prefs or {}).get("sidebar")
    pins = list((s or {}).get("pins") or [])
    if s is None or s.get("follows_default"):  # pages never changed (or reset): the default pages
        return {"pins": pins, **_default_sidebar(), "from_default": True}
    return {"pins": pins, "hidden": list(s.get("hidden") or []), "order": list(s.get("order") or []), "from_default": False}


def _path_ok(v) -> bool:
    return isinstance(v, str) and v.startswith("/") and not v.startswith("//") and len(v) <= 300 and "\\" not in v


def _clean_pages(data: dict, errors: list) -> dict:
    lists = {}
    for k in ("hidden", "order"):
        v = data.get(k) or []
        if not isinstance(v, list) or not all(_path_ok(x) for x in v) or len(v) > 100:
            errors.append({"field": k, "message": "a list of page paths"})
        lists[k] = list(dict.fromkeys(v)) if isinstance(v, list) else []
    return lists


@bp.get("/me/sidebar")
def my_sidebar():
    """Your sidebar: pinned items, hidden pages and page order (only for you). Until you change it,
    the pages follow the default an administrator set (`from_default`: true)."""
    if g.principal.user is None:
        return err(403, "only a signed-in user has a sidebar")
    return jsonify(_sidebar(g.principal.user))


@bp.put("/me/sidebar")
def save_my_sidebar():
    """Save your pins, hidden pages and page order. Paths are app paths ("/hosts/…"); labels are shown as text.
    With "from_default": true only the pins are kept and the pages keep following the default."""
    u = g.principal.user
    if u is None:
        return err(403, "only a signed-in user has a sidebar")
    data = body()
    errors = []
    pins = []
    for n, p in enumerate(data.get("pins") or []):
        if not isinstance(p, dict) or not _path_ok(p.get("to")) or p.get("kind") not in SIDEBAR_KINDS:
            errors.append({"field": f"pins[{n}]", "message": "a pin needs a path starting with / and a known kind"})
            continue
        pins.append({"to": p["to"], "kind": p["kind"], "label": str(p.get("label") or p["to"])[:80], "key": str(p.get("key") or "")[:128]})
    if len(pins) > MAX_PINS:
        errors.append({"field": "pins", "message": f"at most {MAX_PINS} pins"})
    lists = _clean_pages(data, errors)
    if errors:
        return err(422, "validation failed", errors)
    mine = {"pins": pins, "follows_default": True} if data.get("from_default") is True else {"pins": pins, **lists}
    u.prefs = {**(u.prefs or {}), "sidebar": mine}
    db.session.commit()
    return jsonify(_sidebar(u))


@bp.delete("/me/sidebar")
def reset_my_sidebar():
    """Forget your hidden pages and order: the pages follow the default again. Your pins stay."""
    u = g.principal.user
    if u is None:
        return err(403, "only a signed-in user has a sidebar")
    pins = ((u.prefs or {}).get("sidebar") or {}).get("pins") or []
    u.prefs = {**(u.prefs or {}), "sidebar": {"pins": pins, "follows_default": True}}
    db.session.commit()
    return jsonify(_sidebar(u))


@bp.get("/admin/sidebar-default")
def sidebar_default():
    """The default pages for everyone who hasn't changed their own: {hidden, order}."""
    rbac.require_admin()
    return jsonify(_default_sidebar())


@bp.put("/admin/sidebar-default")
def save_sidebar_default():
    """Set the default pages (hidden and order) for everyone who hasn't changed their own sidebar."""
    import json
    rbac.require_admin()
    errors = []
    lists = _clean_pages(body(), errors)
    if errors:
        return err(422, "validation failed", errors)
    before = _default_sidebar()
    store.save_settings({"sidebar_default": json.dumps(lists)})
    audit.record("update", "setting", "sidebar_default", before, lists, summary="default sidebar for everyone")
    db.session.commit()
    return jsonify(lists)
