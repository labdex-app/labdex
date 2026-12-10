"""Host agents: enrolment, the WebSocket link, signed jobs, revocation, metrics, the offline buffer,
service discovery, patches and Ansible bundles. The agent runs in this process against a real
(local) labdex server; commands on the "host" come from a fake runner, never this machine."""
import io
import json
import os
import tarfile
import threading
import time
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from labdex import agents
from labdex.agent import ansible as agent_ansible
from labdex.agent import core, discovery, jobs, protocol
from labdex.models import Agent, AgentJob, AuditEvent, DiscoveredService, HostPatch, db

DNS = "srv-vm-dns-01"

SS = """\
tcp   LISTEN 0      4096         0.0.0.0:22         0.0.0.0:*    users:(("sshd",pid=812,fd=3))
tcp   LISTEN 0      4096            [::]:22            [::]:*    users:(("sshd",pid=812,fd=4))
udp   UNCONN 0      0            0.0.0.0:53         0.0.0.0:*    users:(("dnsd",pid=900,fd=5),("dnsd",pid=900,fd=6))
tcp   LISTEN 0      511        127.0.0.1:6379       0.0.0.0:*    users:(("redis-server",pid=1001,fd=6))
tcp   LISTEN 0      4096         0.0.0.0:5380       0.0.0.0:*    users:(("docker-proxy",pid=1500,fd=4))
tcp   LISTEN 0      4096   127.0.0.53%lo:53         0.0.0.0:*    users:(("systemd-resolve",pid=600,fd=14))
"""
UNITS = "ssh.service loaded active running OpenBSD Secure Shell server\ndnsd.service loaded active running DNS\n"
SHOW = """Id=ssh.service
Description=OpenBSD Secure Shell server
MainPID=812
User=
FragmentPath=/lib/systemd/system/ssh.service
ActiveEnterTimestamp=Mon 2026-11-16 08:00:00 UTC

Id=dnsd.service
Description=DNS
MainPID=900
User=dns
FragmentPath=/etc/systemd/system/dnsd.service
ActiveEnterTimestamp=Mon 2026-11-16 08:00:01 UTC
"""
DOCKER = json.dumps({"ID": "0123456789abcdef", "Names": "technitium", "Image": "technitium/dns-server:13", "Status": "Up 2 days",
                     "Labels": "com.docker.compose.project=dns,other=x", "Ports": "0.0.0.0:5380->5380/tcp, [::]:5380->5380/tcp"})


class FakeRunner(jobs.Runner):
    """The host's commands, canned. Records what it was asked to run."""

    def __init__(self, root=False, programs=("systemctl", "docker", "apt-get")):
        super().__init__(root=root)
        self.programs = set(programs)
        self.calls = []

    def has(self, program):
        return program in self.programs

    def privileged(self, name, timeout=60):
        self.calls.append(name)
        return {"ss": (0, SS, ""), "docker_ps": (0, DOCKER + "\n", ""), "apt_update": (0, "Hit: 1\n", ""),
                "apt_upgrade": (0, "0 upgraded\n", ""), "reboot": (0, "", "")}.get(name, (1, "", "sudo: a password is required"))

    def run(self, argv, timeout=60):
        self.calls.append(argv[0] if argv[0] != "systemctl" else " ".join(argv[:2]))
        if argv[:2] == ["systemctl", "list-units"]:
            return 0, UNITS, ""
        if argv[:2] == ["systemctl", "show"]:
            return 0, SHOW, ""
        return 127, "", "not here"


def fake_proc(tmp_path):
    proc = tmp_path / "proc"
    (proc).mkdir()
    (proc / "uptime").write_text("1000.0 900.0\n")
    procs = {
        812: ("sshd", 1, 0, ["sshd: /usr/sbin/sshd -D [listener]"], "0::/system.slice/ssh.service\n"),
        900: ("dnsd", 1, 107, ["/usr/bin/dnsd", "--admin-password", "hunter2", "--token=abc", "DB_PASS=x",
                               "--upstream", "https://user:pw@dns.example.com/q"], "0::/system.slice/dnsd.service\n"),
        1001: ("redis-server", 1, 108, ["redis-server *:6379"], "0::/system.slice/redis.service\n"),
        1500: ("docker-proxy", 700, 0, ["/usr/bin/docker-proxy", "-proto", "tcp", "-host-port", "5380"], "0::/system.slice/docker.service\n"),
        700: ("dockerd", 1, 0, ["/usr/bin/dockerd", "-H", "fd://"], "0::/system.slice/docker.service\n"),
    }
    for pid, (name, ppid, uid, argv, cgroup) in procs.items():
        d = proc / str(pid)
        d.mkdir()
        (d / "status").write_text(f"Name:\t{name}\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        (d / "cmdline").write_text("\0".join(argv) + "\0")
        (d / "cgroup").write_text(cgroup)
        (d / "stat").write_text(f"{pid} ({name}) S {ppid} " + " ".join(["0"] * 17) + " 5000 0 0\n")
    return str(proc)


# ----------------------------------------------------------------------------- a live hub
@pytest.fixture
def hub(loaded, admin, tmp_path, monkeypatch):
    """Plain http, so no client certificate ever arrives: like a proxy that doesn't pass it on."""
    loaded.config["LABDEX_DATA_DIR"] = str(tmp_path / "data")
    loaded.config["LABDEX_AGENT_MTLS"] = "optional"
    monkeypatch.setattr(protocol, "HEARTBEAT", 1)
    server = make_server("127.0.0.1", 0, loaded, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield {"url": f"http://127.0.0.1:{server.server_port}", "admin": admin, "tmp": tmp_path}
    server.shutdown()


def enrol(hub, allow=(), root=False, allow_root=False, name="a1"):
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/token", json={"allow_root": allow_root})
    assert r.status_code == 201, r.get_json()
    token = r.get_json()["token"]
    assert token.startswith("lxe_") and "install.sh" in r.get_json()["command"] and r.get_json()["sha256"]
    cfg = core.Config("/nonexistent", url=hub["url"], allow=list(allow), state_dir=str(hub["tmp"] / name))
    creds = core.enrol(cfg, token, allow_http=True, root=root)
    return cfg, creds


def start(cfg, creds, runner=None, logs=None):
    a = core.Agent(cfg, creds, runner=runner or FakeRunner(), log=(logs.append if logs is not None else lambda m: None))
    out = {}

    def go():
        try:
            a.run()
        except core.Refused as e:
            out["refused"] = str(e)
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return a, th, out


def wait(cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        db.session.expire_all()
        if cond():
            return True
        time.sleep(0.05)
    raise AssertionError("timed out")


def job_done(admin, job_id):
    def check():
        return admin.get(f"/api/agents/jobs/{job_id}").get_json()["status"] not in ("queued", "sent", "running")
    wait(check)
    return admin.get(f"/api/agents/jobs/{job_id}").get_json()


# ----------------------------------------------------------------------------- enrolment
def test_enrol_once_and_only_once(hub):
    cfg, creds = enrol(hub)
    assert creds["host"] == DNS and creds["key"].startswith("lxa_") and creds["signing_key"]
    stat = os.stat(os.path.join(cfg.state_dir, "credentials.json"))
    assert stat.st_mode & 0o077 == 0
    a = db.session.get(Agent, creds["agent_id"])
    assert a.key_hash != creds["key"] and creds["key"].split("_", 2)[2] not in a.key_hash  # only a hash is kept
    assert agents.authenticate(creds["key"]) is a and agents.authenticate(creds["key"] + "x") is None
    # the token is spent
    c = hub["admin"]
    r = c.post("/api/agents/enrol", json={"token": "lxe_nope"})
    assert r.status_code == 403
    tok = c.post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    assert c.post("/api/agents/enrol", json={"token": tok}).status_code == 200
    assert c.post("/api/agents/enrol", json={"token": tok}).status_code == 403
    # enrolling again revoked the first agent
    db.session.expire_all()
    assert db.session.get(Agent, creds["agent_id"]).revoked_at is not None
    assert {e.action for e in db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "agent"))} >= {"enrol-token", "enrol", "revoke"}


def test_enrol_endpoints_need_no_login_but_tokens_do(hub, loaded):
    from .conftest import client
    anon = client(loaded)
    assert anon.post(f"/api/hosts/{DNS}/agent/token", json={}).status_code == 401
    assert anon.get("/api/agents/install.sh").status_code == 200
    pyz = anon.get("/api/agents/download/labdex-agent.pyz")
    assert pyz.status_code == 200
    import hashlib
    import zipfile
    assert hashlib.sha256(pyz.data).hexdigest() == pyz.headers["X-Labdex-SHA256"]
    names = zipfile.ZipFile(io.BytesIO(pyz.data)).namelist()
    assert "__main__.py" in names and "labdex_agent/core.py" in names and "labdex_agent/protocol.py" in names
    # its libraries go along (nothing from PyPI on hosts), with their licences
    assert {"simple_websocket/__init__.py", "wsproto/__init__.py", "h11/__init__.py"} <= set(names)
    assert any(n.startswith("licenses/wsproto-") for n in names)
    assert anon.get("/api/agents/download/labdex-agent.service").status_code == 200
    assert anon.get("/api/agents/download/secret.key").status_code == 404


def test_a_viewer_cant_make_tokens_and_only_admins_allow_root(hub, make_user):
    viewer = make_user("vic", role="viewer")
    assert viewer.post(f"/api/hosts/{DNS}/agent/token", json={}).status_code == 403
    editor = make_user("eddie", role="editor")
    assert editor.post(f"/api/hosts/{DNS}/agent/token", json={}).status_code == 201
    assert editor.post(f"/api/hosts/{DNS}/agent/token", json={"allow_root": True}).status_code == 403


def test_root_agent_needs_the_hosts_opt_in(hub):
    with pytest.raises(SystemExit, match="root"):
        enrol(hub, root=True)
    cfg, creds = enrol(hub, root=True, allow_root=True)
    assert db.session.get(Agent, creds["agent_id"]).allow_root
    # an administrator takes root away again: the root agent can't link any more
    hub["admin"].patch(f"/api/hosts/{DNS}/agent", json={"allow_root": False})
    agent, th, out = start(cfg, creds, runner=FakeRunner(root=True))
    th.join(10)
    assert "4403" in out["refused"]


# ----------------------------------------------------------------------------- link and jobs
def test_link_ping_heartbeat_metrics_and_audit(hub):
    cfg, creds = enrol(hub)
    agent, th, out = start(cfg, creds)
    a_id = creds["agent_id"]
    wait(lambda: agents.linked(db.session.get(Agent, a_id)))
    admin = hub["admin"]
    info = admin.get(f"/api/hosts/{DNS}/agent").get_json()
    assert info["agent"]["linked"] and info["agent"]["facts"]["hostname"] and info["agent"]["host_allow"] == []
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "ping", "params": {"echo": "hi"}})
    assert r.status_code == 201, r.get_json()
    done = job_done(admin, r.get_json()["id"])
    assert done["status"] == "succeeded" and done["result"]["pong"] and done["result"]["echo"] == "hi"
    # heartbeats bring metrics, exported for VictoriaMetrics
    wait(lambda: db.session.get(Agent, a_id).metrics.get("mem_total"))
    text = admin.get("/api/agents/metrics").get_data(as_text=True)
    assert f'labdex_agent_up{{host="{DNS}",agent="{a_id}"}} 1' in text and "labdex_agent_mem_total{" in text
    # both audit logs
    events = [e.summary for e in db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "agent"))]
    assert any("ping queued" in s for s in events) and any("ping on" in s and "succeeded" in s for s in events)
    lines = [json.loads(x) for x in open(os.path.join(cfg.state_dir, "audit.log"))]
    assert [x["event"] for x in lines] == ["accepted", "finished"] and lines[0]["type"] == "ping"
    agent.stop()


