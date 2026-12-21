"""Revealing single SOPS values from a site's repository: off by default, admins only, step-up,
listed files only, the key from the vault, every reveal in the history without the value."""
import shutil
import subprocess
import time

import pytest

from labdex import gitsource, keyvault
from labdex.models import AuditEvent, db

PASS = "correct horse battery staple"
FILE = "ansible/breakglass.sops.yaml"
needs_sops = pytest.mark.skipif(not (shutil.which("sops") and shutil.which("age-keygen")), reason="sops and age-keygen not installed")


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture(autouse=True)
def sealed():
    keyvault.seal()
    yield
    keyvault.seal()


def age_key(tmp_path, name):
    f = tmp_path / f"{name}.txt"
    subprocess.run(["age-keygen", "-o", str(f)], check=True, capture_output=True)
    private = f.read_text()
    public = next(line.split(": ")[1] for line in private.splitlines() if line.startswith("# public key"))
    return private, public


@pytest.fixture
def repo(admin, tmp_path):
    """A repository holding the site's file and one SOPS file, encrypted to the reveal key only."""
    if not shutil.which("sops"):
        pytest.skip("sops not installed")
    private, public = age_key(tmp_path, "reveal")
    bare = tmp_path / "infra.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
    (work / "ansible").mkdir()
    plain = work / "ansible" / "plain.yaml"
    plain.write_text("mke:\n  password: example-break-glass-1\nusers:\n  - name: mke-adm\n    password: example-break-glass-2\n")
    r = subprocess.run(["sops", "--encrypt", "--age", public, str(plain)], capture_output=True, text=True,
                       env={"PATH": "/usr/local/bin:/usr/bin:/bin", "SOPS_DISABLE_VERSION_CHECK": "1"})
    assert r.returncode == 0, r.stderr
    (work / FILE).write_text(r.stdout)
    plain.unlink()
    git(work, "add", ".")
    git(work, "commit", "-qm", "break-glass")
    git(work, "push", "-q", "origin", "HEAD:main")
    r = admin.put("/api/sites/home", json={"name": "Home", "git": {"url": str(bare), "branch": "main"}})
    assert r.status_code == 200, r.get_json()
    gitsource.sync("home")
    return private


def turn_on(app):
    app.config["LABDEX_SOPS_REVEAL"] = [f"home:{FILE}"]


def vault_with_key(admin, private):
    assert admin.post("/api/vault/init", json={"passphrase": PASS}).status_code == 200
    r = admin.post("/api/vault/entries", json={"path": "labdex/sops-reveal", "fields": {"age_key": private}})
    assert r.status_code == 201, r.get_json()


def confirm(c):
    assert c.post("/api/auth/confirm", json={"password": "correct-horse-battery"}).status_code == 204


def test_off_by_default(admin):
    assert admin.get("/api/sops").get_json() == {"enabled": False, "files": []}
    assert admin.post("/api/sops/reveal", json={"site": "home", "path": FILE, "key": ["mke", "password"]}).status_code == 404


@needs_sops
def test_reveal_one_value_with_history(admin, repo):
    turn_on(admin.application)
    vault_with_key(admin, repo)
    d = admin.get("/api/sops").get_json()
    assert d["enabled"] and d["step_up"] == "password"
    f = d["files"][0]
    assert f["path"] == FILE and not f["error"] and f["keys"] == [["mke", "password"], ["users", 0, "name"], ["users", 0, "password"]]
    ask = {"site": "home", "path": FILE, "key": ["mke", "password"]}
    r = admin.post("/api/sops/reveal", json=ask)
    assert r.status_code == 403 and r.get_json()["errors"][0]["message"] == "password"
    confirm(admin)
    r = admin.post("/api/sops/reveal", json=ask)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["value"] == "example-break-glass-1" and len(r.get_json()["commit"]) == 40
    assert admin.post("/api/sops/reveal", json={**ask, "key": ["users", 0, "password"]}).get_json()["value"] == "example-break-glass-2"
    evs = db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "sops")).all()
    assert [e.summary.split(" at ")[0] for e in evs] == [f"revealed {FILE}#mke.password", f"revealed {FILE}#users.0.password"]
    assert all("example-break-glass" not in str((e.summary, e.before, e.after)) for e in evs)


@needs_sops
def test_sealed_vault_and_unlisted_files(admin, repo):
    turn_on(admin.application)
    vault_with_key(admin, repo)
    confirm(admin)
    ask = {"site": "home", "path": FILE, "key": ["mke", "password"]}
    assert admin.post("/api/sops/reveal", json={**ask, "path": "labdex/home.yaml"}).status_code == 404
    assert admin.post("/api/sops/reveal", json={**ask, "path": "../" + FILE}).status_code == 404
    assert admin.post("/api/sops/reveal", json={**ask, "key": ["sops", "age"]}).status_code == 404
    assert admin.post("/api/sops/reveal", json={**ask, "key": "mke.password"}).status_code == 422
    keyvault.seal()
    r = admin.post("/api/sops/reveal", json=ask)
    assert r.status_code == 423 and "sealed" in r.get_json()["error"]
    refused = db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "sops")).all()
    assert refused and all("refused" in e.summary for e in refused)


@needs_sops
def test_a_key_that_is_not_a_recipient(admin, repo, tmp_path):
    turn_on(admin.application)
    other, _ = age_key(tmp_path, "other")
    vault_with_key(admin, other)
    confirm(admin)
    r = admin.post("/api/sops/reveal", json={"site": "home", "path": FILE, "key": ["mke", "password"]})
    assert r.status_code == 502 and "example-break-glass" not in str(r.get_json())


def test_admins_only(admin, make_user):
    admin.application.config["LABDEX_SOPS_REVEAL"] = [f"home:{FILE}"]
    editor = make_user("alice", role="editor")
    assert editor.get("/api/sops").status_code == 403
    assert editor.post("/api/sops/reveal", json={"site": "home", "path": FILE, "key": ["a"]}).status_code == 403


def test_step_up_for_single_sign_on_users(app):
    """No labdex password: a sign-in at the provider in the last 5 minutes counts instead."""
    from flask import g, session

    from labdex import rbac
    from labdex.api import sops_api
    from labdex.models import User
    with app.test_request_context():
        g.principal = rbac.Principal(User(username="sso-user", password_hash=""), via="session")
        session["fresh_at"] = time.time() - 600
        assert sops_api._step_up_needed() == "sign-in"
        session["fresh_at"] = time.time()
        assert sops_api._step_up_needed() == ""


def test_oidc_fresh_sign_in_asks_the_provider_again(app, monkeypatch):
    from labdex import oidc
    monkeypatch.setattr(oidc, "config", lambda: {"client_id": "labdex", "scopes": "openid"})
    monkeypatch.setattr(oidc, "discovery", lambda: {"authorization_endpoint": "https://auth.example.com/authorize"})
    monkeypatch.setattr(oidc, "redirect_uri", lambda: "https://labdex.example.com/api/auth/oidc/callback")
    with app.test_request_context():
        url, _ = oidc.start("/", fresh=True)
        assert "prompt=login" in url and "max_age=0" in url
        url, _ = oidc.start("/")
        assert "prompt=" not in url
