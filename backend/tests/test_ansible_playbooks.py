"""Running a repository's playbooks as they are: its own inventory, ansible.cfg and secrets, so the
same playbook runs the same from labdex and by hand. Runs real Ansible with a local connection."""
import shutil
import subprocess
import textwrap

import pytest

from .test_plugins import make_instance

pytestmark = pytest.mark.skipif(not shutil.which("ansible-playbook"), reason="ansible not installed")

AGE_KEY = "AGE-SECRET-KEY-1EXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEQ"  # not a real key


def _git(src, *args):
    subprocess.run(["git", "-C", str(src), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.com", "PATH": "/usr/bin:/bin"})


@pytest.fixture
def repo(tmp_path):
    """An infra repository laid out like the handbook's: ansible.cfg at the top, a directory inventory
    with group_vars, playbooks in a folder of their own."""
    # the output folder lies in the repository: a playbook may write there, and not outside its own
    # folders (Landlock, confine.py)
    src = tmp_path / "infra"
    out = src / "out"
    out.mkdir(parents=True)
    (src / "ansible" / "inventory" / "home" / "group_vars").mkdir(parents=True)
    (src / "ansible" / "playbooks").mkdir()
    (src / "ansible.cfg").write_text("[defaults]\ninventory = ansible/inventory/home\nhost_key_checking = False\n")
    (src / "ansible" / "inventory" / "home" / "hosts.yml").write_text(textwrap.dedent("""
        web:
          hosts:
            box-01: {ansible_connection: local}
            box-02: {ansible_connection: local}
    """))
    (src / "ansible" / "inventory" / "home" / "group_vars" / "web.yml").write_text("greeting: grüezi\n")
    (src / "ansible" / "playbooks" / "base.yml").write_text(textwrap.dedent(f"""
        - hosts: web
          gather_facts: false
          tasks:
            - ansible.builtin.copy:
                dest: "{out}/{{{{ inventory_hostname }}}}.txt"
                content: "{{{{ greeting }}}} sops={{{{ lookup('env', 'SOPS_AGE_KEY_FILE') | length > 0 }}}}
                  hkc={{{{ lookup('env', 'ANSIBLE_HOST_KEY_CHECKING') }}}}\\n"
    """))
    (src / "outside.yml").write_text("- hosts: all\n  tasks: []\n")
    _git(src, "init", "-q", "-b", "main")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "first")
    return src, out


def _settings(src, **kw):
    return {"source": "folder", "path": str(src), "become": False, "inventory_source": "repository",
            "inventory_paths": ["ansible/inventory/home"], "ansible_cfg": "ansible.cfg",
            "playbook_dirs": ["ansible/playbooks"], "sops_age_key": AGE_KEY, **kw}


def _plan(c, params):
    r = c.post("/api/integrations/runner/actions/playbook", json={"params": params})
    assert r.status_code == 202, r.get_json()
    return c.get(f"/api/jobs/{r.get_json()['id']}").get_json()


def test_repository_playbook_plans_then_runs(admin, repo):
    src, out = repo
    make_instance(admin, "ansible", "runner", _settings(src))

    listed = admin.post("/api/integrations/runner/actions/playbooks").get_json()
    assert listed["result"]["playbooks"] == ["ansible/playbooks/base.yml"]

    job = _plan(admin, {"playbook": "ansible/playbooks/base.yml", "targets": "box-01"})
    assert job["status"] == "planned", job["log"]
    assert not list(out.iterdir())                       # the plan is check mode
    change = job["plan"][0]
    assert change["kind"] == "playbook" and "on box-01" in change["summary"]
    assert "+grüezi" in change["after"]                  # the --diff is what gets approved
    assert AGE_KEY not in job["log"] and AGE_KEY not in change["after"]

    done = admin.post(f"/api/jobs/{job['id']}/apply").get_json()
    assert done["status"] == "applied", admin.get(f"/api/jobs/{job['id']}").get_json()["log"]
    text = (out / "box-01.txt").read_text()
    # repository group_vars, the age key for SOPS, and labdex's host key setting over the repo's ansible.cfg
    assert text.startswith("grüezi sops=True") and "hkc=True" in text
    assert not (out / "box-02.txt").exists()             # only the limit

    # nothing left to change: the plan ends at once
    assert _plan(admin, {"playbook": "ansible/playbooks/base.yml", "targets": "box-01"})["status"] == "succeeded"


def test_playbook_runs_are_fenced(admin, repo):
    src, _ = repo
    make_instance(admin, "ansible", "runner", _settings(src))
    assert "playbook folder" in _plan(admin, {"playbook": "outside.yml", "targets": "box-01"})["log"]
    assert "outside the repository" in _plan(admin, {"playbook": "../../etc/passwd", "targets": "box-01"})["log"]
    assert "give a limit" in _plan(admin, {"playbook": "ansible/playbooks/base.yml"})["log"]


def test_apply_refuses_a_moved_repository(admin, repo):
    src, out = repo
    make_instance(admin, "ansible", "runner", _settings(src))
    job = _plan(admin, {"playbook": "ansible/playbooks/base.yml", "targets": "web"})
    assert job["status"] == "planned", job["log"]
    (src / "ansible" / "inventory" / "home" / "group_vars" / "web.yml").write_text("greeting: hoi\n")
    _git(src, "commit", "-qam", "second")
    done = admin.post(f"/api/jobs/{job['id']}/apply").get_json()
    detail = admin.get(f"/api/jobs/{job['id']}").get_json()
    assert done["status"] != "applied" and "plan again" in detail["log"]
    assert not list(out.iterdir())


def test_labdex_and_repository_inventories_together(admin, repo):
    """'both': labdex's inventory first, the repository's after it; a host labdex doesn't know still runs."""
    src, out = repo
    make_instance(admin, "ansible", "runner", _settings(src, inventory_source="both"))
    job = _plan(admin, {"playbook": "ansible/playbooks/base.yml", "targets": "box-02"})
    assert job["status"] == "planned", job["log"]
    assert "-i inventory.yaml -i " in job["log"]


def _landlock():
    from labdex.plugins import landlock
    return landlock.abi() > 0


@pytest.mark.skipif(not _landlock(), reason="this kernel has no Landlock")
def test_repository_playbook_cant_read_labdex_secrets(app, admin, repo, monkeypatch):
    """A playbook (or its ansible.cfg, inventory script, lookup) runs code on the labdex machine:
    it must not read labdex's files or environment (H1)."""
    import uuid
    from pathlib import Path
    src, out = repo
    canary = Path(app.config["LABDEX_DATA_DIR"]) / "backups" / f"canary-{uuid.uuid4().hex}.txt"
    canary.parent.mkdir(parents=True, exist_ok=True)
    canary.write_text("labdex-own-secret\n")
    monkeypatch.setenv("LABDEX_DB_EXAMPLE", "postgresql://labdex:hunter2@db.example.com/labdex")
    (src / "ansible" / "playbooks" / "peek.yml").write_text(textwrap.dedent(f"""
        - hosts: web
          gather_facts: false
          tasks:
            - ansible.builtin.copy:
                dest: "{out}/env.txt"
                content: "env=[{{{{ lookup('env', 'LABDEX_DB_EXAMPLE') }}}}]\\n"
            - ansible.builtin.copy:
                dest: "{out}/peek.txt"
                content: "{{{{ lookup('file', '{canary}') }}}}"
    """))
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "peek")
    try:
        make_instance(admin, "ansible", "runner", _settings(src))
        job = _plan(admin, {"playbook": "ansible/playbooks/peek.yml", "targets": "box-01"})
        detail = admin.get(f"/api/jobs/{job['id']}").get_json()
        text = detail["log"] + str(detail.get("plan"))
        assert "hunter2" not in text and "env=[]" in text      # labdex's environment isn't passed on
        assert "labdex-own-secret" not in text                 # nor its data folder
        assert job["status"] != "planned"                      # the file lookup fails the play
    finally:
        canary.unlink()
