"""Browser tests of the built UI (Playwright, Chromium).

Run with LABDEX_E2E=1 after `npm run build` (CI does both). The server runs in
this process on a free port with the example inventory.
"""
import os
import threading

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("LABDEX_E2E") != "1", reason="set LABDEX_E2E=1 (needs the built UI and Playwright)")

USER, PASSWORD = "admin", "correct-horse-battery"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    from pathlib import Path
    from werkzeug.serving import make_server
    from labdex import STATIC_DIR, create_app, inventory
    from labdex.models import db
    if not (STATIC_DIR / "index.html").is_file():
        pytest.skip("UI not built (cd frontend && npm run build)")
    d = tmp_path_factory.mktemp("e2e")
    os.environ["LABDEX_ADMIN_USER"], os.environ["LABDEX_ADMIN_PASSWORD"] = USER, PASSWORD
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{d / 'e2e.db'}", "SECRET_KEY": "e2e", "LABDEX_PLUGIN_DIR": str(d / "p"),
                      "LABDEX_SCHEDULER": False, "LABDEX_AUTO_BACKUP": False,
                      # test_agents_page enrols without a certificate request, as agents from before mTLS do
                      "LABDEX_AGENT_MTLS": "optional"})
    for k in ("LABDEX_ADMIN_USER", "LABDEX_ADMIN_PASSWORD"):
        os.environ.pop(k)  # only for this app's first start; don't leak into other tests
    with app.app_context():
        inventory.import_yaml((Path(__file__).parents[3] / "examples" / "homelab.yaml").read_text())
        db.session.remove()
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def open_host(page, server, name, tab=""):
    """Open a host by name and wait until the page moved on to its stable id (it reloads once)."""
    page.goto(f"{server}/hosts/{name}{'?tab=' + tab if tab else ''}")
    page.wait_for_url(lambda u: f"/hosts/{name}" not in u)
    page.wait_for_selector(".builder" if tab == "overview" else ".tabs")


@pytest.fixture
def page(server):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        p = browser.new_context(viewport={"width": 1400, "height": 900}).new_page()
        p.errors = []
        p.on("console", lambda m: m.type == "error" and p.errors.append(m.text))
        p.on("pageerror", lambda e: p.errors.append(str(e)))
        p.goto(server + "/hosts")
        p.fill("input[autocomplete=username]", USER)
        p.fill("input[type=password]", PASSWORD)
        p.click("button.go")
        p.wait_for_selector("table tbody tr")
        yield p
        assert not p.errors, p.errors
        browser.close()


def test_hosts_search_open_and_back(page):
    page.click(".tabs >> text=Virtual")
    page.wait_for_selector("td >> text=srv-vm-dns-01")
    rows = page.locator("table tbody tr")
    total = rows.count()
    page.fill("input[aria-label=\"Search hosts\"]", "dns")
    page.wait_for_timeout(200)
    assert 0 < rows.count() < total
    rows.first.click()  # a host opens on its own page, no side panel
    page.wait_for_selector(".glance")
    assert "/hosts/" in page.url and "peek=" not in page.url
    page.go_back()
    page.wait_for_selector("table tbody tr")
    assert page.input_value("input[aria-label=\"Search hosts\"]") == "dns"  # the list page was kept alive


def test_host_page_previews_the_diff_and_edits_yaml(page, server):
    open_host(page, server, "srv-vm-ha-01", "overview")
    page.locator("label.field:has(> span:text-is('Function')) input").first.fill("Home automation (e2e)")
    page.click(".oh-acts >> text=Preview diff")
    page.wait_for_selector(".dlg .cb-line.add >> text=Home automation (e2e)")
    assert page.locator(".dlg .cb-line.del").count() == 1
    page.click(".dlg button.primary")
    page.wait_for_selector(".dlg", state="detached")
    page.wait_for_selector(".oh-acts >> text=Saved")
    page.click(".tabs >> text=YAML")
    page.wait_for_selector(".cb-line >> text=Home automation (e2e)")
    page.click("text=Edit YAML")
    box = page.locator("textarea[aria-label='The host as YAML']")
    box.fill(box.input_value().replace("Home automation (e2e)", "Home automation (yaml)"))
    page.click(".yh >> text=Preview diff")
    page.wait_for_selector(".cb-line.add >> text=Home automation (yaml)")
    page.click(".yh button.primary")
    page.wait_for_selector("text=This host’s entry in its site file.")
    assert page.evaluate("async () => (await (await fetch('/api/hosts/srv-vm-ha-01')).json()).function") == "Home automation (yaml)"


def test_edit_host_and_see_it_in_the_list(page, server):
    page.goto(server + "/hosts/srv-vm-dns-01")
    page.wait_for_selector(".glance")
    r = page.evaluate("""async () => {
        const h = await (await fetch('/api/hosts/srv-vm-dns-01')).json()
        const res = await fetch('/api/hosts/srv-vm-dns-01', {method: 'PUT', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
          body: JSON.stringify({...h, function: 'Resolver (e2e)'})})
        return res.status }""")
    assert r == 200
    page.goto(server + "/hosts?kind=virtual")
    page.wait_for_selector("text=Resolver (e2e) >> visible=true")


