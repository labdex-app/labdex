"""The scheduler keeps the last run of each scheduled action, so an action with a
schedule of N minutes runs once every N minutes and not on every tick after the first N."""
from datetime import timedelta

import pytest

from labdex.models import Integration, Job, db, utcnow
from labdex.plugins import jobs

from .test_plugins import drop_in_app

MANIFEST = """
id: demo
name: Demo
actions:
  - {id: backup, label: Back up, mode: run, schedulable: true}
"""
CODE = """
from labdex.plugins.base import Plugin as Base
class Plugin(Base):
    def run_backup(self, params):
        return {}
"""


@pytest.fixture
def lab(tmp_path):
    app, c, ctx = drop_in_app(tmp_path, MANIFEST, CODE)
    c.post("/api/integrations", json={"plugin_id": "demo", "name": "nas"})
    assert c.put("/api/integrations/nas", json={"enabled": True, "settings": {"schedule_backup": 60}}).status_code == 200
    try:
        yield app
    finally:
        ctx.pop()


def scheduled_runs():
    return db.session.scalar(db.select(db.func.count(Job.id)).where(Job.trigger == "schedule"))


def test_scheduled_action_runs_once_per_interval(lab, monkeypatch):
    start = utcnow()
    clock = {"now": start}
    monkeypatch.setattr(jobs, "utcnow", lambda: clock["now"])

    def tick_at(minutes):
        clock["now"] = start + timedelta(minutes=minutes)
        jobs._tick(lab)
        db.session.expire_all()
        return scheduled_runs()

    assert tick_at(0) == 1                      # never ran: runs now
    assert tick_at(1) == 1
    assert tick_at(61) == 2                     # due again
    # the regression: the second run's time was not saved, so every later tick ran it again
    assert tick_at(61.5) == 2
    assert tick_at(62) == 2
    assert tick_at(120) == 2
    assert tick_at(122) == 3

    integ = db.session.scalar(db.select(Integration).where(Integration.name == "nas"))
    assert integ.state["scheduled"]["backup"] == (start + timedelta(minutes=122)).isoformat()
