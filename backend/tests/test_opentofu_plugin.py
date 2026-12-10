"""OpenTofu stacks: tofu plan is the plan, the saved plan file is what gets applied. tofu itself is
faked by a small script that records its calls and answers like tofu would."""
import json
import os
import stat
import sys
import textwrap

import pytest

from labdex.plugins.base import PluginError

from .test_plugins import make_instance

SECRET = "cf-token-example-123456"

FAKE = textwrap.dedent("""\
    #!PYTHON
    import json, os, pathlib, sys
    log = pathlib.Path(os.environ["FAKE_TOFU_LOG"])
    args = sys.argv[1:]
    with log.open("a") as f:
        probe = os.environ.get("FAKE_PROBE", "")
        try:
            seen = bool(probe) and bool(open(probe).read())
        except OSError:
            seen = False
        f.write(json.dumps({"args": args, "cwd": os.getcwd(), "token": os.environ.get("CLOUDFLARE_API_TOKEN", ""),
                            "sops": bool(os.environ.get("SOPS_AGE_KEY_FILE")), "probe": seen,
                            "labdex_env": sorted(k for k in os.environ if k.startswith("LABDEX_"))}) + "\\n")
    state = pathlib.Path(os.getcwd()) / "applied.json"
    if args[0] == "version":
        print("OpenTofu v1.13.11")
    elif args[0] == "init":
        print("OpenTofu has been successfully initialized! token=" + os.environ.get("CLOUDFLARE_API_TOKEN", ""))
    elif args[0] == "plan":
        if state.exists():
            sys.exit(0)
        out = next(a.split("=", 1)[1] for a in args if a.startswith("-out="))
        pathlib.Path(out).write_text("plan of " + os.getcwd())
        print("Plan: 1 to add, 1 to change, 0 to destroy.")
        sys.exit(2)
    elif args[0] == "show":
        print(json.dumps(json.loads(pathlib.Path("show.json").read_text())))
    elif args[0] == "apply":
        state.write_text(pathlib.Path(args[-1]).read_text())
        print("Apply complete!")
    """).replace("PYTHON", sys.executable)

SHOW = {"resource_changes": [
    {"address": "cloudflare_record.node_dom", "type": "cloudflare_record", "change": {
        "actions": ["create"], "before": None, "after": {"name": "dom.node", "content": "192.0.2.10", "api_key": "x"},
        "after_sensitive": {"api_key": True}, "after_unknown": {"id": True}}},
    {"address": "cloudflare_record.apex", "type": "cloudflare_record", "change": {
        "actions": ["update"], "before": {"ttl": 300}, "after": {"ttl": 1}}},
    {"address": "data.cloudflare_zone.z", "type": "cloudflare_zone", "change": {"actions": ["read"]}},
]}