def test_checks_list_beside_the_finding(page, server):
    page.goto(server + "/lint")
    page.wait_for_selector(".list-pane .row-btn")
    rows = page.locator(".list-pane .row-btn")
    assert rows.count() > 1
    second = rows.nth(1).locator(".rb-title").inner_text()
    rows.nth(1).click()
    page.wait_for_url(lambda u: "item=" in u)
    page.wait_for_selector(f".detail-pane .d-title >> text={second}")
    assert page.locator(".detail-pane >> text=Open").count() >= 1


def test_palette_verb_and_host_plans_and_opens_changes(page, server):
    """Ctrl K "patch <host>": the action comes first; Enter plans it and opens it on Changes."""
    st = page.evaluate("""async () => {
        const h = {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'}
        let r = await fetch('/api/marketplace/install', {method: 'POST', headers: h, body: JSON.stringify({id: 'patching'})})
        if (r.status >= 300) return 'install ' + r.status
        r = await fetch('/api/integrations', {method: 'POST', headers: h, body: JSON.stringify({plugin_id: 'patching', name: 'e2e-patching'})})
        if (r.status !== 201) return 'create ' + r.status + ' ' + await r.text()
        r = await fetch('/api/integrations/e2e-patching', {method: 'PUT', headers: h, body: JSON.stringify({enabled: true, settings: {ssh_user: 'ansible'}})})
        return r.status }""")
    assert st == 200, st
    page.keyboard.press("Control+k")
    page.keyboard.type("patch srv-vm-dns")
    page.wait_for_selector(".pal-g:text-is('Actions') + .pal-r.on >> text=Plan install updates on")
    page.keyboard.press("Enter")
    page.wait_for_url(lambda u: "/changes?job=" in u)
    page.wait_for_selector(".detail-pane >> text=e2e-patching")
    job = page.url.split("job=")[1].split("&")[0]  # leave Changes empty for the tests after this one
    page.evaluate(f"""async () => {{
        for (let n = 0; n < 50; n++) {{
          const j = await (await fetch('/api/jobs/{job}')).json()
          if (!['queued', 'running'].includes(j.status)) {{
            if (j.status === 'planned') await fetch('/api/jobs/{job}/discard', {{method: 'POST', headers: {{'X-Requested-With': 'labdex'}}}})
            return j.status }}
          await new Promise((r) => setTimeout(r, 200))
        }} }}""")


def test_change_elsewhere_arrives_live(page, server):
    """Another tab changes a host; the open list updates through the event stream, without reload."""
    page.fill("input[aria-label=\"Search hosts\"]", "sonos")
    page.wait_for_selector("table tbody tr")
    other = page.context.new_page()
    other.goto(server + "/api/hosts/sonos-living")
    other.evaluate("""async () => {
        const h = await (await fetch('/api/hosts/sonos-living')).json()
        await fetch('/api/hosts/sonos-living', {method: 'PUT', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
          body: JSON.stringify({...h, function: 'Speaker (live)'})}) }""")
    page.wait_for_selector("text=Speaker (live) >> visible=true", timeout=8000)


@pytest.mark.parametrize("path, marker", [
    ("/", ".kpis .kpi"), ("/networks", "table tbody tr"), ("/aliases", "table tbody tr"), ("/services", ".svc-card"),
    ("/admin/approvals", "text=Approval policies"), ("/admin/notifications", "text=Notification channels"),
    ("/lint", "h1"), ("/history", "h1"), ("/integrations", "h1"), ("/zones", "text=Areas and zones"),
    ("/naming", "text=Hostname parts"), ("/dns", "h1"), ("/naming?tab=tags", "text=Tags"), ("/admin/zones", "text=Areas and zones"), ("/features", "h1"),
    ("/about", "text=Changelog"), ("/topology", ".canvas canvas"), ("/networks/srv?tab=map", ".cell"), ("/admin/plugins", "text=Signing keys"),
    ("/policy?tab=firewalls", "text=No firewall enforces the matrix yet"), ("/plugins?tab=market", ".mcard"),
])
def test_pages_render(page, server, path, marker):
    page.goto(server + path)
    page.wait_for_selector(marker)


def test_vip_shows_on_members(page, server):
    r = page.evaluate("""async () => (await fetch('/api/hosts', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
        body: JSON.stringify({name: 'net-vip-k3s-01', kind: 'vip', vip_protocol: 'kube-vip', vip_members: ['srv-vm-k3s-01', 'srv-vm-k3s-02'],
                              interfaces: [{network: 'k8s', ip4: '10.10.128.10', primary: true}]})})).status""")
    assert r == 201
    page.goto(server + "/hosts/srv-vm-k3s-01?tab=network")
    page.wait_for_selector("text=Shared addresses (VIPs)")
    open_host(page, server, "net-vip-k3s-01", "overview")
    page.wait_for_selector(".chip:has-text('srv-vm-k3s-02')")


def test_host_picker_is_not_clipped(page, server):
    page.goto(server + "/hosts/new")
    page.wait_for_selector(".builder")
    page.select_option("select:near(:text('Kind'))", "vip")
    page.fill("input[placeholder='+ member']", "srv")
    page.wait_for_selector(".hp-drop li")
    assert page.evaluate("document.querySelector('.hp-drop').parentElement === document.body")


