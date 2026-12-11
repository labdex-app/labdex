"""One site's pages: /api/sites/<site>/… answers like /api/… for that site only (sites.SitePaths)."""
import pytest

from labdex.models import Host, Integration, Job, db

from .test_sites import add_public, oak

PUBLIC = "srv-vm-oak-01"


@pytest.fixture
def two_sites(admin):
    add_public(admin)
    home = sorted(h.name for h in db.session.scalars(db.select(Host).where(Host.site == "home")))
    assert home and PUBLIC not in home
    return home


def names(rows, key="name"):
    return {r[key] for r in rows}


def test_hosts_networks_and_old_query(admin, two_sites):
    assert names(admin.get("/api/sites/public/hosts").get_json()) == {PUBLIC}
    assert names(admin.get("/api/sites/home/hosts").get_json()) == set(two_sites)
    assert names(admin.get("/api/hosts?site=public").get_json()) == {PUBLIC}            # the older form still works
    assert names(admin.get("/api/sites/public/networks").get_json()) == {"contabo"}
    assert "contabo" not in names(admin.get("/api/sites/home/networks").get_json())
    assert len(admin.get("/api/hosts").get_json()) == len(two_sites) + 1               # no site: every site


def test_unknown_site_and_admin_routes(admin, two_sites):
    assert admin.get("/api/sites/nowhere/hosts").status_code == 404
    assert admin.get("/api/sites/public/users").status_code == 404                     # not a per-site page
    assert admin.get("/api/sites").status_code == 200                                  # the site admin's routes stay
    assert admin.get("/api/sites/public/export").status_code == 200
    assert admin.post("/api/sites/public/hosts", json={}).status_code in (404, 405)     # reads only


def test_dashboard_counts_one_site(admin, two_sites):
    d = admin.get("/api/sites/public/dashboard").get_json()
    assert d["counts"]["hosts"] == 1 and d["counts"]["networks"] == 1
    assert [s["code"] for s in d["sites"]] == ["public"]
    assert {e["object_name"] for e in d["changes"] if e["object_type"] in ("host", "network")} <= {PUBLIC, "contabo"}
    everything = admin.get("/api/dashboard").get_json()
    assert everything["counts"]["hosts"] == len(two_sites) + 1
    assert {s["code"] for s in everything["sites"]} == {"home", "public"}


def test_lint_by_object_site(admin, two_sites):
    r = admin.post("/api/hosts", json=oak(2, description="", function=""))                # a public host with findings
    assert r.status_code == 201, r.get_json()
    public = admin.get("/api/sites/public/lint").get_json()["issues"]
    home = admin.get("/api/sites/home/lint").get_json()["issues"]
    hosts = lambda issues: {i["ref"] for i in issues if i["kind"] == "host"}
    assert hosts(public) <= {PUBLIC, "srv-vm-oak-02"}
    assert not hosts(home) & {PUBLIC, "srv-vm-oak-02"}
    # checked on the whole inventory: a scope doesn't make custom aliases lose the other site's networks
    shared = lambda issues: {(i["code"], i["ref"]) for i in issues if i["kind"] not in ("host", "network")}
    assert shared(public) == shared(admin.get("/api/lint").get_json()["issues"])


def test_history_and_jobs(admin, two_sites):
    public = admin.get("/api/sites/public/history?limit=200").get_json()
    objs = {(e["object_type"], e["object_name"]) for e in public if e["object_type"] in ("host", "network")}
    assert objs == {("host", PUBLIC), ("network", "contabo")}
    home = admin.get("/api/sites/home/history?limit=200").get_json()
    assert ("host", PUBLIC) not in {(e["object_type"], e["object_name"]) for e in home}
    changes = admin.get("/api/sites/public/history/changes?since=1d").get_json()["objects"]
    assert {o["object_name"] for o in changes if o["object_type"] == "host"} == {PUBLIC}



def test_jobs_and_integrations_by_site(admin, two_sites):
    from .test_plugins import make_instance
    make_instance(admin, "opnsense", "fw-home", {"url": "https://fw.example.com", "api_key": "k", "api_secret": "s"}, enable=False)
    make_instance(admin, "opnsense", "fw-public", {"url": "https://fw2.example.com", "api_key": "k", "api_secret": "s"}, enable=False)
    assert admin.put("/api/integrations/fw-public", json={"site": "public"}).status_code == 200
    every = admin.post("/api/integrations", json={"plugin_id": "backup", "name": "nightly"})
    assert every.status_code == 201, every.get_json()
    for name in ("fw-home", "fw-public", "nightly"):
        integ = db.session.scalar(db.select(Integration).where(Integration.name == name))
        db.session.add(Job(integration_id=integ.id, action="sync", mode="plan", status="planned", params={}))
    db.session.commit()
    jobs = lambda site: {j["integration"] for j in admin.get(f"/api/sites/{site}/jobs?status=planned").get_json()}
    assert jobs("home") == {"fw-home", "nightly"} and jobs("public") == {"fw-public", "nightly"}  # backups: every site
    integrations = lambda site: names(admin.get(f"/api/sites/{site}/integrations").get_json())
    assert integrations("public") == {"fw-public", "nightly"}
    waiting = lambda site: {j["integration"] for j in admin.get(f"/api/sites/{site}/dashboard").get_json()["waiting"]}
    assert waiting("public") == {"fw-public", "nightly"}


def test_scoped_user_on_a_site_path(two_sites, make_user):
    pub = make_user("pub", role="viewer", scopes=["site:public"])
    assert names(pub.get("/api/sites/public/hosts").get_json()) == {PUBLIC}
    assert pub.get("/api/sites/home/hosts").get_json() == []                            # the path narrows, never widens


@pytest.mark.parametrize("path", ["agents", "aliases", "discovery/summary", "discovery/unknown-hosts", "dns", "nav", "patches",
                                  "search?q=srv", "services", "topology", "topology?view=l3", "workloads"])
def test_every_site_path_answers(admin, two_sites, path):
    r = admin.get(f"/api/sites/public/{path}")
    assert r.status_code == 200, (path, r.get_json())
    assert admin.get(f"/api/sites/nowhere/{path}").status_code == 404


def test_services_topology_and_patches_stay_in_site(admin, two_sites):
    assert names(admin.get("/api/sites/public/services").get_json(), "host") <= {PUBLIC}
    nodes = admin.get("/api/sites/public/topology?view=l3").get_json()["nodes"]
    assert {n["name"] for n in nodes if n["type"] == "network"} == {"contabo"}
    assert names(admin.get("/api/sites/public/patches").get_json()["hosts"]) <= {PUBLIC}
    tree = admin.get("/api/sites/public/nav").get_json()["tree"]
    assert {h["name"] for z in tree for h in [*z["hosts"], *(x for n in z["networks"] for x in n["hosts"])]} <= {PUBLIC}
