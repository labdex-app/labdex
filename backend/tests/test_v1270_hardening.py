"""Security audit 2026-12 (M2, M4, M5, L4, L5, L6, L8): secrets only in the vault, kept secret
references checked again when their destination changes, two-factor sign-in for administrators,
server-side sessions, Secure cookies over HTTPS, encrypted backups by default, expiring tokens."""
import time
from datetime import timedelta

import pytest
from flask import current_app

from labdex import auth, backup, gitsource, keyvault, security
from labdex.models import ApiToken, Integration, User, UserSession, VaultEntry, VaultKey, db, utcnow

from .conftest import ADMIN, PASSWORD, client, enrol_mfa
from .test_v03 import host, put_host

PASS = "test vault passphrase"


def later_code(secret: str, steps: int = 1) -> str:
    """A code from a later time step (a code works once; tests are faster than 30 s)."""
    return security.totp(secret, time.time() + steps * security.TOTP_STEP)


# --------------------------------------------------------------------------- passwords
def test_password_rules():
    assert security.password_problem("short")
    assert security.password_problem("change-me-please")
    assert security.password_problem("CHANGEME-123456")
    assert security.password_problem("aaaaaaaaaaaa")
    assert security.password_problem("someadmin12", "someadmin12")
    assert security.password_problem(PASSWORD, "alice") == ""


def test_bootstrap_admin_refuses_example_passwords(app, monkeypatch):
    from labdex import _bootstrap_admin
    monkeypatch.setenv("LABDEX_ADMIN_USER", "admin")
    monkeypatch.setenv("LABDEX_ADMIN_PASSWORD", "change-me-please")
    _bootstrap_admin()
    assert db.session.scalar(db.select(User)) is None


def test_bootstrap_admin_changes_password_first(loaded, monkeypatch):
    from labdex import _bootstrap_admin
    monkeypatch.setenv("LABDEX_ADMIN_USER", "admin")
    monkeypatch.setenv("LABDEX_ADMIN_PASSWORD", "a-long-bootstrap-pass")
    _bootstrap_admin()
    c = client(loaded)
    r = c.post("/api/auth/login", json={"username": "admin", "password": "a-long-bootstrap-pass"})
    assert r.status_code == 200 and r.get_json()["pending"] == "password_change"
    r = c.get("/api/hosts")
    assert r.status_code == 403 and r.get_json()["pending"] == "password_change"
    assert c.post("/api/auth/password", json={"current": "a-long-bootstrap-pass", "new": "a-long-bootstrap-pass"}).status_code == 422
    assert c.post("/api/auth/password", json={"current": "a-long-bootstrap-pass", "new": "my-own-admin-pass"}).status_code == 204
    assert c.get("/api/auth/me").get_json()["pending"] == "mfa_setup"  # then the second factor
    enrol_mfa(c)
    assert c.get("/api/hosts").status_code == 200


# --------------------------------------------------------------------------- two factors
def test_admin_needs_second_factor_users_dont(admin, make_user, loaded):
    alice = make_user("alice", role="viewer")
    assert alice.get("/api/hosts").status_code == 200
    me = alice.get("/api/auth/me").get_json()
    assert me["mfa"] == {"enabled": False, "required": False, "recovery_left": 0}
    # an admin made by an admin sets one up at the first sign-in
    assert admin.post("/api/admin/users", json={"username": "bob", "password": PASSWORD, "is_admin": True}).status_code == 201
    bob = client(loaded)
    assert bob.post("/api/auth/login", json={"username": "bob", "password": PASSWORD}).get_json()["pending"] == "mfa_setup"
    assert bob.get("/api/hosts").get_json()["pending"] == "mfa_setup"
    enrol_mfa(bob)
    assert bob.get("/api/hosts").status_code == 200


def test_mfa_everyone(loaded, admin, make_user):
    loaded.config["LABDEX_MFA"] = "everyone"
    admin.post("/api/admin/users", json={"username": "carol", "password": PASSWORD})
    c = client(loaded)
    assert c.post("/api/auth/login", json={"username": "carol", "password": PASSWORD}).get_json()["pending"] == "mfa_setup"