def test_host_dns_tab_and_fun_suggestions(page, server):
    open_host(page, server, "srv-vm-dns-01", "overview")
    page.click("button:has-text('Suggest')")
    page.wait_for_selector(".sugg .chip")
    page.locator(".sugg .chip").first.click()
    page.click(".tabs >> text=DNS")
    page.click("button:has-text('+ Alias')")
    page.locator("table.recs tbody tr").last.locator("input").first.fill("ns1")
    page.click("button:has-text('Save changes')")
    page.wait_for_selector("td >> text=ns1.lab.example.net")


def test_network_tabs(page, server):
    page.goto(server + "/networks/srv")
    page.wait_for_selector(".tabs >> text=Hosts")
    page.click(".tabs >> text=Usage")
    page.wait_for_selector("text=Next free (static)")
    page.click(".tabs >> text=Hosts")
    page.wait_for_selector("td >> text=srv-vm-dns-01")


def test_palette_finds_by_address_and_opens(page):
    page.keyboard.press("Control+k")
    page.wait_for_selector(".pal input")
    page.keyboard.type("10.10.100.53")
    page.wait_for_selector(".pal-r >> text=srv-vm-dns-01")
    page.keyboard.press("Enter")
    page.wait_for_selector(".glance")
    assert "/hosts/" in page.url and not page.url.endswith("srv-vm-dns-01")  # the stable id, not the name


def test_bulk_tag_two_hosts(page, server):
    boxes = page.locator("td.pick input")
    boxes.nth(0).click()
    boxes.nth(1).click()
    page.click(".bulkbar >> text=Change")
    page.locator(".dlg input[aria-label='Add a tag']").fill("bulky")
    page.keyboard.press("Enter")
    page.click(".dlg-foot >> text=Change 2 hosts")
    page.wait_for_selector(".bulkbar", state="detached")
    page.wait_for_selector("tbody .tagc >> text=bulky")
    assert page.locator("tbody .tagc >> text=bulky").count() == 2


def test_unsaved_changes_ask_before_leaving(page, server):
    open_host(page, server, "srv-vm-dns-01", "overview")
    for _ in range(100):  # loaded: the form holds the host (the CSP rules out wait_for_function)
        if page.input_value("input[placeholder='DNS resolver']"):
            break
        page.wait_for_timeout(50)
    page.fill("input[placeholder='DNS resolver']", "changed but not saved")
    page.click(".side >> text=Networks")
    page.wait_for_selector(".dlg >> text=Leave without saving?")
    page.click(".dlg-foot >> text=Cancel")
    assert "/hosts/" in page.url
    page.keyboard.press("Control+s")
    page.wait_for_selector("button:has-text('Saved')")


def test_theme_switch_sticks(page, server):
    page.click(".who > button")
    page.click(".themes >> text=Light")
    assert page.get_attribute("html", "data-theme") == "light"
    page.reload()
    page.wait_for_selector("table tbody tr")
    assert page.get_attribute("html", "data-theme") == "light"  # kept in this browser, applied before drawing
    page.click(".who > button")
    page.click(".themes >> text=Auto")
    assert page.get_attribute("html", "data-theme") is None


def test_rows_open_with_the_keyboard(page, server):
    page.goto(server + "/networks")
    page.wait_for_selector("table tbody tr[role=link]")
    page.focus("table tbody tr[role=link]")
    page.keyboard.press("Enter")  # the network shows beside the list, and focus moves into it
    page.wait_for_selector(".drawer:focus")
    page.keyboard.press("Escape")  # closes it, focus goes back to the row
    page.wait_for_selector(".drawer", state="detached")
    assert page.evaluate("document.activeElement.getAttribute('role')") == "link"
    page.keyboard.press("Enter")
    page.focus(".drawer >> text=Open network")
    page.keyboard.press("Enter")
    page.wait_for_selector(".tabs >> text=Hosts")
    assert "/networks/" in page.url


def test_tabs_terms_and_groups(page, server):
    tabs = page.locator(".tabs a")
    assert [t.inner_text().split()[0] for t in tabs.all()] == ["Physical", "Virtual", "VIPs"]
    page.fill("input[aria-label=\"Search hosts\"]", "srv-vm-dns")
    page.wait_for_selector("td.empty >> text=1 in Virtual")  # the hit is in another tab: say where
    page.click("td.empty >> text=1 in Virtual")
    page.wait_for_selector("td >> text=srv-vm-dns-01")
    assert "kind=virtual" in page.url
    page.fill("input[aria-label=\"Search hosts\"]", "tag:admin")
    page.click(".tabs >> text=Physical")
    page.wait_for_selector("tbody .tagc >> text=admin")
    n = page.locator("table tbody tr").count()
    assert n >= 1 and all("admin" in r.inner_text() for r in page.locator("table tbody tr").all())
    page.goto(server + "/hosts?group=zone")
    page.wait_for_selector("tr.grph")
    assert page.locator("tr.grph").count() > 1