def test_revoke_cuts_a_live_link_at_once(hub):
    cfg, creds = enrol(hub)
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    t0 = time.time()
    assert hub["admin"].delete(f"/api/hosts/{DNS}/agent").status_code == 200
    th.join(10)
    assert not th.is_alive() and "4401" in out["refused"] and time.time() - t0 < 5
    # and it can't come back
    agent2, th2, out2 = start(cfg, creds)
    th2.join(10)
    assert "4401" in out2["refused"]


def test_write_jobs_need_the_capability_at_both_ends(hub):
    admin = hub["admin"]
    cfg, creds = enrol(hub, allow=["patch"])
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "patch.apply"})
    assert r.status_code == 409 and "switch on patch" in r.get_json()["error"]
    assert admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "rm -rf /"}).status_code == 409
    assert admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "facts", "params": {"cmd": "id"}}).status_code == 409
    assert admin.patch(f"/api/hosts/{DNS}/agent", json={"capabilities": ["patch"]}).status_code == 200
    # reboot is off on the host's side
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "patch.apply", "params": {"reboot": True}})
    assert r.status_code == 409
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "patch.apply"})
    assert r.status_code == 201
    runner = FakeRunner()
    agent, th, out = start(cfg, creds, runner=runner)
    done = job_done(admin, r.get_json()["id"])
    assert done["status"] == "succeeded", done
    assert runner.calls[:2] == ["apt_update", "apt_upgrade"] and "reboot" not in runner.calls
    agent.stop()


def test_editors_cant_switch_on_writes(hub, make_user):
    enrol(hub)
    editor = make_user("eddie", role="editor")
    assert editor.patch(f"/api/hosts/{DNS}/agent", json={"capabilities": ["patch"]}).status_code == 403
    assert editor.patch(f"/api/hosts/{DNS}/agent", json={"discovery_every": 30}).status_code == 200
    assert editor.patch(f"/api/hosts/{DNS}/agent", json={"discovery_every": 2}).status_code == 422


def test_agent_refuses_bad_jobs(hub, tmp_path):
    cfg, creds = enrol(hub)
    sent = []
    agent = core.Agent(cfg, creds, runner=FakeRunner(), log=lambda m: None)
    agent._send = lambda m: sent.append(m) or True
    ran = []
    agent.pool.submit = lambda fn, env: ran.append(env)
    a = db.session.get(Agent, creds["agent_id"])
    good = agents.signed(agents.queue(a, "ping"))
    agent.take(good)
    assert len(ran) == 1
    agent.take(good)  # the same job again: a replay
    assert len(ran) == 1
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    now = time.time()
    env = {"v": 1, "id": "x1", "agent": a.id, "host": DNS, "type": "ping", "params": {}, "issued": now, "expires": now + 60}
    agent.take(protocol.sign(Ed25519PrivateKey.generate(), env))          # someone else's key
    agent.take(protocol.sign(agents.signing_key(), env | {"id": "x2", "agent": "deadbeef"}))   # another agent's
    agent.take(protocol.sign(agents.signing_key(), env | {"id": "x3", "expires": now - 3600}))  # expired
    agent.take(protocol.sign(agents.signing_key(), env | {"id": "x4", "type": "shell"}))        # not a job type
    agent.take(protocol.sign(agents.signing_key(), env | {"id": "x5", "type": "patch.apply"}))  # not allowed here
    tampered = protocol.sign(agents.signing_key(), env | {"id": "x6"})
    tampered["job"] = tampered["job"].replace('"ping"', '"facts"')
    agent.take(tampered)
    assert len(ran) == 1
    refused = {m["id"]: m["error"] for m in sent if m.get("t") == "result"}
    assert "bad signature" in refused["x1"] and "another agent" in refused["x2"] and "expired" in refused["x3"]
    assert "unknown job type" in refused["x4"] and "capability" in refused["x5"] and "bad signature" in refused["x6"]
    audit = [json.loads(x) for x in open(os.path.join(cfg.state_dir, "audit.log"))]
    assert sum(1 for x in audit if x["event"] == "refused") == 7