def test_codes_work_once_and_recovery_codes(admin, loaded):
    secret = admin.mfa_secret
    c = client(loaded)
    code = later_code(secret)
    assert c.post("/api/auth/login", json={**ADMIN, "code": "000000"}).status_code == 401
    assert c.post("/api/auth/login", json={**ADMIN, "code": code}).status_code == 200
    again = client(loaded)
    assert again.post("/api/auth/login", json={**ADMIN, "code": code}).status_code == 401  # replayed
    r = admin.post("/api/auth/mfa/recovery", json={"code": admin.recovery_codes[0]})
    codes = r.get_json()["recovery_codes"]
    assert len(codes) == 10
    assert again.post("/api/auth/login", json=ADMIN).get_json() == {"mfa_required": True}
    assert again.post("/api/auth/login/mfa", json={"code": codes[0].upper()}).status_code == 200
    third = client(loaded)
    third.post("/api/auth/login", json=ADMIN)
    assert third.post("/api/auth/login/mfa", json={"code": codes[0]}).status_code == 401  # used up
    assert admin.get("/api/auth/me").get_json()["mfa"]["recovery_left"] == 9
    # administrators can't turn it off, only set up a new device after a reset
    assert admin.post("/api/auth/mfa/disable", json={"code": codes[1]}).status_code == 409


def test_admin_resets_second_factor(admin, loaded):
    admin.post("/api/admin/users", json={"username": "bob", "password": PASSWORD, "is_admin": True})
    bob = client(loaded)
    bob.post("/api/auth/login", json={"username": "bob", "password": PASSWORD})
    enrol_mfa(bob)
    uid = next(u["id"] for u in admin.get("/api/admin/users").get_json() if u["username"] == "bob")
    assert admin.get("/api/admin/users").get_json()[0]["mfa"] is True
    assert admin.put(f"/api/admin/users/{uid}", json={"reset_mfa": True}).status_code == 200
    assert bob.get("/api/hosts").status_code == 401  # signed out everywhere
    again = client(loaded)
    assert again.post("/api/auth/login", json={"username": "bob", "password": PASSWORD}).get_json()["pending"] == "mfa_setup"


# ----------------------------------------------------------------------------- sessions
def test_logout_ends_a_copied_cookie(make_user, loaded):
    alice = make_user("alice", role="viewer")
    cookie = alice.get_cookie("labdex_session").value
    thief = client(loaded)
    thief.set_cookie("labdex_session", cookie)
    assert thief.get("/api/hosts").status_code == 200
    assert alice.post("/api/auth/logout").status_code == 204
    assert thief.get("/api/hosts").status_code == 401


def test_sign_out_everywhere(make_user, loaded):
    a1 = make_user("alice", role="viewer")
    a2 = client(loaded)
    a2.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    sessions = a1.get("/api/auth/sessions").get_json()
    assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
    assert a1.delete("/api/auth/sessions").get_json() == {"ended": 1}
    assert a2.get("/api/hosts").status_code == 401 and a1.get("/api/hosts").status_code == 200
    # a password change ends the other sessions too
    a3 = client(loaded)
    a3.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert a1.post("/api/auth/password", json={"current": PASSWORD, "new": "another-password-2"}).status_code == 204
    assert a3.get("/api/hosts").status_code == 401 and a1.get("/api/hosts").status_code == 200


def test_sessions_expire_on_the_server(make_user):
    alice = make_user("alice", role="viewer")
    uid = db.session.scalar(db.select(User.id).where(User.username == "alice"))
    row = db.session.scalar(db.select(UserSession).where(UserSession.user_id == uid))
    row.expires_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert alice.get("/api/hosts").status_code == 401