def test_draft_comes_back(page, server):
    open_host(page, server, "srv-vm-mon-01", "overview")
    for _ in range(100):
        if page.input_value("input[placeholder='DNS resolver']"):
            break
        page.wait_for_timeout(50)
    page.fill("input[placeholder='DNS resolver']", "draft kept")
    page.wait_for_timeout(1000)  # written after a short pause
    page.on("dialog", lambda d: d.accept())  # "leave the page?" from the browser
    page.goto(server + "/hosts")  # a full load: no guard in the way
    open_host(page, server, "srv-vm-mon-01", "overview")
    page.wait_for_selector(".draftbar >> text=Restore them")
    page.click(".draftbar >> text=Restore them")
    assert page.input_value("input[placeholder='DNS resolver']") == "draft kept"
    page.keyboard.press("Control+s")
    page.wait_for_selector("button:has-text('Saved')")
    open_host(page, server, "srv-vm-mon-01", "overview")
    page.wait_for_timeout(500)
    assert page.locator(".draftbar").count() == 0  # saving cleared it


def test_sidebar_marks_detail_pages(page, server):
    page.goto(server + "/hosts/srv-vm-dns-01")
    page.wait_for_selector(".side a[aria-current=page] >> text=Hosts")
    page.goto(server + "/networks/srv")
    page.wait_for_selector(".side a[aria-current=page] >> text=Networks")
    page.goto(server + "/topology")  # another section: every section stays in view, one link is current
    page.wait_for_selector(".side a[aria-current=page] >> text=Topology")
    assert page.locator(".side a[aria-current=page]").count() == 1
    page.wait_for_selector(".side a.nl >> text=Integrations")  # shown once /api/nav has answered
    assert page.locator(".side .grp .nl:visible").count() == page.locator(".side .grp .nl").count()
    page.goto(server + "/cables")  # an area of several pages: its sidebar entry is current, its pages are tabs
    page.wait_for_selector(".side a[aria-current=page] >> text=Physical")
    assert page.locator(".areatabs a[aria-current=page]").inner_text() == "Cables"
    assert page.locator(".crumbs").inner_text().split() == ["All", "sites", "Physical", "Cables"]


def test_topology_views_and_cable_button(page, server):
    page.goto(server + "/topology")
    page.wait_for_selector(".canvas canvas")
    page.wait_for_selector("button:has-text('Cable')")
    # fun names are labels of their own, next to their hosts
    names = page.evaluate("() => document.querySelector('.canvas')._cyreg.cy.nodes('[type = \"name\"]').map((n) => [n.data('of'), n.data('text')])")
    assert names and all(of.startswith("h:") and text for of, text in names)
    page.click(".tabs >> text=Networks (L3 / VLANs)")
    page.wait_for_selector("text=in several networks")
    assert "view=l3" in page.url


def test_zone_page_by_its_id(page, server):
    page.goto(server + "/zones")
    page.wait_for_selector("a.zlink >> text=DC_TC")
    page.click("a.zlink >> text=DC_TC")
    page.wait_for_selector("h2 >> text=Networks")
    page.wait_for_selector("td >> text=srv")
    assert "/zones/" in page.url and not page.url.endswith("DC_TC")
    page.click("td >> text=srv")
    page.wait_for_selector(".tabs >> text=Hosts")
    assert "/networks/" in page.url and not page.url.endswith("/srv")


def test_dashboard_cards(page, server):
    page.goto(server + "/")
    page.wait_for_selector(".kpis .kpi")  # the start page leads with the numbers strip
    assert page.locator(".ditem .tile").count() == 0  # so its counts card is left out there
    page.click("a:has-text('Dashboard') >> nth=-1")  # "+ Dashboard"
    page.fill(".dlg input", "Links")
    page.click(".dlg-foot >> text=Create")
    page.wait_for_selector(".tabs >> text=Links")
    page.click("button:has-text('Edit')")
    page.click("button:has-text('Card')")
    page.click(".choice >> text=Links of your own")
    page.locator(".linkrow input").nth(0).fill("Jellyfin")
    page.locator(".linkrow input").nth(1).fill("javascript:alert(1)")
    page.wait_for_selector(".dlg .err >> text=an address starts with http")  # refused: only http(s) or a labdex page
    assert page.is_disabled(".dlg-foot >> text=Apply")
    page.locator(".linkrow input").nth(1).fill("https://jellyfin.example.net")
    page.click(".dlg-foot >> text=Apply")
    page.click("button:has-text('Done')")
    page.wait_for_selector("a.lk[href='https://jellyfin.example.net']")
    page.wait_for_selector("button:has-text('Edit')")  # the save has landed: the link shows while editing too
    page.reload()
    page.wait_for_selector("a.lk >> text=Jellyfin")


def test_rack_put_a_host_in(page, server):
    r = page.evaluate("""async () => (await fetch('/api/racks', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
        body: JSON.stringify({name: 'R9', units: 12})})).status""")
    assert r == 201
    page.goto(server + "/racks")
    page.wait_for_selector(".rack >> text=R9")
    page.click(".rside >> nth=0 >> button.free[aria-label^='Front U12']")
    page.fill(".dlg input[placeholder^='Switch']", "net-sw-core")
    page.click(".hp-drop li >> text=net-sw-core-01")
    page.click(".dlg-foot >> text=Put it here")
    page.wait_for_selector(".dev >> text=net-sw-core-01")
    open_host(page, server, "net-sw-core-01")
    page.wait_for_selector(".glance >> text=R9")