def test_an_expired_token_or_a_token_for_a_gone_host_doesnt_enrol(hub):
    from datetime import timedelta

    from labdex.models import AgentToken, Host, utcnow
    admin = hub["admin"]
    tok = admin.post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    t = db.session.scalar(db.select(AgentToken).order_by(AgentToken.id.desc()))
    t.expires_at = utcnow() - timedelta(seconds=1)
    db.session.commit()
    r = admin.post("/api/agents/enrol", json={"token": tok})
    assert r.status_code == 403 and "expired" in r.get_json()["error"]
    # the same answer for a token that never existed: nothing to learn from it
    assert admin.post("/api/agents/enrol", json={"token": "lxe_" + "x" * 43}).get_json() == r.get_json()
    tok = admin.post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    db.session.delete(db.session.scalar(db.select(Host).where(Host.name == DNS)))
    db.session.commit()
    r = admin.post("/api/agents/enrol", json={"token": tok})
    assert r.status_code == 403 and "gone" in r.get_json()["error"]
    assert db.session.scalar(db.select(db.func.count()).select_from(Agent)) == 0


def test_enrolling_again_cuts_the_older_agents_live_link(hub):
    cfg, creds = enrol(hub, name="old")
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    cfg2, creds2 = enrol(hub, name="new")
    th.join(10)
    assert not th.is_alive() and "4401" in out["refused"]
    agent2, th2, out2 = start(cfg2, creds2)
    wait(lambda: agents.linked(db.session.get(Agent, creds2["agent_id"])))
    assert agents.current(DNS).id == creds2["agent_id"]
    events = [e for e in db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "agent", AuditEvent.action == "revoke"))]
    assert any("re-enrolled" in (e.summary or "") for e in events)
    agent2.stop()


def test_an_agent_revoked_while_offline_is_refused_when_it_comes_back(hub):
    cfg, creds = enrol(hub)
    a = db.session.get(Agent, creds["agent_id"])
    j = agents.queue(a, "ping")
    db.session.commit()
    assert hub["admin"].delete(f"/api/hosts/{DNS}/agent").status_code == 200
    db.session.expire_all()
    assert db.session.get(AgentJob, j.id).status == "cancelled"  # its waiting jobs never go out
    agent, th, out = start(cfg, creds)
    th.join(10)
    assert "4401" in out["refused"] and not os.path.exists(os.path.join(cfg.state_dir, "audit.log"))
    assert hub["admin"].get(f"/api/hosts/{DNS}/agent").get_json()["agent"] is None


def test_results_wait_in_the_buffer_while_the_hub_is_away(hub):
    cfg, creds = enrol(hub)
    agent = core.Agent(cfg, creds, runner=FakeRunner(), log=lambda m: None)
    a = db.session.get(Agent, creds["agent_id"])
    j = agents.queue(a, "facts")
    j.status = "sent"
    db.session.commit()
    msg = agents.signed(j)
    agent.take(msg)  # no link: the ack is lost, the result goes to the buffer
    wait(lambda: len(agent.spool) == 1)
    assert db.session.get(AgentJob, j.id).status == "sent"
    agent.pool = core.ThreadPoolExecutor(max_workers=1)
    th = threading.Thread(target=lambda: agent.run(), daemon=True)
    th.start()
    wait(lambda: db.session.get(AgentJob, j.id).status == "succeeded")
    assert len(agent.spool) == 0 and db.session.get(AgentJob, j.id).result["hostname"]
    agent.stop()


# ----------------------------------------------------------------------------- discovery
def test_redaction():
    argv = ["app", "--password", "s3cret", "--token=abc", "-p", "8080", "DB_PASSWORD=x", "api_key:y",
            "postgres://bob:pw@db.example.com/x", "--verbose", "--keyfile", "/etc/k.pem"]
    out = discovery.redact(argv)
    assert out == ["app", "--password", "***", "--token=***", "-p", "8080", "DB_PASSWORD=***", "api_key:***",
                   "postgres://bob:***@db.example.com/x", "--verbose", "--keyfile", "/etc/k.pem"]


def test_parsers():
    socks = discovery.parse_ss(SS)
    assert [(s["proto"], s["address"], s["port"]) for s in socks] == [
        ("tcp", "0.0.0.0", 22), ("tcp", "::", 22), ("tcp", "127.0.0.53", 53), ("udp", "0.0.0.0", 53),
        ("tcp", "0.0.0.0", 5380), ("tcp", "127.0.0.1", 6379)]
    assert socks[3]["pids"] == [{"name": "dnsd", "pid": 900}]
    assert discovery.unit_of_cgroup("0::/system.slice/docker-abc.scope\n") == "docker-abc.scope"
    assert discovery.unit_of_cgroup("0::/user.slice/user-1000.slice/session-3.scope\n") == "session-3.scope"
    assert discovery.unit_of_cgroup("0::/init.scope/x\n") == "init.scope"
    assert discovery.unit_of_cgroup("") == ""
    units = discovery.parse_show(SHOW)
    assert units[0] == {"unit": "ssh.service", "description": "OpenBSD Secure Shell server", "pid": 812, "user": "root",
                        "path": "/lib/systemd/system/ssh.service", "since": "Mon 2026-11-16 08:00:00 UTC"}
    c = discovery.parse_docker(DOCKER)[0]
    assert c["name"] == "technitium" and c["compose_project"] == "dns" and c["id"] == "0123456789ab"
    assert {(p["address"], p["port"]) for p in c["ports"]} == {("0.0.0.0", 5380), ("::", 5380)}
    assert len(discovery.parse_docker_ports("0.0.0.0:8000-8002->8000-8002/udp")) == 3
    pod = discovery.parse_podman(json.dumps([{"Id": "abcdef1234567890", "Names": ["web"], "Image": "nginx", "State": "running",
                                               "Ports": [{"host_ip": "", "host_port": 8080, "container_port": 80, "protocol": "tcp", "range": 1}]}]))
    assert pod[0]["ports"] == [{"address": "0.0.0.0", "port": 8080, "container_port": 80, "proto": "tcp"}]


def test_discovery_collect(tmp_path):
    runner = FakeRunner()
    out = discovery.collect(runner, proc=fake_proc(tmp_path))
    procs = {p["pid"]: p for p in out["processes"]}
    assert procs[900]["uid"] == 107 and procs[900]["unit"] == "dnsd.service"
    assert procs[900]["cmdline"] == "/usr/bin/dnsd --admin-password *** --token=*** DB_PASS=*** --upstream https://user:***@dns.example.com/q"
    assert procs[1500]["parent"] == {"pid": 700, "name": "dockerd"} and 700 in procs  # the parent comes along
    assert procs[812]["parent"] == {"pid": 1, "name": "systemd"} and procs[812]["started"] > 0
    by = {(s["proto"], s["address"], s["port"]): s for s in out["listeners"]}
    assert by[("tcp", "0.0.0.0", 22)]["units"] == ["ssh.service"]
    assert by[("tcp", "0.0.0.0", 5380)]["container"] == {"engine": "docker", "name": "technitium", "image": "technitium/dns-server:13"}
    assert [u["unit"] for u in out["units"]] == ["ssh.service", "dnsd.service"]
    assert out["containers"][0]["name"] == "technitium" and out["notes"] == []
    # read-only: nothing but the read-only privileged lines and systemctl queries
    assert set(runner.calls) <= {"ss", "docker_ps", "systemctl list-units", "systemctl show"}


def test_discovery_without_sudo_still_lists_ports(tmp_path):
    class NoSudo(FakeRunner):
        def privileged(self, name, timeout=60):
            return 1, "", "sudo: a password is required"

        def run(self, argv, timeout=60):
            if argv[0] == "ss":
                return 0, SS.replace('users:(("sshd",pid=812,fd=3))', ""), ""
            return super().run(argv, timeout)
    out = discovery.collect(NoSudo(), proc=fake_proc(tmp_path))
    assert out["listeners"] and any("sudo rule for ss" in n for n in out["notes"])

    class Hardened(NoSudo):
        def privileged(self, name, timeout=60):
            return 1, "", 'sudo: The "no new privileges" flag is set, which prevents sudo from running as root.'
    out = discovery.collect(Hardened(), proc=str(tmp_path / "proc"))
    assert any("NoNewPrivileges" in n for n in out["notes"])


