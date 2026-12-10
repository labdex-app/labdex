"""Tools that run a repository's code (confine.py) and settings only administrators change (H1, H2)."""
from pathlib import Path

import pytest

from labdex.plugins import confine
from labdex.plugins.base import PluginError

from .test_plugins import make_instance


def test_runs_cant_be_given_labdex_own_folders(app):
    data = Path(app.config["LABDEX_DATA_DIR"])
    for bad in (data, data.parent, data / "backups", data / "secret.key", data / "git" / "x", data / "plugins"):
        with pytest.raises(PluginError):
            confine.check_paths([bad])
    confine.check_paths([data / "opentofu" / "iac", data / "ansible-src" / "runner", "/srv/infra"])


def test_carve_cuts_the_data_folder_out_of_a_readable_root(tmp_path):
    (tmp_path / "opt" / "labdex" / "data").mkdir(parents=True)
    (tmp_path / "opt" / "labdex" / "venv").mkdir()
    (tmp_path / "opt" / "other").mkdir()
    got = confine.carve([tmp_path / "opt", "/usr"], [tmp_path / "opt" / "labdex" / "data"])
    assert got == sorted([str(tmp_path / "opt" / "other"), str(tmp_path / "opt" / "labdex" / "venv"), "/usr"])


def test_environment_drops_labdex_settings(monkeypatch):
    monkeypatch.setenv("LABDEX_SECRET_KEY", "x")
    monkeypatch.setenv("ANSIBLE_FORCE_COLOR", "1")
    env = confine.environment({"HOME": "/tmp/h"})
    assert "LABDEX_SECRET_KEY" not in env and env["ANSIBLE_FORCE_COLOR"] == "1" and env["HOME"] == "/tmp/h"


def test_only_admins_change_what_runs(admin, make_user, tmp_path):
    """integration:admin may configure an integration, but not the program or folder it runs (H2)."""
    base = {"source": "folder", "stacks": ["stacks/dns"]}
    make_instance(admin, "opentofu", "iac", {**base, "path": str(tmp_path / "a")})
    ia = make_user("ia", role="integration-admin")
    r = ia.put("/api/integrations/iac", json={"settings": {**base, "path": str(tmp_path / "a"),
                                                             "tofu_path": "/bin/sh"}})
    assert r.status_code == 422 and "only an administrator" in str(r.get_json())
    r = ia.put("/api/integrations/iac", json={"settings": {**base, "path": str(tmp_path / "b")}})
    assert r.status_code == 422
    # unchanged admin-only values are fine, so the rest of the form still saves
    r = ia.put("/api/integrations/iac", json={"settings": {**base, "path": str(tmp_path / "a"),
                                                             "branch": "prod"}})
    assert r.status_code == 200, r.get_json()
    r = admin.put("/api/integrations/iac", json={"settings": {**base, "path": str(tmp_path / "b")}})
    assert r.status_code == 200, r.get_json()


def test_carve_keeps_the_database_folder_but_not_the_database(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "labdex.db").write_text("")
    (tmp_path / "notes.txt").write_text("")
    got = confine.carve([tmp_path, tmp_path / "bin"], [tmp_path / "labdex.db"])
    assert got == sorted([str(tmp_path / "bin"), str(tmp_path / "notes.txt")])