def test_rack_panel(page, server):
    page.evaluate("""async () => fetch('/api/racks', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
        body: JSON.stringify({name: 'R8', units: 6})})""")
    page.goto(server + "/racks?site=")
    page.wait_for_selector(".rack >> text=R8")
    rack = page.locator(".rack", has_text="R8")
    rack.locator("button.free[aria-label^='Front U6']").click()
    page.click("text=A panel or something else")
    page.fill(".dlg input[placeholder='PP-A']", "PP-B")
    page.fill(".dlg input[placeholder^='24 ×']", "to the office")
    page.click(".dlg-foot >> text=Put it here")
    page.wait_for_selector(".item >> text=PP-B")


def test_vault_set_up_add_and_reveal(page, server):
    page.goto(server + "/vault")
    page.wait_for_selector("text=Set up the vault")
    pw = page.locator("input[type=password]")
    pw.nth(0).fill("blue horse staple battery")
    pw.nth(1).fill("blue horse staple battery")
    page.click("button:has-text('Set up the vault')")
    page.wait_for_selector("text=unsealed")
    open_host(page, server, "srv-vm-dns-01", "secrets")
    page.click("text=Secret for this host")
    page.fill(".dlg input[placeholder^='hosts/']", "hosts/srv-vm-dns-01/root")
    page.fill("input[aria-label='username value']", "root")
    page.fill("input[aria-label='password value']", "dns-root-pw-123")
    page.click(".dlg-foot >> text=Create")
    page.click("td >> text=hosts/srv-vm-dns-01/root")
    page.wait_for_selector(".fld >> text=password")
    assert page.locator("text=dns-root-pw-123").count() == 0
    page.click("button[aria-label='Reveal password']")
    page.fill("input[autocomplete=current-password]", PASSWORD)
    page.click(".dlg-foot >> text=Confirm")
    page.wait_for_selector(".fval >> text=dns-root-pw-123")


def test_bulk_add_interfaces(page, server):
    open_host(page, server, "net-sw-core-01", "network")
    page.click("button:has-text('Several')")
    page.fill("input[aria-label='Name pattern']", "xe-0/1/[0-3]")
    page.locator(".dlg select").nth(1).select_option("sfp+")
    assert page.locator(".dlg input[list='port-speeds']").input_value() == "10G"  # the connector's usual speed
    page.click(".dlg-foot >> text=Add 4")
    page.wait_for_selector(".li >> text=xe-0/1/3")
    assert page.locator(".ifgroup >> text=Physical").count() == 1
    page.click("button:has-text('Save changes')")
    page.wait_for_selector("button:has-text('Saved')")
    assert page.locator(".li >> text=sfp+ · 10G").count() == 4


def test_sidebar_shows_every_section_and_search_finds_zones(page, server):
    page.goto(server + "/hosts")
    page.wait_for_selector("table tbody tr")
    for label in ("Inventory", "Network", "Operate", "Change"):  # labels, not toggles: all links stay in view
        assert page.locator(f".side h2.gh:has-text('{label}')").count() == 1
    assert page.locator(".side a.nl:has-text('Topology')").is_visible() and page.locator(".side a.nl:has-text('Hosts')").is_visible()
    assert page.locator(".side-zones").count() == 0  # zones moved to the search
    page.keyboard.press("Control+k")
    page.fill("input[aria-label=Search]", "DC_TC")
    page.click(".pal-t:text-is('DC_TC')")
    page.wait_for_url("**/zones/*")


def test_cable_list_label_and_port_map(page, server):
    r = page.evaluate("""async () => (await fetch('/api/topology/cables', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
        body: JSON.stringify({a: {host: 'net-sw-core-01', port: 'ge-0/0/1'}, b: {host: 'srv-pm-pve-01', port: 'eno1'}, speed: '10G'})})).status""")
    assert r == 201
    page.goto(server + "/cables")
    row = page.locator("tr", has_text="srv-pm-pve-01")
    row.locator("button[aria-label^='Edit']").click()
    page.click(".dlg button:has-text('Next free')")
    page.fill(".dlg input[placeholder='3']", "1.5")
    page.click(".dlg-foot >> text=Save")
    page.wait_for_selector("td >> text=C-0001")
    assert page.locator("td >> text=1.5 m").count() == 1
    # the switch's front panel: the cabled port is lit and names where it goes
    for n in range(2, 6):  # enough ports for a panel
        page.evaluate(f"""async () => fetch('/api/topology/cables', {{method: 'POST', headers: {{'Content-Type': 'application/json', 'X-Requested-With': 'labdex'}},
            body: JSON.stringify({{a: {{host: 'net-sw-core-01', port: 'ge-0/0/{n}'}}, b: {{host: 'net-sw-core-01', port: 'ge-0/0/{n + 10}'}}}})}})""")
    open_host(page, server, "net-sw-core-01")
    page.wait_for_selector(".hostdash .pm .port.on")
    assert page.locator(".hostdash .pm .port[aria-label*='srv-pm-pve-01 eno1']").count() == 1