def test_discovery_lands_in_discovery_and_on_the_host_page(hub, tmp_path):
    cfg, creds = enrol(hub)
    import labdex.agent.discovery as d
    orig = d.collect
    d.collect = lambda runner, proc=None: orig(runner, proc=fake_proc(tmp_path))
    try:
        agent, th, out = start(cfg, creds)
        r = hub["admin"].post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "discovery.services"})
        done = job_done(hub["admin"], r.get_json()["id"])
    finally:
        d.collect = orig
    assert done["status"] == "succeeded", done
    rows = {(s.ip, s.port, s.proto): s for s in db.session.scalars(db.select(DiscoveredService))}
    assert rows[("10.10.100.53", 22, "tcp")].service == "ssh.service" and rows[("10.10.100.53", 22, "tcp")].source == "agent"
    assert rows[("10.10.100.53", 5380, "tcp")].product == "technitium/dns-server:13"
    assert ("fd00:10:10:100::53", 22, "tcp") in rows  # [::]:22 listens on the IPv6 address too
    assert not any(p in (6379,) for (_, p, _) in rows)  # loopback-only stays on the host page
    page = hub["admin"].get(f"/api/hosts/{DNS}/agent").get_json()
    assert any(p["cmdline"].startswith("/usr/bin/dnsd") for p in page["discovery"]["processes"])
    # the next run doesn't see port 22: it closes
    a = db.session.get(Agent, creds["agent_id"])
    agents.record_discovery(a, {"listeners": [], "processes": []})
    assert db.session.scalar(db.select(DiscoveredService).where(DiscoveredService.port == 22, DiscoveredService.ip == "10.10.100.53")).state == "closed"
    agent.stop()


def test_schedule_queues_discovery_and_patch_reports(hub):
    cfg, creds = enrol(hub)
    a = db.session.get(Agent, creds["agent_id"])
    assert agents.tick()["queued"] == 0  # not linked: nothing to queue
    a.connected, a.last_seen = "w", agents.utcnow()
    assert agents.tick()["queued"] == 2
    assert agents.tick()["queued"] == 0  # still waiting
    types = {j.type for j in db.session.scalars(db.select(AgentJob))}
    assert types == {"discovery.services", "patch.report"}
    a.discovery_every = 0
    for j in db.session.scalars(db.select(AgentJob)):
        j.status, j.created_at = "succeeded", j.created_at - agents.timedelta(days=1)
    assert agents.tick()["queued"] == 1  # discovery is off now


def test_patch_apply_stops_when_apt_cant_fetch(tmp_path):
    class Offline(FakeRunner):
        def privileged(self, name, timeout=60):
            self.calls.append(name)
            if name == "apt_update":  # apt-get update exits 0 when a mirror is down
                return 0, "Err:1 http://deb.debian.org/debian bookworm InRelease\n  Could not resolve 'deb.debian.org'\n", \
                    "W: Some index files failed to download.\n"
            return 0, "", ""
    runner = Offline()
    out = jobs.HANDLERS["patch.apply"]({}, jobs.Context(runner, {"patch"}, str(tmp_path)))
    assert not out["ok"] and "couldn't fetch" in out["error"] and runner.calls == ["apt_update"]


def test_the_unit_keeps_sudo_working():
    """systemd sets NoNewPrivileges by itself for a non-root service with any of these, and sudo
    can't run under it (found on Debian 12): the agent's sudo rules would all fail."""
    unit = (Path(core.__file__).parent / "dist" / "labdex-agent.service").read_text()
    lines = [x.split("=", 1)[0] for x in unit.splitlines() if "=" in x and not x.startswith("#")]
    implies_nnp = {"NoNewPrivileges", "PrivateDevices", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
                   "ProtectClock", "ProtectHostname", "RestrictNamespaces", "RestrictRealtime", "RestrictSUIDSGID",
                   "RestrictAddressFamilies", "LockPersonality", "MemoryDenyWriteExecute", "SystemCallArchitectures",
                   "SystemCallFilter", "DynamicUser"}
    assert not implies_nnp & set(lines)
    assert "ProtectSystem" in lines and "CapabilityBoundingSet" in lines
    assert "ExecStart=/opt/labdex-agent/venv/bin/python -I /opt/labdex-agent/labdex-agent.pyz run" in unit


def test_install_script_parses_and_can_roll_back():
    import subprocess
    script = Path(core.__file__).parent / "dist" / "install.sh"
    assert subprocess.run(["sh", "-n", str(script)]).returncode == 0
    text = script.read_text()
    assert "--uninstall" in text and "--purge" in text and "/opt/labdex-agent/venv/bin/python -I" in text


def test_sudoers_rules():
    rules = jobs.sudoers("labdex-agent", set())
    assert "Defaults:labdex-agent !requiretty" in rules
    assert "ss -Htulpn" in rules or "ss is not installed" in rules
    assert "apt-get" not in rules and "shutdown" not in rules
    with_patch = jobs.sudoers("labdex-agent", {"patch"})
    if "apt-get" in with_patch:
        assert "Dpkg\\:\\:Options\\:\\:\\=--force-confold" in with_patch


# ----------------------------------------------------------------------------- patches and ansible
def test_patch_report_lands_in_patch_state(hub, monkeypatch):
    from labdex.agent import patch_report
    monkeypatch.setattr(patch_report, "collect", lambda refresh=False: {"os": "Ubuntu 24.04", "kernel": "6.8", "pending": 1, "reboot": True,
                                                                        "packages": [{"name": "openssl", "from": "1", "to": "2", "security": True}]})
    cfg, creds = enrol(hub)
    agent, th, out = start(cfg, creds)
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "patch.report"})
    assert job_done(hub["admin"], r.get_json()["id"])["status"] == "succeeded"
    row = db.session.scalar(db.select(HostPatch).where(HostPatch.host == DNS, HostPatch.source == "agent"))
    assert row.pending == 1 and row.security == 1 and row.reboot
    agent.stop()