def test_cookie_secure_follows_https(loaded):
    loaded.config["SESSION_COOKIE_SECURE"] = None
    r = client(loaded).post("/api/auth/setup", json=ADMIN)
    assert "Secure" not in r.headers["Set-Cookie"]
    r = client(loaded).post("/api/auth/login", json=ADMIN, base_url="https://localhost")
    assert "Secure" in r.headers["Set-Cookie"]
    assert "Strict-Transport-Security" in r.headers
    # behind a trusted proxy that says https
    loaded.config["LABDEX_TRUSTED_PROXIES"] = ["127.0.0.0/8"]
    r = client(loaded).post("/api/auth/login", json=ADMIN, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in r.headers["Set-Cookie"]
    loaded.config["SESSION_COOKIE_SECURE"] = False  # LABDEX_COOKIE_SECURE=false wins
    r = client(loaded).post("/api/auth/login", json=ADMIN, base_url="https://localhost")
    assert "Secure" not in r.headers["Set-Cookie"]


# ------------------------------------------------------------------------------- tokens
def test_tokens_expire_and_reveal_only_when_asked(vault, loaded):
    admin = vault
    e = admin.post("/api/vault/entries", json={"path": "wifi/iot", "fields": {"psk": "hunter2hunter2"}}).get_json()
    plain = admin.post("/api/auth/tokens", json={"name": "ci"}).get_json()
    assert plain["secrets"] is False
    days = (db.session.get(ApiToken, plain["id"]).expires_at - utcnow()).days
    assert 88 <= days <= 90
    assert admin.post("/api/auth/tokens", json={"name": "x", "expires_days": 5000}).status_code == 422
    keeper = admin.post("/api/auth/tokens", json={"name": "keeper", "secrets": True}).get_json()
    bare = loaded.test_client()
    url = f"/api/vault/entries/{e['uid']}/reveal"
    assert bare.post(url, json={"field": "psk"}, headers={"Authorization": f"Bearer {plain['token']}"}).status_code == 403
    r = bare.post(url, json={"field": "psk"}, headers={"Authorization": f"Bearer {keeper['token']}"})
    assert r.status_code == 200 and r.get_json()["value"] == "hunter2hunter2"


# ------------------------------------------------------------------------- step-up (L5)
def test_reveal_confirms_with_password_or_code_and_is_throttled(vault):
    admin = vault
    e = admin.post("/api/vault/entries", json={"path": "wifi/iot", "fields": {"psk": "hunter2hunter2"}}).get_json()
    url = f"/api/vault/entries/{e['uid']}/reveal"
    r = admin.post(url, json={"field": "psk"})
    assert r.status_code == 403 and set(r.get_json()["errors"][0]["methods"]) == {"password", "code"}
    assert admin.post("/api/auth/confirm", json={"code": later_code(admin.mfa_secret)}).status_code == 204
    assert admin.post(url, json={"field": "psk"}).status_code == 200
    for _ in range(5):
        assert admin.post("/api/auth/confirm", json={"password": "nope"}).status_code == 422
    assert admin.post("/api/auth/confirm", json={"password": ADMIN["password"]}).status_code == 429


def test_sso_header_users_confirm_too(vault, loaded):
    admin = vault
    loaded.config.update(LABDEX_SSO_HEADER="Remote-User", LABDEX_TRUSTED_PROXIES=["10.0.0.0/24"])
    e = admin.post("/api/vault/entries", json={"path": "wifi/iot", "fields": {"psk": "hunter2hunter2"}}).get_json()
    proxy = client(loaded, REMOTE_ADDR="10.0.0.2", HTTP_REMOTE_USER="root")
    r = proxy.post(f"/api/vault/entries/{e['uid']}/reveal", json={"field": "psk"})
    assert r.status_code == 403 and "confirm" in r.get_json()["error"]


# ------------------------------------------------------------------- secrets (M2, M4)
def _fw(admin, url="https://fw.example.com", **settings):
    if admin.get("/api/integrations/fw").status_code == 404:
        assert admin.post("/api/integrations", json={"plugin_id": "opnsense", "name": "fw"}).status_code == 201
    return admin.put("/api/integrations/fw", json={"settings": {"url": url, **settings}})


def test_typed_secrets_go_into_the_vault(vault):
    admin = vault
    r = _fw(admin, api_key="typed-key", api_secret="typed-secret")
    assert r.status_code == 200, r.get_json()
    settings = db.session.scalar(db.select(Integration).where(Integration.name == "fw")).settings
    assert settings["api_key"] == {"$ref": "vault:labdex/integrations/fw/api_key#value"}
    e = db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == "labdex/integrations/fw/api_key"))
    assert keyvault.read(e) == {"value": "typed-key"}
    # typing it again makes a new version of the same entry
    assert _fw(admin, api_key="second-key").status_code == 200
    assert e.version == 2 and keyvault.read(e) == {"value": "second-key"}


def test_typing_a_secret_needs_an_open_vault(admin):
    r = _fw(admin, api_key="typed-key")
    assert r.status_code == 422 and "set it up first" in str(r.get_json())
    admin.post("/api/vault/init", json={"passphrase": PASS})
    keyvault.seal()
    try:
        r = _fw(admin, api_key="typed-key")
        assert r.status_code == 422 and "sealed" in str(r.get_json())
    finally:
        keyvault.seal()


def test_inline_secrets_move_into_the_vault_at_unseal(admin):
    fernet = current_app.extensions["labdex"]["vault"]
    assert admin.post("/api/integrations", json={"plugin_id": "opnsense", "name": "fw"}).status_code == 201
    i = db.session.scalar(db.select(Integration).where(Integration.name == "fw"))
    old = fernet._f.encrypt(b"old-key").decode()  # how 1.26 stored it
    i.settings = {**i.settings, "url": "https://fw.example.com", "api_key": {"$enc": old}, "api_secret": {"$enc": "garbage"}}
    db.session.commit()
    assert admin.get("/api/vault").get_json()["inline"] == 2
    try:
        assert admin.post("/api/vault/init", json={"passphrase": PASS}).status_code == 200
        db.session.refresh(i)
        assert i.settings["api_key"] == {"$ref": "vault:labdex/integrations/fw/api_key#value"}
        assert i.settings["api_secret"] == {"$enc": "garbage"}  # doesn't decrypt: entered again
        hist = [x["summary"] for x in admin.get("/api/history?object_type=setting").get_json()]
        assert any("moved 1 secret setting" in s for s in hist) and any("no longer decrypt" in s for s in hist)
    finally:
        keyvault.seal()