def test_marketplace_install_and_uninstall(page, server):
    page.goto(server + "/plugins")
    page.wait_for_selector(".pcard")
    before = page.locator(".tabs a", has_text="Installed").inner_text().split()[-1]
    assert page.locator(".pcard .pname", has_text="OPNsense").count() == 0  # not installed on a new labdex
    page.click(".more a")  # "Browse the Marketplace"
    page.click(".seg button:has-text('Not installed')")
    card = page.locator(".mcard", has=page.locator("button.mname", has_text="OPNsense"))
    card.get_by_role("button", name="Install", exact=True).click()
    card.locator(".done").wait_for()
    page.click(".tabs a:has-text('Installed')")
    page.wait_for_selector(".pcard .pname:has-text('OPNsense')")
    page.click(".tabs a:has-text('Marketplace')")
    page.click("button.mname:has-text('OPNsense')")
    page.locator(".dlg-foot").get_by_role("button", name="Uninstall", exact=True).click()
    page.locator(".dlg-foot").last.get_by_role("button", name="Uninstall", exact=True).click()
    page.wait_for_selector(".dlg-foot >> role=button[name='Install']")
    page.wait_for_function("(n) => document.querySelector('.tabs a').innerText.trim().endsWith(' ' + n)", arg=before)


def test_marketplace_install_from_a_repository_below_the_fold(page, server, tmp_path):
    """A repository's plugin is confirmed before it installs; the confirmation sits above the cards,
    so a click on a card further down has to bring it into view (else the button seems to do nothing)."""
    import shutil
    from flask import Response
    from labdex.plugins import installer, trust
    from tests.fakes import FakeServer
    from tests.test_v04 import make_plugin
    src, out = tmp_path / "src", tmp_path / "out"
    hello = make_plugin(tmp_path)
    for i in range(1, 13):
        d = src / f"hello{i}"
        shutil.copytree(hello, d)
        y = d / "plugin.yaml"
        y.write_text(y.read_text().replace("id: hello", f"id: hello{i}").replace("name: Hello", f"name: Hello {i:02}"))
    pem, _ = trust.keygen()
    installer.build_repository(src, out, pem, "E2E repo")
    repo = FakeServer(lambda req: Response((out / req.path.lstrip("/")).read_bytes()) if (out / req.path.lstrip("/")).is_file() else Response("", 404))
    try:
        assert page.evaluate("""async (url) => {
          const h = { 'Content-Type': 'application/json', 'X-Requested-With': 'labdex' }
          const k = await (await fetch('/api/plugin-repos/preview', { method: 'POST', headers: h, body: JSON.stringify({ url }) })).json()
          return (await fetch('/api/plugin-repos', { method: 'POST', headers: h, body: JSON.stringify({ url, key_id: k.key_id }) })).status
        }""", repo.url + "/index.json") == 201
        page.goto(server + "/plugins?tab=market")
        card = page.locator(".mcard", has=page.locator("button.mname", has_text="Hello 12"))
        card.scroll_into_view_if_needed()
        with page.expect_response(lambda r: r.url.endswith("/api/marketplace/install")) as r:
            card.get_by_role("button", name="Install", exact=True).click()
        staged = r.value.json()
        assert r.value.ok and staged["id"] == "hello12" and staged["installable"], staged
        confirm = page.locator(".stage", has_text="Install Hello 12 1.0?")
        # in view, give or take the fraction of a pixel that scaled font sizes leave (scrolling stops on whole pixels)
        page.wait_for_function("(e) => { const r = e.getBoundingClientRect(); return r.top > -1 && r.bottom < innerHeight + 1 }", arg=confirm.element_handle())
        if staged["needs_confirmation"]:
            confirm.locator("label.check input").check()
        confirm.get_by_role("button", name="Install", exact=True).click()
        card.locator(".done").wait_for()
    finally:
        repo.close()


def test_site_git_source(page, server, tmp_path):
    import subprocess
    bare = tmp_path / "lab.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    page.goto(server + "/admin/sites")
    page.click("button[aria-label='Edit site']")
    page.fill(".dlg input[placeholder^='https://gitlab']", str(bare))
    page.wait_for_selector(".dlg >> text=Edits made here")
    page.click(".dlg-foot >> text=Save site")
    page.wait_for_selector(".li .git >> text=labdex/home.yaml")
    page.click("button[aria-label='Sync with git now']")
    page.wait_for_selector(".li .git >> text=at ")  # the commit it's at
    out = subprocess.run(["git", "-C", str(bare), "log", "-1", "--format=%s"], capture_output=True, text=True).stdout
    assert out.strip() == "labdex: site home"
    page.click("button[aria-label='Edit site']")
    page.wait_for_selector(".dlg >> text=Webhook:")
    page.screenshot(path=str(tmp_path / "sites-git.png"))
    assert not page.errors