def _tgz(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/shadow"
                t.addfile(info)
                continue
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_bundles_unpack_safely(tmp_path):
    agent_ansible.unpack(_tgz({"ansible/site.yml": b"- hosts: all\n"}), str(tmp_path / "ok"))
    assert (tmp_path / "ok" / "ansible" / "site.yml").exists()
    for bad in ({"../evil.yml": b"x"}, {"/etc/cron.d/x": b"x"}, {"ansible/link": None}):
        with pytest.raises(protocol.BadJob):
            agent_ansible.unpack(_tgz(bad), str(tmp_path / "bad"))
    with pytest.raises(protocol.BadJob):
        agent_ansible.check_params({"bundle": "0" * 64, "playbook": "../x.yml"})
    with pytest.raises(protocol.BadJob):
        agent_ansible.check_params({"bundle": "0" * 64, "playbook": "site.yml", "cmd": "id"})


def test_ansible_needs_root_and_a_matching_bundle(tmp_path):
    data = _tgz({"ansible/site.yml": b"- hosts: all\n"})
    import hashlib
    sha = hashlib.sha256(data).hexdigest()
    params = {"bundle": sha, "playbook": "ansible/site.yml", "vars": {"x": 1}}

    class Root(FakeRunner):
        def run(self, argv, timeout=60):
            self.calls.append(argv)
            return 0, "PLAY RECAP\nlocalhost : ok=1 changed=0\n", ""
    ctx = jobs.Context(FakeRunner(), {"ansible"}, str(tmp_path), fetch_bundle=lambda s: data)
    with pytest.raises(protocol.BadJob, match="root"):
        agent_ansible.run(params, ctx)
    runner = Root(root=True, programs={"ansible-playbook"})
    ctx = jobs.Context(runner, {"ansible"}, str(tmp_path), fetch_bundle=lambda s: data + b"x")
    with pytest.raises(protocol.BadJob, match="signed hash"):
        agent_ansible.run(params, ctx)
    ctx = jobs.Context(runner, {"ansible"}, str(tmp_path), fetch_bundle=lambda s: data)
    out = agent_ansible.run(params | {"check": True}, ctx)
    argv = runner.calls[-1]
    assert out["ok"] and "PLAY RECAP" in out["recap"] and argv[0] == "systemd-run" and "--check" in argv
    i = next(i for i, a in enumerate(argv) if a.endswith("ansible-playbook"))
    assert argv[i + 1:i + 5] == ["-i", "localhost,", "-c", "local"]
    assert not (tmp_path / "bundles" / sha).exists()  # cleaned up


def test_ansible_job_signs_a_bundle_from_git(hub):
    import subprocess
    from labdex import gitsource, sites
    repo = gitsource.repo_dir(sites.default())
    (repo / "ansible").mkdir(parents=True)
    (repo / "ansible" / "site.yml").write_text("- hosts: all\n  tasks: []\n")
    for cmd in (["init", "-q"], ["add", "."], ["-c", "user.email=ci@example.com", "-c", "user.name=ci", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    admin = hub["admin"]
    cfg, creds = enrol(hub, allow=["ansible"])
    assert admin.patch(f"/api/hosts/{DNS}/agent", json={"capabilities": ["ansible"]}).status_code == 200
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "ansible.run", "params": {"playbook": "ansible/site.yml", "check": True}})
    assert r.status_code == 201, r.get_json()
    p = r.get_json()["params"]
    assert len(p["bundle"]) == 64 and len(p["commit"]) == 40 and p["check"] is True
    a = db.session.get(Agent, creds["agent_id"])
    assert agents.bundle(a, p["bundle"]) is None  # not sent yet: not fetchable
    db.session.get(AgentJob, r.get_json()["id"]).status = "sent"
    data = agents.bundle(a, p["bundle"])
    import hashlib
    assert hashlib.sha256(data).hexdigest() == p["bundle"]
    names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
    assert "ansible/site.yml" in names


def test_ansible_takes_no_site_and_reports_a_missing_folder(hub):
    import subprocess
    from labdex import gitsource, sites
    repo = gitsource.repo_dir(sites.default())
    (repo / "ansible").mkdir(parents=True)
    (repo / "ansible" / "site.yml").write_text("- hosts: all\n")
    for cmd in (["init", "-q"], ["add", "."], ["-c", "user.email=ci@example.com", "-c", "user.name=ci", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    admin = hub["admin"]
    enrol(hub, allow=["ansible"])
    admin.patch(f"/api/hosts/{DNS}/agent", json={"capabilities": ["ansible"]})
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "ansible.run", "params": {"site": "../../etc", "playbook": "ansible/site.yml"}})
    assert r.status_code == 409 and "unknown parameters: site" in r.get_json()["error"]
    r = admin.post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "ansible.run", "params": {"playbook": "nope/site.yml"}})
    assert r.status_code == 409 and "couldn't pack nope/" in r.get_json()["error"]