@pytest.fixture
def infra(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    tofu = bin_ / "tofu"
    tofu.write_text(FAKE)
    tofu.chmod(tofu.stat().st_mode | stat.S_IXUSR)
    # labdex's own environment never reaches tofu (it gets the log path from its Environment setting)
    monkeypatch.setenv("LABDEX_DB_EXAMPLE", "postgresql://labdex:example-password@db/labdex")
    src = tmp_path / "infra"
    for st in ("tofu/stacks/dns/prod", "tofu/stacks/contabo/prod"):
        (src / st).mkdir(parents=True)
        (src / st / "main.tf").write_text("# example\n")
        (src / st / "show.json").write_text(json.dumps(SHOW))
    (src / "tofu/stacks/dns/prod/.terraform.lock.hcl").write_text("# pinned\n")
    return src, tofu, src / ".calls.jsonl"


def _settings(src, tofu, probe="", **kw):
    # the log lies in the repository: with Landlock, the only folders tofu may write are the
    # repository's, this integration's and the run's own
    env = f"TF_HTTP_USERNAME=labdex\nFAKE_TOFU_LOG={src / '.calls.jsonl'}" + (f"\nFAKE_PROBE={probe}" if probe else "")
    return {"source": "folder", "path": str(src), "tofu_path": str(tofu), "stacks": ["tofu/stacks/dns/prod", "tofu/stacks/contabo/prod"],
            "environment": env, "secret_environment": f"CLOUDFLARE_API_TOKEN={SECRET}",
            "sops_age_key": "AGE-SECRET-KEY-1EXAMPLE", **kw}


def _plan(c, params=None):
    r = c.post("/api/integrations/iac/actions/plan", json={"params": params or {}})
    assert r.status_code == 202, r.get_json()
    return c.get(f"/api/jobs/{r.get_json()['id']}").get_json()


def _calls(log):
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_plan_shows_resources_and_apply_runs_the_saved_plan(admin, infra):
    src, tofu, log = infra
    make_instance(admin, "opentofu", "iac", _settings(src, tofu))
    assert admin.post("/api/integrations/iac/actions/test").get_json()["status"] == "succeeded"

    job = _plan(admin)
    assert job["status"] == "planned", job["log"]
    names = [c["name"] for c in job["plan"]]
    assert names == ["tofu/stacks/dns/prod: cloudflare_record.node_dom", "tofu/stacks/dns/prod: cloudflare_record.apex",
                     "tofu/stacks/contabo/prod: cloudflare_record.node_dom", "tofu/stacks/contabo/prod: cloudflare_record.apex"]
    first = job["plan"][0]
    assert first["op"] == "create" and first["after"]["api_key"] == "(sensitive)" and first["after"]["id"] == "(known after apply)"
    assert job["plan"][1]["before"] == {"ttl": 300} and job["plan"][1]["after"] == {"ttl": 1}
    assert SECRET not in job["log"] and "********" in job["log"]
    calls = _calls(log)
    assert ["init", "-input=false", "-no-color", "-lockfile=readonly"] in [c["args"] for c in calls]
    assert all(c["token"] == SECRET and c["sops"] for c in calls if c["args"][0] != "version")
    assert not (src / "tofu/stacks/dns/prod/applied.json").exists()

    done = admin.post(f"/api/jobs/{job['id']}/apply").get_json()
    assert done["status"] == "applied", admin.get(f"/api/jobs/{job['id']}").get_json()["log"]
    for st in ("dns", "contabo"):
        assert (src / f"tofu/stacks/{st}/prod/applied.json").read_text().endswith(f"tofu/stacks/{st}/prod")
    applies = [c for c in _calls(log) if c["args"][0] == "apply"]
    assert len(applies) == 2 and all(a["args"][-1].endswith(".tfplan") for a in applies)

    # the next plan finds nothing: the drift check is quiet
    assert _plan(admin)["status"] == "succeeded"


def test_only_one_stack_and_a_whole_plan(admin, infra):
    src, tofu, _ = infra
    make_instance(admin, "opentofu", "iac", _settings(src, tofu))
    job = _plan(admin, {"stack": "tofu/stacks/dns/prod"})
    assert {c["data"]["stack"] for c in job["plan"]} == {"tofu/stacks/dns/prod"}
    assert "isn't one of" in _plan(admin, {"stack": "tofu/stacks/other"})["log"]


def test_destroy_needs_the_setting_and_a_changed_plan_is_refused(admin, infra):
    src, tofu, log = infra
    show = {"resource_changes": [{"address": "contabo_instance.dom", "type": "contabo_instance",
                                  "change": {"actions": ["delete", "create"], "before": {"product": "V45"}, "after": {"product": "V46"}}}]}
    (src / "tofu/stacks/contabo/prod/show.json").write_text(json.dumps(show))
    make_instance(admin, "opentofu", "iac", _settings(src, tofu, stacks=["tofu/stacks/contabo/prod"]))
    job = _plan(admin)
    assert job["plan"][0]["summary"].endswith("replaced (destroyed and created again)")
    admin.post(f"/api/jobs/{job['id']}/apply")
    assert "Allow plans that destroy" in admin.get(f"/api/jobs/{job['id']}").get_json()["log"]
    assert not (src / "tofu/stacks/contabo/prod/applied.json").exists()

    admin.put("/api/integrations/iac", json={"settings": _settings(src, tofu, stacks=["tofu/stacks/contabo/prod"], allow_destroy=True)})
    job = _plan(admin)
    pf = [a.split("=", 1)[1] for c in _calls(log) for a in c["args"] if a.startswith("-out=")][-1]
    assert oct(os.stat(pf).st_mode & 0o777) == "0o600"   # a plan file can hold secrets
    with open(pf, "w") as f:
        f.write("tampered")
    admin.post(f"/api/jobs/{job['id']}/apply")
    assert "changed since the review" in admin.get(f"/api/jobs/{job['id']}").get_json()["log"]


def test_environment_lines_are_checked():
    from importlib import util
    from pathlib import Path
    spec = util.spec_from_file_location("tofu_plugin", Path(__file__).parents[2] / "plugins" / "opentofu" / "plugin.py")
    mod = util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.parse_env("# c\nA=1\n B = two=2 \n", "x") == {"A": "1", "B": "two=2"}
    for bad in ("nokey", "1A=x", "PATH=/tmp", "TF_CLI_CONFIG_FILE=/x"):
        with pytest.raises(PluginError):
            mod.parse_env(bad, "x")


def _landlock():
    from labdex.plugins import landlock
    return landlock.abi() > 0


@pytest.mark.skipif(not _landlock(), reason="this kernel has no Landlock")
def test_tofu_runs_locked_out_of_labdex_data_and_environment(app, admin, infra):
    """A provider or external data source runs code: it must not read labdex's secrets (H1)."""
    import uuid
    from pathlib import Path
    src, tofu, log = infra
    canary = Path(app.config["LABDEX_DATA_DIR"]) / "backups" / f"canary-{uuid.uuid4().hex}.txt"
    canary.parent.mkdir(parents=True, exist_ok=True)
    canary.write_text("labdex's own file\n")
    try:
        make_instance(admin, "opentofu", "iac", _settings(src, tofu, probe=str(canary)))
        job = _plan(admin)
        assert job["status"] == "planned", job["log"]
    finally:
        canary.unlink()
    calls = [c for c in _calls(log) if c["args"][0] != "version"]
    assert calls and not any(c["probe"] for c in calls)
    assert all(c["labdex_env"] == [] for c in calls)
    assert all(c["token"] == SECRET for c in calls)  # its own credentials still arrive


def test_tofu_command_must_be_tofu(admin, infra, tmp_path):
    src, tofu, _ = infra
    other = tmp_path / "bin" / "sh-like"
    other.write_text("#!/bin/sh\nexit 0\n")
    other.chmod(0o755)
    make_instance(admin, "opentofu", "iac", _settings(src, tofu, tofu_path=str(other)))
    r = admin.post("/api/integrations/iac/actions/test").get_json()
    assert r["status"] == "failed" and "isn't an OpenTofu binary" in r["log"]
    inrepo = src / "bin" / "tofu"
    inrepo.parent.mkdir()
    inrepo.write_text(tofu.read_text())
    inrepo.chmod(0o755)
    admin.put("/api/integrations/iac", json={"settings": _settings(src, tofu, tofu_path=str(inrepo))})
    r = admin.post("/api/integrations/iac/actions/test").get_json()
    assert r["status"] == "failed" and "isn't an OpenTofu binary" in r["log"]


def test_each_integration_has_its_own_folder(admin, infra):
    from flask import current_app
    from pathlib import Path
    src, tofu, log = infra
    make_instance(admin, "opentofu", "iac", _settings(src, tofu))
    assert _plan(admin)["status"] == "planned"
    outs = [a.split("=", 1)[1] for c in _calls(log) for a in c["args"] if a.startswith("-out=")]
    home = Path(current_app.config["LABDEX_DATA_DIR"]) / "opentofu" / "iac" / "plans"
    assert outs and all(Path(o).parent == home for o in outs)