def test_patches_page_and_host_card(page, server, tmp_path):
    report = {"source": "agent", "hosts": {
        "srv-vm-dns-01": {"os": "Ubuntu 24.04.1 LTS", "kernel": "6.8.0-45-generic", "reboot": True,
                          "packages": [{"name": "openssl", "from": "3.0.13-0ubuntu3.4", "to": "3.0.13-0ubuntu3.5", "security": True}, {"name": "tzdata"}]},
        "srv-vm-mon-01": {"os": "Debian GNU/Linux 12 (bookworm)", "pending": 0, "patched_at": "2026-11-10T06:00:00Z"}}}
    status = page.evaluate("""async (r) => (await fetch('/api/patches', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'},
        body: JSON.stringify(r)})).status""", report)
    assert status == 200
    page.goto(server + "/patches")
    page.wait_for_selector("td >> text=srv-vm-dns-01")
    assert page.locator(".kpi.security b").inner_text() == "1"
    page.screenshot(path=str(tmp_path / "patches.png"))
    page.click("tr.click:has-text('srv-vm-dns-01')")  # no side panel: the host's Updates tab
    page.wait_for_selector("td >> text=openssl")
    assert "tab=updates" in page.url
    page.go_back()
    page.wait_for_selector("td >> text=srv-vm-dns-01")
    page.click(".kpi.current")
    page.wait_for_function("document.querySelectorAll('tr.click').length === 1")
    open_host(page, server, "srv-vm-dns-01")
    page.wait_for_selector(".glance >> text=1 security")
    page.screenshot(path=str(tmp_path / "host-patches.png"))


def test_changes_page_lists_plans_beside_the_detail(page, server):
    page.goto(server + "/changes")
    page.wait_for_selector(".side a[aria-current=page] >> text=Changes")
    assert page.locator(".list-pane .chip.on").inner_text().startswith("Open")
    page.wait_for_selector(".lp-empty >> text=Nothing waiting")  # the example inventory has no integrations
    page.click(".areatabs >> text=Change sets")
    page.wait_for_url("**/changesets")
    assert page.locator(".side a[aria-current=page]").inner_text().startswith("Changes")
    assert not page.errors


def test_pin_a_host_and_hide_a_page(page, server):
    open_host(page, server, "srv-vm-dns-01")
    # the pin shows at once but saves in the background: wait for the save, or the reload below can miss it
    with page.expect_response(lambda r: r.url.endswith("/api/me/sidebar") and r.request.method == "PUT") as saved:
        page.click("button.pin")
    assert saved.value.ok
    page.wait_for_selector(".side #grp-pins")
    assert page.locator(".side .grp:has(#grp-pins) a.nl").count() == 1
    page.goto(server + "/account/sidebar")
    page.click("label.check:has(input[aria-label='Show Physical in the sidebar'])")
    page.wait_for_selector(".side a.nl:has-text('Physical')", state="detached")
    page.click("button:has-text('Unpin')")
    page.wait_for_selector(".side #grp-pins", state="detached")
    page.click("button:has-text('Use the default pages')")
    page.wait_for_selector(".side a.nl:has-text('Physical')")
    # drag a page by its grip: Services above Hosts
    rows = page.locator(".pgrp").nth(1).locator("li")
    rows.nth(2).locator(".grip").drag_to(rows.nth(0))
    page.wait_for_function("() => document.querySelectorAll('.pgrp')[1].querySelector('li').innerText.includes('Services')")
    page.click("button:has-text('Use the default pages')")
    # an administrator's pages become everyone's default
    page.click("label.check:has(input[aria-label='Show DNS in the sidebar'])")
    page.wait_for_selector(".side a.nl:has-text('DNS')", state="detached")
    page.click("button:has-text('Make these pages the default')")
    page.wait_for_selector(".toast >> text=default for everyone")
    page.click("button:has-text('Use the default pages')")
    page.wait_for_selector(".h-tag >> text=pages: the default")
    assert page.locator(".side a.nl:has-text('DNS')").count() == 0
    assert page.evaluate("""async () => (await fetch('/api/admin/sidebar-default', {method: 'PUT',
        headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'}, body: '{}'})).status""") == 200


def test_agents_page(page, server, tmp_path):
    token = page.evaluate("""async () => (await (await fetch('/api/hosts/srv-vm-dns-01/agent/token', {method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'}, body: '{}'})).json()).token""")
    from labdex.agent import core
    _, csr = core.new_request()  # client certificates are required by default (#122)
    status = page.evaluate("""async ([t, csr]) => (await fetch('/api/agents/enrol', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({token: t, hostname: 'dns01', version: '0.1.0', allow: [], csr})})).status""", [token, csr])
    assert status == 200
    page.goto(server + "/agents")
    page.wait_for_selector("td >> text=srv-vm-dns-01")
    assert page.locator(".kpi.offline b").inner_text() == "1" and page.locator(".kpi.linked b").inner_text() == "0"
    assert page.locator("td >> text=read-only").count() == 1
    page.screenshot(path=str(tmp_path / "agents.png"))
    page.click("td a >> text=srv-vm-dns-01")
    page.wait_for_selector(".tabs a.router-link-active >> text=Agent")