# ----------------------------------------------------------------------------- mTLS client certificates
def _server_cert(tmp_path):
    """A self-signed certificate for 127.0.0.1, as the hub's TLS certificate."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hub.example.com")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "hub.pem", tmp_path / "hub.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(cert_path), str(key_path)


@pytest.fixture
def tls_hub(loaded, admin, tmp_path, monkeypatch):
    """The hub terminating TLS itself and asking for (not demanding) a client certificate from its agent CA."""
    import ssl

    from labdex import agent_pki
    loaded.config["LABDEX_DATA_DIR"] = str(tmp_path / "data")
    loaded.config["LABDEX_AGENT_MTLS"] = "required"
    monkeypatch.setattr(protocol, "HEARTBEAT", 1)
    with loaded.app_context():
        agent_pki.ca()
    cert, key = _server_cert(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    ctx.verify_mode = ssl.CERT_OPTIONAL  # enrolment comes without one
    ctx.load_verify_locations(str(tmp_path / "data" / agent_pki.CA_CERT))
    server = make_server("127.0.0.1", 0, loaded, threaded=True, ssl_context=ctx)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield {"url": f"https://127.0.0.1:{server.server_port}", "admin": admin, "tmp": tmp_path, "ca_file": cert}
    server.shutdown()


def tls_enrol(hub, name="a1"):
    tok = hub["admin"].post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    cfg = core.Config("/nonexistent", url=hub["url"], allow=[], state_dir=str(hub["tmp"] / name), ca_file=hub["ca_file"])
    return cfg, core.enrol(cfg, tok, root=False)


def test_mtls_enrol_issues_a_certificate_and_the_link_needs_it(tls_hub):
    cfg, creds = tls_enrol(tls_hub)
    pem = os.path.join(cfg.state_dir, core.CLIENT_PEM)
    assert os.stat(pem).st_mode & 0o077 == 0 and "PRIVATE KEY" in open(pem).read()
    info = core.certificate_info(cfg.state_dir)
    a = db.session.get(Agent, creds["agent_id"])
    assert a.cert_sha256 == info["sha256"] and a.cert_not_after is not None and "client_cert" not in creds
    logs = []
    agent, th, out = start(cfg, creds, logs=logs)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    cert = tls_hub["admin"].get(f"/api/hosts/{DNS}/agent").get_json()["agent"]["cert"]
    assert cert["mode"] == "required" and cert["issued"] and cert["on_link"] and cert["sha256"] == info["sha256"]
    agent.stop()
    th.join(10)
    # the key alone isn't enough: without its certificate the link is refused, and the agent keeps trying
    os.remove(pem)
    logs = []
    agent, th, out = start(cfg, creds, logs=logs)
    wait(lambda: any("client certificate" in m for m in logs))
    assert th.is_alive() and "refused" not in out
    agent.stop()


def test_mtls_required_refuses_enrolment_without_a_request(tls_hub, loaded):
    tok = tls_hub["admin"].post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    r = tls_hub["admin"].post("/api/agents/enrol", json={"token": tok})
    assert r.status_code == 403 and "client certificate" in r.get_json()["error"]
    from .conftest import client
    assert "BEGIN CERTIFICATE" in client(loaded).get("/api/agents/ca.pem").get_data(as_text=True)


def test_mtls_certificate_checks(hub, loaded):
    import base64
    import ssl
    import urllib.parse

    from labdex import agent_pki
    cfg, creds = enrol(hub)
    a = db.session.get(Agent, creds["agent_id"])
    der = ssl.PEM_cert_to_DER_cert(open(os.path.join(cfg.state_dir, core.CLIENT_PEM)).read().split("-----BEGIN PRIVATE")[0])
    assert agent_pki.check(a, der) is None and agent_pki.check(a, None) is None  # optional: none is fine
    loaded.config["LABDEX_AGENT_MTLS"] = "required"
    assert "requires" in agent_pki.check(a, None)
    loaded.config["LABDEX_AGENT_MTLS"] = "sometimes"
    assert agent_pki.mode() == "required"  # a typo doesn't switch the check off
    # another agent's certificate from the same CA
    _, csr = core.new_request()
    other, _, _ = agent_pki.issue(csr, "0000beef")
    assert "another agent" in agent_pki.check(a, ssl.PEM_cert_to_DER_cert(other))
    # a certificate for this agent that isn't the one on record
    mine, _, _ = agent_pki.issue(csr, a.id)
    assert "on record" in agent_pki.check(a, ssl.PEM_cert_to_DER_cert(mine))
    # one from a CA that isn't this labdex's
    ca = loaded.extensions["labdex"].pop("agent_ca")
    loaded.config["LABDEX_DATA_DIR"] = str(hub["tmp"] / "elsewhere")
    foreign, _, _ = agent_pki.issue(csr, a.id)
    loaded.extensions["labdex"]["agent_ca"] = ca
    assert "isn't from this labdex" in agent_pki.check(a, ssl.PEM_cert_to_DER_cert(foreign))
    # a request that can't be read
    with pytest.raises(agent_pki.CertError):
        agent_pki.issue("-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n-----END CERTIFICATE REQUEST-----\n", a.id)
    # proxy headers: only from trusted proxies, in PEM (escaped) or base64 DER
    loaded.config["LABDEX_AGENT_CERT_HEADER"] = "X-Client-Cert"
    pem = ssl.DER_cert_to_PEM_cert(der)
    for value in (urllib.parse.quote(pem), base64.b64encode(der).decode(), pem.replace("\n", " ")):
        with loaded.test_request_context("/api/agents/link", headers={"X-Client-Cert": value}, environ_base={"REMOTE_ADDR": "10.0.0.2"}):
            loaded.config["LABDEX_TRUSTED_PROXIES"] = []
            assert agent_pki.presented() is None
            loaded.config["LABDEX_TRUSTED_PROXIES"] = ["10.0.0.0/24"]
            assert agent_pki.presented() == der
    loaded.config["LABDEX_TRUSTED_PROXIES"] = []


def test_mtls_renewal_over_the_link(tls_hub):
    from datetime import timedelta

    from labdex.models import utcnow
    cfg, creds = tls_enrol(tls_hub)
    old = core.certificate_info(cfg.state_dir)["sha256"]
    a = db.session.get(Agent, creds["agent_id"])
    a.cert_not_after = utcnow() + timedelta(days=10)  # runs out soon
    db.session.commit()
    logs = []
    agent, th, out = start(cfg, creds, logs=logs)
    wait(lambda: any("new client certificate" in m for m in logs))
    new = core.certificate_info(cfg.state_dir)["sha256"]
    a = db.session.get(Agent, creds["agent_id"])
    assert new != old and a.cert_sha256 == new and a.cert_prev_sha256 == old
    assert a.cert_not_after > utcnow() + timedelta(days=300)
    assert any(e.action == "cert" for e in db.session.scalars(db.select(AuditEvent).where(AuditEvent.object_type == "agent")))
    agent.stop()


def test_certificate_expiry_with_old_and_new_cryptography(tmp_path):
    """cryptography 42 added not_valid_after_utc; Ubuntu 24.04 ships 41, which only has the naive
    not_valid_after. The agent reads either."""
    from datetime import UTC, datetime

    class Old:  # cryptography < 42
        not_valid_after = datetime(2027, 11, 24, 12, 0, 0)

    class New:
        not_valid_after_utc = datetime(2027, 11, 24, 12, 0, 0, tzinfo=UTC)

        @property
        def not_valid_after(self):
            raise AssertionError("deprecated: not used when not_valid_after_utc is there")
    assert core.not_after(Old()) == core.not_after(New()) == datetime(2027, 11, 24, 12, 0, 0, tzinfo=UTC)
    # and the real thing, end to end: a saved certificate's expiry
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key, csr = core.new_request()
    ca = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ca")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(x509.load_pem_x509_csr(csr.encode()).public_key()).serial_number(1)
            .not_valid_before(datetime(2026, 11, 24, tzinfo=UTC)).not_valid_after(datetime(2027, 11, 24, 12, tzinfo=UTC))
            .sign(ca, hashes.SHA256()))
    core.save_certificate(str(tmp_path), key, cert.public_bytes(serialization.Encoding.PEM).decode())
    assert core.certificate_info(str(tmp_path))["not_after"] == "2027-11-24T12:00:00+00:00"


# ----------------------------------------------------------------------------- the Agent tab's actions
def test_the_enrol_command_uses_https(admin, loaded):
    """install.sh only talks https: the command must never carry the http address labdex is asked on."""
    from labdex.api.agents_api import hub_url
    loaded.config["LABDEX_TRUSTED_PROXIES"] = ["10.0.0.0/24"]

    def url(base, headers=None, addr="127.0.0.1"):
        with loaded.test_request_context("/api/hosts/x/agent/token", base_url=base, headers=headers or {}, environ_base={"REMOTE_ADDR": addr}):
            return hub_url()

    # straight to labdex over http: https on the same name, and a note that says it's a guess
    base, note = url("http://labdex.example.com")
    assert base == "https://labdex.example.com" and "only use https" in note
    # behind a trusted proxy that ended TLS: what it forwards
    base, note = url("http://10.0.0.5:8080", {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "lab.example.com"}, "10.0.0.2")
    assert base == "https://lab.example.com" and "only use https" not in note
    # the same headers from anyone else count for nothing
    base, _ = url("http://10.0.0.5:8080", {"X-Forwarded-Host": "evil.example.com"}, "192.0.2.9")
    assert base == "https://10.0.0.5:8080"
    # the configured address wins, with no note; and the command carries it
    r = admin.put("/api/admin/settings", json={"public_url": "https://labdex.lab.example.net/"})
    assert r.status_code < 300, r.get_json()
    assert url("http://10.0.0.5:8080") == ("https://labdex.lab.example.net", "")
    t = admin.post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()
    assert t["url"] == "https://labdex.lab.example.net" and t["url_note"] == ""
    assert t["command"].startswith("{ curl -fsSLo install.sh https://labdex.lab.example.net/api/agents/install.sh || "
                                   "wget -qO install.sh https://labdex.lab.example.net/api/agents/install.sh; } && "
                                   "sudo sh install.sh --python --url https://labdex.lab.example.net --token lxe_")  # no Go binaries here
    r = admin.put("/api/admin/settings", json={"public_url": "http://labdex.lab.example.net"})
    base, note = url("http://10.0.0.5:8080")
    assert base == "https://labdex.lab.example.net" and "http://" in note


def test_the_generated_command_runs(hub, tmp_path):
    """The command as shown: its install.sh accepts the URL (the script stops before it installs anything)."""
    import subprocess
    t = hub["admin"].post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()
    script = (core.__file__ and Path(core.__file__).parent / "dist" / "install.sh")
    args = t["command"].split("sudo sh install.sh ", 1)[1].split()
    # --url … --token … --sha256 …: install.sh checks them first; not root here, so it stops right after
    r = subprocess.run(["sh", str(script), *args], capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert "must be https" not in r.stderr and "give --url" not in r.stderr, r.stderr


def test_reroll_keeps_the_old_key_until_the_new_one_enrols(hub):
    cfg, creds = enrol(hub, allow=("patch",))
    old = creds["agent_id"]
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/token", json={"reroll": True})
    assert r.status_code == 201
    t = r.get_json()
    assert '--allow "patch"' in t["command"]  # install.sh rewrites agent.conf: the host keeps what it allowed
    assert agents.authenticate(creds["key"]) is not None  # still works: nothing ran on the host yet
    ev = db.session.scalars(db.select(AuditEvent).where(AuditEvent.action == "reroll")).all()
    assert ev and old in ev[-1].summary
    cfg2 = core.Config("/nonexistent", url=hub["url"], allow=["patch"], state_dir=str(hub["tmp"] / "a2"))
    new = core.enrol(cfg2, t["token"], allow_http=True, root=False)
    db.session.expire_all()
    assert new["agent_id"] != old and agents.authenticate(creds["key"]) is None
    assert db.session.get(Agent, old).revoked_at is not None


def test_renew_certificate_now(tls_hub, loaded):
    hub = tls_hub
    cfg, creds = tls_enrol(hub)
    # not linked: nothing to ask
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/cert")
    assert r.status_code == 409 and "linked" in r.get_json()["error"]
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    first = db.session.get(Agent, creds["agent_id"]).cert_sha256
    assert first
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/cert")
    assert r.status_code == 202, r.get_json()
    wait(lambda: db.session.get(Agent, creds["agent_id"]).cert_sha256 not in ("", first))
    a = db.session.get(Agent, creds["agent_id"])
    assert a.cert_prev_sha256 == first  # the old one works until the agent links with the new one
    assert db.session.scalars(db.select(AuditEvent).where(AuditEvent.action == "cert-renew")).first() is not None
    agent.stop()
    loaded.config["LABDEX_AGENT_MTLS"] = "off"
    assert hub["admin"].post(f"/api/hosts/{DNS}/agent/cert").status_code == 409


def test_adopt_what_the_agent_found(hub, tmp_path):
    cfg, creds = enrol(hub)
    import labdex.agent.discovery as d
    orig = d.collect
    d.collect = lambda runner, proc=None: orig(runner, proc=fake_proc(tmp_path))
    try:
        agent, th, out = start(cfg, creds)
        r = hub["admin"].post(f"/api/hosts/{DNS}/agent/jobs", json={"type": "discovery.services"})
        assert job_done(hub["admin"], r.get_json()["id"])["status"] == "succeeded"
    finally:
        d.collect = orig
    agent.stop()
    admin = hub["admin"]
    page = admin.get(f"/api/hosts/{DNS}/agent").get_json()
    assert "6379/tcp" not in page["declared"]["ports"]
    r = admin.post(f"/api/hosts/{DNS}/agent/adopt", json={"port": 6379, "proto": "tcp"})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["name"] == "redis" and r.get_json()["port"] == 6379
    page = admin.get(f"/api/hosts/{DNS}/agent").get_json()
    assert page["declared"]["ports"]["6379/tcp"] == "redis"
    host = admin.get(f"/api/hosts/{DNS}").get_json()
    svc = next(s for s in host["services"] if s["name"] == "redis")
    assert svc["description"] == "listens on loopback only"
    # twice is refused, and so is a port the agent never reported
    assert admin.post(f"/api/hosts/{DNS}/agent/adopt", json={"port": 6379, "proto": "tcp"}).status_code == 409
    assert admin.post(f"/api/hosts/{DNS}/agent/adopt", json={"port": 9, "proto": "tcp"}).status_code == 409
    # a systemd unit without a port
    unit = page["discovery"]["units"][0]["unit"]
    r = admin.post(f"/api/hosts/{DNS}/agent/adopt", json={"unit": unit})
    assert r.status_code == 201 and r.get_json()["port"] is None, r.get_json()
    assert unit in admin.get(f"/api/hosts/{DNS}/agent").get_json()["declared"]["units"]
    assert db.session.scalars(db.select(AuditEvent).where(AuditEvent.summary.like("from its agent:%"))).first() is not None


def test_a_linked_agent_counts_as_up(hub):
    from labdex import health
    cfg, creds = enrol(hub)
    assert not any(x["plugin"] == "agent" for x in health.sources().get(DNS, []))
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    src = [x for x in health.sources()[DNS] if x["plugin"] == "agent"]
    assert src and src[0]["state"] == "up"
    assert health.states()[DNS]["live"] == "up"
    agent.stop()


def test_api_answers_say_where_their_time_went(admin):
    t = admin.get("/api/dashboard").headers["Server-Timing"]
    assert t.startswith("app;dur=") and "db;dur=" in t and "queries" in t


def test_metrics_history_every_five_minutes_for_48_hours(hub):
    from datetime import timedelta

    from labdex.models import AgentSample, utcnow
    cfg, creds = enrol(hub)
    a = db.session.get(Agent, creds["agent_id"])
    t0 = utcnow() - timedelta(hours=49)
    m = {"cpu_percent": 10.0, "mem_total": 1000, "mem_available": 250, "root_total": 200, "root_used": 50,
         "net_rx_bytes": 1000, "net_tx_bytes": 0}
    for n in range(0, 49 * 60, 1):  # a heartbeat a minute for 49 hours
        agents._sample(a, m | {"net_rx_bytes": 1000 + n * 60_000}, now=t0 + timedelta(minutes=n))
    db.session.flush()
    assert db.session.scalar(db.select(db.func.count()).select_from(AgentSample)) == 49 * 12
    agents.tick()
    h = agents.history(DNS)
    assert 570 <= len(h) <= 577 and h[-1]["cpu"] == 10.0 and h[-1]["mem"] == 75.0 and h[-1]["disk"] == 25.0
    assert h[-1]["rx"] == 1000 and h[0]["rx"] is None  # 60 kB a minute: 1 kB/s
    page = hub["admin"].get(f"/api/hosts/{DNS}/agent").get_json()
    assert len(page["history"]) == len(h)
    assert len(hub["admin"].get(f"/api/hosts/{DNS}").get_json()["usage_history"]) == len(h)


# ----------------------------------------------------------------------------- post-quantum key exchange
def test_hello_tls_is_kept_short_and_shown(app):
    assert agents.link_tls(None) == {}
    t = agents.link_tls({"version": "TLS 1.3", "group": "X25519MLKEM768", "cipher": "TLS_AES_256_GCM_SHA384", "pq": True, "x": 1})
    assert t == {"version": "TLS 1.3", "group": "X25519MLKEM768", "cipher": "TLS_AES_256_GCM_SHA384", "pq": True}
    assert agents.link_tls({"group": "x" * 500, "pq": "yes"})["pq"] is None
    assert len(agents.link_tls({"group": "x" * 500})["group"]) == 64


def test_pq_required_refuses_a_classical_link(app):
    a = Agent(id="1a2b3c4d", host=DNS, key_hash="")
    app.config["LABDEX_AGENT_PQ"] = "prefer"
    a.link_tls = {"version": "TLS 1.3", "group": "X25519", "cipher": "TLS_AES_128_GCM_SHA256", "pq": False}
    assert agents.pq_problem(a) == ""
    app.config["LABDEX_AGENT_PQ"] = "required"
    assert "X25519 isn't post-quantum" in agents.pq_problem(a)
    a.link_tls = {}
    assert "didn't say" in agents.pq_problem(a)
    a.link_tls = {"version": "TLS 1.3", "group": "", "cipher": "TLS_AES_256_GCM_SHA384", "pq": None}
    assert "Go agent" in agents.pq_problem(a)
    a.link_tls = {"version": "TLS 1.3", "group": "SecP384r1MLKEM1024", "cipher": "TLS_AES_256_GCM_SHA384", "pq": True}
    assert agents.pq_problem(a) == ""
    app.config["LABDEX_AGENT_PQ"] = "requierd"  # a typo is the strict reading
    a.link_tls = {}
    assert agents.pq_problem(a)


def test_pq_required_closes_the_link(hub):
    from flask import current_app
    cfg, creds = enrol(hub)
    current_app.config["LABDEX_AGENT_PQ"] = "required"
    logs = []
    agent, th, out = start(cfg, creds, logs=logs)
    try:
        # the test hub has no TLS at all, so the agent can't report post-quantum key exchange
        wait(lambda: any("post-quantum" in str(m) for m in logs))
        assert not agents.linked(db.session.get(Agent, creds["agent_id"]))
    finally:
        agent.stop()
        current_app.config["LABDEX_AGENT_PQ"] = "prefer"


def test_python_agent_pq_config(tmp_path):
    p = tmp_path / "agent.conf"
    p.write_text("[agent]\nurl = https://hub.example.com\n")
    cfg = core.Config(str(p))
    assert cfg.pq == "prefer"
    ctx = cfg.ssl_context()
    import ssl
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
    p.write_text("[agent]\npq = sometimes\n")
    with pytest.raises(SystemExit, match="pq must be"):
        core.Config(str(p))
    p.write_text("[agent]\npq = require\n")
    cfg = core.Config(str(p))
    if not hasattr(ssl.SSLContext, "set_groups"):
        with pytest.raises(SystemExit, match="Python 3.15"):
            cfg.ssl_context()
    assert core.tls_info(None) == {}


def test_agent_ca_is_p384(app, tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ec

    from labdex import agent_pki
    app.config["LABDEX_DATA_DIR"] = str(tmp_path)
    app.extensions["labdex"].pop("agent_ca", None)
    key, cert = agent_pki.ca()
    assert isinstance(key.curve, ec.SECP384R1) and cert.signature_hash_algorithm.name == "sha384"
    from cryptography import x509
    _, csr = core.new_request()  # the Python agent's own request: P-384 now
    leaf = x509.load_pem_x509_certificate(agent_pki.issue(csr, "1a2b3c4d")[0].encode())
    assert isinstance(leaf.public_key().curve, ec.SECP384R1) and leaf.signature_hash_algorithm.name == "sha384"
    app.extensions["labdex"].pop("agent_ca", None)


# ----------------------------------------------------------------------------- hardening (audit 2026-12-10)
def test_a_certificate_once_used_is_required_on_every_link(tls_hub, loaded):
    """M1: optional mode, but the agent linked with its certificate: the key alone no longer links."""
    loaded.config["LABDEX_AGENT_MTLS"] = "optional"
    cfg, creds = tls_enrol(tls_hub)
    a = db.session.get(Agent, creds["agent_id"])
    assert not a.cert_pinned  # optional: not before the first link shows the certificate gets through
    agent, th, out = start(cfg, creds)
    wait(lambda: db.session.get(Agent, creds["agent_id"]).cert_pinned)
    agent.stop()
    th.join(10)
    from labdex import agent_pki
    a = db.session.get(Agent, creds["agent_id"])
    db.session.refresh(a)
    assert "linked with its client certificate before" in agent_pki.check(a, None)
    assert db.session.scalars(db.select(AuditEvent).where(AuditEvent.action == "cert")).first() is not None
    # a link with the key but without the certificate is refused, and the agent keeps trying
    os.remove(os.path.join(cfg.state_dir, core.CLIENT_PEM))
    logs = []
    agent, th, out = start(cfg, creds, logs=logs)
    wait(lambda: any("client certificate" in m for m in logs))
    assert "refused" not in out
    agent.stop()


def test_a_certificate_needs_the_current_one(hub, loaded):
    """M1: the key alone can't get a new certificate once one is on record."""
    from labdex import agent_pki
    cfg, creds = enrol(hub)
    a = db.session.get(Agent, creds["agent_id"])
    assert a.cert_sha256 and not a.cert_pinned
    assert not agent_pki.may_renew(a, None) and agent_pki.may_renew(a, b"presented")
    a.cert_sha256 = ""
    assert agent_pki.may_renew(a, None)  # none on record yet: the first one is fine
    db.session.rollback()
    # over a live link without the certificate: no renewal asked, a csr is refused and audited
    from datetime import timedelta

    from labdex.models import utcnow
    a = db.session.get(Agent, creds["agent_id"])
    old = a.cert_sha256
    a.cert_not_after = utcnow() + timedelta(days=10)
    db.session.commit()
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    r = hub["admin"].post(f"/api/hosts/{DNS}/agent/cert")
    assert r.status_code == 409 and "reroll" in r.get_json()["error"]
    time.sleep(2)
    a = db.session.get(Agent, creds["agent_id"])
    db.session.refresh(a)
    assert a.cert_sha256 == old
    agent.stop()