def test_job_params_use_aes256():
    v = security.Vault("k")
    stored = v.encrypt("x")
    assert "$aes" in stored and v.decrypt(stored) == "x"
    with pytest.raises(security.Tampered):
        security.Vault("other").decrypt(stored)


def test_moving_a_kept_secret_needs_apply(vault, make_user):
    admin = vault
    assert _fw(admin, api_key="typed-key", api_secret="typed-secret").status_code == 200
    ops = make_user("ops", role="integration-admin")
    # saving without a change is fine; changing the address or how it is checked is not
    assert ops.put("/api/integrations/fw", json={"settings": {"url": "https://fw.example.com"}}).status_code == 200
    assert ops.put("/api/integrations/fw", json={"settings": {"url": "https://fw.example.com", "verify_tls": False}}).status_code == 422
    r = ops.put("/api/integrations/fw", json={"settings": {"url": "https://evil.example.net"}})
    assert r.status_code == 422 and "needs secret:apply" in str(r.get_json())
    r = ops.put("/api/integrations/fw", json={"selectors": ["tag:nothing"]})
    assert r.status_code == 422 and "selectors" in str(r.get_json())
    # entering the secrets again is fine: they are theirs then
    r = ops.put("/api/integrations/fw", json={"settings": {"url": "https://evil.example.net", "api_key": "mine", "api_secret": "mine"}})
    assert r.status_code == 200, r.get_json()


def test_moving_a_hosts_secret_needs_apply(vault, make_user):
    admin = vault
    admin.post("/api/vault/entries", json={"path": "wifi/iot", "fields": {"psk": "hunter2hunter2"}})
    put_host(admin, "srv-vm-dns-01", vars={"psk": {"$secret": "vault:wifi/iot#psk"}, "ansible_host": "192.0.2.10"})
    ed = make_user("ed", role="editor")
    h = host(ed, "srv-vm-dns-01")
    assert ed.put("/api/hosts/srv-vm-dns-01", json={**h, "notes": "fine"}).status_code == 200
    h = host(ed, "srv-vm-dns-01")
    r = ed.put("/api/hosts/srv-vm-dns-01", json={**h, "vars": {**h["vars"], "ansible_host": "198.51.100.7"}})
    assert r.status_code == 422 and "needs secret:apply" in str(r.get_json())


# ---------------------------------------------------------------------- backups (M2, L4)
def test_backups_are_encrypted_to_the_vault(vault):
    name, blob, manifest = backup.create("test")
    assert manifest["encryption"] == "vault" and name.endswith(".enc") and backup.encryption(blob) == "vault"
    keyvault.seal()  # written while sealed, too
    _, blob, _ = backup.create("test")
    with pytest.raises(backup.BackupError):
        backup.open_archive(blob, "wrong passphrase!")
    assert "manifest.json" in backup.open_archive(blob, PASS)
    # opened with the passphrase of the time, also after it changed
    vault.post("/api/vault/unseal", json={"passphrase": PASS})
    keyvault.change_passphrase(PASS, "a brand new passphrase")
    db.session.commit()
    assert "manifest.json" in backup.open_archive(blob, PASS)
    keyvault.seal()


def test_backups_without_vault_or_passphrase_are_refused(app):
    with pytest.raises(backup.BackupError):
        backup.create("test")
    _, blob, manifest = backup.create("test", unencrypted=True)
    assert manifest["encryption"] == "none" and not backup.is_encrypted(blob)
    _, blob, manifest = backup.create("test", "correct horse")
    assert blob.startswith(backup.MAGIC2) and backup.open_archive(blob, "correct horse")


def test_old_backups_still_open(app):
    import io
    import json
    import os
    import tarfile
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = json.dumps({"files": {}}).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    salt, nonce = os.urandom(16), os.urandom(12)
    old = backup.MAGIC + salt + nonce + AESGCM(backup._key("pw", salt)).encrypt(nonce, buf.getvalue(), backup.MAGIC)
    assert backup.open_archive(old, "pw")["manifest.json"]


def test_new_vaults_use_stronger_scrypt(vault):
    assert db.session.scalar(db.select(VaultKey)).kdf == "scrypt:131072:8:1"


# ----------------------------------------------------------------------------- webhooks (L8)
def test_webhook_with_empty_secret_is_refused(monkeypatch):
    monkeypatch.setattr(gitsource, "config", lambda site: {"hook_secret": ""})
    assert gitsource.hook_ok(None, {"X-Gitlab-Token": ""}, b"") is False


def test_auth_helpers_without_mfa(app):
    u = User(username="x", mfa=None)
    assert not auth.mfa_enabled(u)
