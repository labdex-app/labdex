"""Admin › General: the "Open in Labterm" switch, off by default and shown to the host page through meta."""


def test_labterm_links_off_by_default_and_switchable(admin):
    assert admin.get("/api/meta").get_json()["labterm_links"] is False
    r = admin.put("/api/admin/settings", json={"labterm_links": "true"})
    assert r.status_code == 200 and r.get_json()["labterm_links"] == "true"
    assert admin.get("/api/meta").get_json()["labterm_links"] is True
    r = admin.put("/api/admin/settings", json={"labterm_links": "yes"})
    assert r.status_code == 422
    assert admin.get("/api/meta").get_json()["labterm_links"] is True