def test_mtls_default_is_required_on_a_new_install(loaded, admin):
    from labdex import agent_pki
    from labdex.models import Setting
    loaded.config["LABDEX_AGENT_MTLS"] = ""
    assert agent_pki.mode() == "required" and not agent_pki.configured()
    # an install that had agents before keeps optional (the migration writes this)
    db.session.add(Setting(key=agent_pki.DEFAULT_SETTING, value="optional"))
    db.session.commit()
    assert agent_pki.mode() == "optional"
    loaded.config["LABDEX_AGENT_MTLS"] = "required"
    assert agent_pki.mode() == "required" and agent_pki.configured()
    body = admin.get("/api/agents").get_json()
    assert body["mtls"] == {"mode": "required", "configured": True}


def test_signing_key_lives_in_the_vault(loaded, admin, tmp_path):
    """M3: a plain key moves into the vault (same key), the file goes, and nothing is signed while sealed."""
    from labdex import keyvault
    from labdex.models import VaultEntry
    loaded.config["LABDEX_DATA_DIR"] = str(tmp_path / "data")
    loaded.extensions["labdex"].pop("agent_signing_key", None)
    loaded.extensions["labdex"].pop("agent_signing_public", None)
    assert agents.signing_store() == "plain"
    before = agents.public_key()
    path = tmp_path / "data" / "agent-signing.key"
    assert path.exists() and admin.get("/api/agents").get_json()["signing"]["store"] == "plain"
    r = admin.post("/api/vault/init", json={"passphrase": "correct horse battery staple"})
    assert r.status_code == 200, r.get_json()
    assert not path.exists()  # moved in as the vault was set up
    assert agents.signing_store() == "vault"
    assert agents.public_key() == before  # the agents keep the key they pinned
    assert db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == agents.VAULT_PATH)) is not None
    keyvault.seal()
    with pytest.raises(agents.SigningUnavailable):
        agents.signing_key()
    assert agents.public_key() == before  # enrolment still hands out the pinned key
    assert admin.get("/api/agents").get_json()["signing"] == {"store": "vault", "ready": False, "plain_file": False}
    keyvault.unseal("correct horse battery staple")
    assert agents.public_key() == before
    # the entry deleted while agents are enrolled: say so rather than make a key they'd refuse
    loaded.extensions["labdex"].pop("agent_signing_key", None)
    db.session.delete(db.session.scalar(db.select(VaultEntry).where(VaultEntry.path == agents.VAULT_PATH)))
    db.session.add(Agent(id="0000cafe", host=DNS, key_hash="x"))
    db.session.commit()
    with pytest.raises(agents.SigningUnavailable, match="missing"):
        agents.signing_key()
    keyvault.seal()  # the vault's key is this process's: don't hand it to the next test


