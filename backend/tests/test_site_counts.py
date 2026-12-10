"""The sidebar follows the site switcher: host and network counts and the Changes badge are per site."""
import json

from .test_plugins import make_instance
from .test_sites import add_public


def _plan(name, site, status="planned", mode="plan"):
    from labdex.models import Integration, Job, db
    integ = db.session.scalar(db.select(Integration).where(Integration.name == name))
    integ.site = site
    job = Job(integration_id=integ.id, action="x", mode=mode, status=status, plan=[{"op": "create"}] if mode == "plan" else None)
    db.session.add(job)
    db.session.commit()
    return job.id


def test_meta_counts_per_site(admin):
    add_public(admin)
    m = admin.get("/api/meta").get_json()
    by = m["site_counts"]
    assert by["public"] == {"hosts": 1, "networks": 1}
    assert by["home"]["hosts"] == m["counts"]["hosts"] - 1 and by["home"]["networks"] == m["counts"]["networks"] - 1
    assert sum(s["hosts"] for s in by.values()) == m["counts"]["hosts"]


def test_meta_counts_per_site_respect_scopes(admin, make_user):
    add_public(admin)
    pub = make_user("pub", role="viewer", scopes=["site:public"])
    m = pub.get("/api/meta").get_json()
    assert m["counts"]["hosts"] == 1 and m["site_counts"]["public"]["hosts"] == 1 and m["site_counts"]["home"]["hosts"] == 0


def test_pending_event_counts_per_site(admin):
    add_public(admin)
    make_instance(admin, "exports", "home-files", {})
    make_instance(admin, "exports", "pub-files", {})
    _plan("pub-files", "public")
    _plan("pub-files", "public")
    _plan("home-files", "")
    text = admin.get("/api/events?once=1").get_data(as_text=True)
    first = next(b for b in text.split("\n\n") if b.startswith("event: pending"))
    assert json.loads(first.split("data: ")[1]) == {"count": 3, "sites": {"public": 2, "": 1}}


def test_jobs_filter_by_mode_and_several_statuses(admin):
    make_instance(admin, "exports", "files", {})
    planned = _plan("files", "home")
    approved = _plan("files", "home", status="approved")
    _plan("files", "home", status="applied")
    run = _plan("files", "home", status="succeeded", mode="run")
    assert {j["id"] for j in admin.get("/api/jobs?mode=plan&status=planned,approved").get_json()} == {planned, approved}
    assert run not in {j["id"] for j in admin.get("/api/jobs?mode=plan").get_json()}
    assert [j["id"] for j in admin.get("/api/jobs?status=planned").get_json()] == [planned]


def test_old_open_plan_is_not_pushed_out_by_runs(admin):
    """Many scheduled runs after a plan: asking for plans still finds it (the Changes page's Open list)."""
    make_instance(admin, "exports", "files", {})
    old = _plan("files", "home")
    for _ in range(120):
        _plan("files", "home", status="succeeded", mode="run")
    assert old not in {j["id"] for j in admin.get("/api/jobs?limit=100").get_json()}  # what the page used to ask for
    assert old in {j["id"] for j in admin.get("/api/jobs?mode=plan&limit=100").get_json()}