# What the app shows, recorded on every DOM change: a flicker is any other view in between.
_VIEWS = """() => { window.__views = []; const look = () => {
  const v = document.querySelector('main.signin') ? 'signin' : document.querySelector('.shell') ? 'shell'
    : document.querySelector('.errbox') ? 'error' : 'blank'
  if (window.__views.at(-1) !== v) window.__views.push(v) }
  look(); new MutationObserver(look).observe(document, {subtree: true, childList: true}) }"""


@pytest.fixture
def signin(server):
    """The sign-in page, not signed in yet, with the views recorded from here on."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        p = browser.new_context(viewport={"width": 1400, "height": 900}).new_page()
        p.goto(server + "/")
        p.wait_for_selector("main.signin input[type=password]")
        p.evaluate(_VIEWS)
        yield p
        browser.close()


def _sign_in(p):
    p.fill("input[autocomplete=username]", USER)
    p.fill("input[type=password]", PASSWORD)
    p.click("button.go")


@pytest.mark.parametrize("path", ["/api/auth/login", "/api/meta"])
@pytest.mark.parametrize("status", [404, 500])
def test_sign_in_stays_put_on_a_backend_error(signin, path, status):
    """A 404 or 500 on signing in, or right after: the form stays, says what went wrong, and works once the server does."""
    signin.route(f"**{path}", lambda r: r.fulfill(status=status, content_type="text/html", body="<h1>nope</h1>"))
    _sign_in(signin)
    signin.wait_for_selector(f"main.signin .errbox >> text={status}")
    assert signin.locator("main.signin .errbox").inner_text().startswith(
        "Signed in, but labdex didn't load" if path == "/api/meta" else "labdex answered with")
    signin.wait_for_selector("button.go:text-is('Sign in')")  # not stuck on "Signing in…"
    assert signin.evaluate("window.__views") == ["signin"]
    signin.unroute(f"**{path}")
    _sign_in(signin)
    signin.wait_for_selector(".shell")
    assert signin.evaluate("window.__views") == ["signin", "shell"]  # no blank page between


def test_retry_keeps_the_error_until_it_knows(server):
    """The page-wide error (labdex unreachable on load): Retry doesn't blank the page while it asks again."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        p = browser.new_page()
        p.route("**/api/auth/status", lambda r: r.fulfill(status=500, content_type="text/html", body="<h1>nope</h1>"))
        p.goto(server + "/")
        p.wait_for_selector(".errbox >> text=500")
        p.evaluate(_VIEWS)
        p.click(".errbox button")
        p.wait_for_selector(".errbox button:text-is('Retry'):enabled")
        assert p.evaluate("window.__views") == ["error"]
        p.unroute("**/api/auth/status")
        p.click(".errbox button")
        p.wait_for_selector("main.signin")
        assert p.evaluate("window.__views") == ["error", "signin"]
        browser.close()


def test_site_in_the_address(page, server):
    """The switcher puts the site in the path (/sites/public/hosts); pages show only that site, links
    inside the app keep it, and addresses from before (/hosts?site=public) move there."""
    post = """async ([url, body, method]) => (await fetch(url, {method: method || 'POST', body: body ? JSON.stringify(body) : undefined,
        headers: {'Content-Type': 'application/json', 'X-Requested-With': 'labdex'}})).status"""
    assert page.evaluate(post, ["/api/sites", {"code": "public", "name": "Public"}]) == 201
    assert page.evaluate(post, ["/api/networks", {"name": "contabo", "site": "public", "zone": "DMZ_TC", "prefix4": "203.0.113.0/24"}]) == 201
    assert page.evaluate(post, ["/api/hosts", {"name": "srv-vm-oak-01", "site": "public", "zone": "DMZ_TC",
                                               "interfaces": [{"network": "contabo", "ip4": "203.0.113.11", "primary": True}]}]) == 201
    try:
        page.goto(server + "/")
        page.select_option(".siteswitch select", "public")
        page.wait_for_url(f"{server}/sites/public")
        page.wait_for_selector(".kpi >> text=Hosts online")
        page.click(".kpi:has-text('Hosts online')")  # a plain /hosts link keeps the site
        page.wait_for_url(f"{server}/sites/public/hosts")
        page.click(".tabs >> text=Virtual")
        page.wait_for_selector("td >> text=srv-vm-oak-01")
        assert page.locator("table tbody tr").count() == 1
        page.click(".side a.nl >> text=Inbox")
        page.wait_for_url(f"{server}/sites/public/lint")
        page.goto(server + "/networks?site=public")  # an address from before sites were in the path
        page.wait_for_url(f"{server}/sites/public/networks")
        page.wait_for_selector("td >> text=contabo")
        assert page.locator("table tbody tr").count() == 1
        page.select_option(".siteswitch select", "")
        page.wait_for_url(f"{server}/networks")
        page.locator("table tbody tr").nth(1).wait_for()  # every site's networks again
        page.goto(server + "/sites/nowhere/hosts")  # a site that doesn't exist: every site
        page.wait_for_url(f"{server}/hosts")
    finally:
        page.evaluate(post, ["/api/hosts/srv-vm-oak-01", None, "DELETE"])
        page.evaluate(post, ["/api/networks/contabo", None, "DELETE"])
        page.evaluate(post, ["/api/sites/public", None, "DELETE"])