def test_signing_key_from_a_mounted_file(loaded, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    f = tmp_path / "signing.pem"
    f.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    loaded.config["LABDEX_AGENT_SIGNING_KEY_FILE"] = str(f)
    loaded.extensions["labdex"].pop("agent_signing_key", None)
    try:
        assert agents.signing_store() == "file"
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        assert agents.public_key() == protocol.b64(raw)
        loaded.config["LABDEX_AGENT_SIGNING_KEY_FILE"] = str(tmp_path / "gone.pem")
        loaded.extensions["labdex"].pop("agent_signing_key", None)
        with pytest.raises(agents.SigningUnavailable):
            agents.signing_key()
    finally:
        loaded.config["LABDEX_AGENT_SIGNING_KEY_FILE"] = ""
        loaded.extensions["labdex"].pop("agent_signing_key", None)


def test_an_enrolment_token_is_used_once_even_in_a_race(loaded, admin, monkeypatch):
    """L3: the check and the use are one statement, so a request that read the token as unused
    loses when another one used it in between."""
    from labdex import store
    from labdex.models import AgentToken, utcnow
    loaded.config["LABDEX_AGENT_MTLS"] = "optional"
    tok = admin.post(f"/api/hosts/{DNS}/agent/token", json={}).get_json()["token"]
    db.session.commit()
    real = store.find_host

    def other_request_wins(name):  # runs between the check and the use
        with db.engine.begin() as conn:
            conn.execute(db.update(AgentToken).values(used_at=utcnow()))
        return real(name)
    monkeypatch.setattr(store, "find_host", other_request_wins)
    with pytest.raises(agents.AgentError, match="used"):
        agents.enrol(tok, {"hostname": "x"})


def test_jobs_wait_while_the_vault_is_sealed(hub):
    """M3: a sealed vault holds jobs back; the link stays, and they go out once it is unsealed."""
    from labdex import keyvault
    cfg, creds = enrol(hub)
    assert hub["admin"].post("/api/vault/init", json={"passphrase": "correct horse battery staple"}).status_code == 200
    agent, th, out = start(cfg, creds)
    wait(lambda: agents.linked(db.session.get(Agent, creds["agent_id"])))
    keyvault.seal()
    j = agents.queue(db.session.get(Agent, creds["agent_id"]), "ping")
    db.session.commit()
    time.sleep(2)
    db.session.expire_all()
    assert db.session.get(AgentJob, j.id).status == "queued"
    assert agents.linked(db.session.get(Agent, creds["agent_id"]))
    keyvault.unseal("correct horse battery staple")
    wait(lambda: db.session.get(AgentJob, j.id).status == "succeeded")
    agent.stop()
    keyvault.seal()  # the vault's key is this process's: don't hand it to the next test
