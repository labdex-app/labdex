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

pytestmark = pytest.mark.usefixtures("vault")  # secret settings live in the vault

SECRET = "cf-token-example-123456"

FAKE = textwrap.dedent("""\
    #!PYTHON
    import json, os, pathlib, sys
    log = pathlib.Path(os.environ["FAKE_TOFU_LOG"])
    args = sys.argv[1:]
    with log.open("a") as f:
        f.write(json.dumps({"args": args, "cwd": os.getcwd(), "token": os.environ.get("CLOUDFLARE_API_TOKEN", ""),
                            "sops": bool(os.environ.get("SOPS_AGE_KEY_FILE"))}) + "\\n")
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
    monkeypatch.setenv("FAKE_TOFU_LOG", str(tmp_path / "calls.jsonl"))
    src = tmp_path / "infra"
    for st in ("tofu/stacks/dns/prod", "tofu/stacks/contabo/prod"):
        (src / st).mkdir(parents=True)
        (src / st / "main.tf").write_text("# example\n")
        (src / st / "show.json").write_text(json.dumps(SHOW))
    (src / "tofu/stacks/dns/prod/.terraform.lock.hcl").write_text("# pinned\n")
    return src, tofu, tmp_path / "calls.jsonl"


def _settings(src, tofu, **kw):
    return {"source": "folder", "path": str(src), "tofu_path": str(tofu), "stacks": ["tofu/stacks/dns/prod", "tofu/stacks/contabo/prod"],
            "environment": "TF_HTTP_USERNAME=labdex", "secret_environment": f"CLOUDFLARE_API_TOKEN={SECRET}",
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
