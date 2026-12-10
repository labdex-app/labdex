"""Command line: `labdex <command>` (or `flask --app labdex <command>`).

    labdex run                         start the web server (development)
    labdex user create NAME [--admin]  create a user (asks for the password)
    labdex user password NAME          set a new password
    labdex token create USER NAME      create an API token (printed once)
    labdex import inventory.yaml       replace the inventory with a YAML file
    labdex export [-o file]            write the inventory as YAML
    labdex lint                        check conventions; exit 1 on errors
    labdex plan FILE [--base FILE]     what importing a file would change (for merge requests)
    labdex diff --since 7d             what changed in the inventory since then
    labdex changeset FILE [--apply]    preview (or apply) a file of inventory changes as one unit
    labdex openapi [-o file]           the OpenAPI description of the REST API
    labdex import-from SOURCE          add networks and hosts from netbox, phpipam or csv (preview first)
    labdex plugins                     list plugins and integrations
    labdex action INTEGRATION ACTION   run an integration action (plans are applied with --apply)
    labdex worker                      run queued jobs and the scheduler (with LABDEX_WORKER=external)
    labdex backup create|check|restore  backups (see README)
"""
from __future__ import annotations

import sys
from datetime import timedelta

import click
from flask import Flask
from flask.cli import FlaskGroup

from . import audit, inventory, lint, security, store
from .models import ApiToken, Integration, Job, User, db, utcnow

CLI = ("cli", "system")


def _backup_prompt(blob: bytes) -> str:
    from . import backup as bk
    return "Vault passphrase (as it was when the backup was made)" if bk.encryption(blob) == "vault" else "Passphrase"


def register(app: Flask) -> None:
    register_backup(app)
    register_plugin_tools(app)
    register_db(app)

    @app.cli.command("import")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--yes", is_flag=True, help="Don't ask before replacing the inventory.")
    @click.option("--site", default="", help="Replace only this site's networks and hosts (a labdex/<site>.yaml file).")
    def import_cmd(path, yes, site):
        """Replace the inventory with a YAML file (users and integrations stay).

        A file with a top-level `site:` (or --site) replaces only that site's networks and hosts."""
        text = open(path, encoding="utf-8").read()
        import yaml as _yaml
        try:
            peek = _yaml.safe_load(text)
        except _yaml.YAMLError:
            peek = None
        site = site or (peek.get("site") if isinstance(peek, dict) and isinstance(peek.get("site"), str) else "")
        if not yes:
            click.confirm(f"Replace the networks and hosts of site {site} with {path}?" if site else f"Replace the whole inventory with {path}?", abort=True)
        try:
            counts = inventory.import_yaml(text, commit=False, site=site or None)
        except store.ValidationError as exc:
            for e in exc.errors:
                click.echo(f"  {e['field']}: {e['message']}", err=True)
            raise SystemExit(f"Import failed with {len(exc.errors)} error(s); nothing changed.") from exc
        if site:
            audit.record("import", "inventory", path, summary=f"site {site}: imported {counts['networks']} networks, {counts['hosts']} hosts", actor=CLI)
            db.session.commit()
            click.echo(f"Site {site}: imported {counts['networks']} networks, {counts['hosts']} hosts.")
            return
        audit.record("import", "inventory", path, summary=f"imported {counts['networks']} networks, {counts['hosts']} hosts, {counts['aliases']} aliases", actor=CLI)
        db.session.commit()
        click.echo(f"Imported {counts['networks']} networks, {counts['hosts']} hosts, {counts['aliases']} aliases.")

    @app.cli.command("export")
    @click.option("-o", "--output", type=click.Path(dir_okay=False), help="File to write (default: stdout).")
    @click.option("--site", default="", help="Only this site's networks and hosts (the labdex/<site>.yaml file).")
    def export_cmd(output, site):
        """Write the inventory as YAML."""
        from . import sites as _sites
        if site and not _sites.exists(site):
            raise SystemExit(f"unknown site '{site}' (labdex sites lists them)")
        text = inventory.export_yaml(site=site or None)
        if output:
            with open(output, "w", encoding="utf-8") as f:
                f.write(text)
            click.echo(f"Wrote {output}", err=True)
        else:
            click.echo(text, nl=False)

    @app.cli.command("sites")
    def sites_cmd():
        """List the sites with how many networks, hosts and integrations each has."""
        from . import sites as _sites
        for s in _sites.all_sites():
            u = _sites.usage(s.code)
            click.echo(f"{s.code:<16} {s.name:<24} {u['networks']:>4} networks {u['hosts']:>5} hosts {u['integrations']:>3} integrations")

    @app.cli.command("plan")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--base", "bases", multiple=True, type=click.Path(exists=True, dir_okay=False),
                  help="Import this first (the file on the target branch; repeatable, in order). Without it: this labdex's inventory.")
    @click.option("--base-ref", default="", help="Take the base from git: the same path at this ref (origin/main). A file that's new there has no base.")
    @click.option("--site", default="", help="The file is this site's networks and hosts (default: its site: key).")
    @click.option("--format", "fmt", type=click.Choice(["text", "json", "markdown"]), default="text", show_default=True)
    @click.option("--detailed-exitcode", is_flag=True, help="Exit 2 when there are changes (0: none, 1: the file has errors).")
    def plan_cmd(path, bases, base_ref, site, fmt, detailed_exitcode):
        """What importing a file would change: inventory objects, DNS records, aliases, DHCP. Nothing is kept."""
        import json
        import subprocess
        from pathlib import Path

        from . import fileplan
        text = Path(path).read_text(encoding="utf-8")
        base_texts = [Path(b).read_text(encoding="utf-8") for b in bases]
        if base_ref:
            top = subprocess.run(["git", "-C", str(Path(path).resolve().parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
            if top.returncode != 0:
                raise click.ClickException(f"{path} isn't in a git repository")
            rel = Path(path).resolve().relative_to(Path(top.stdout.strip()))
            r = subprocess.run(["git", "-C", top.stdout.strip(), "show", f"{base_ref}:{rel.as_posix()}"], capture_output=True, text=True)
            if r.returncode == 0:
                base_texts.append(r.stdout)
        p = fileplan.plan(text, base_texts or None, site or None)
        if fmt == "json":
            click.echo(json.dumps(p, indent=2, default=str))
        elif fmt == "markdown":
            click.echo(fileplan.markdown(p, title=f"labdex plan: {path}"), nl=False)
        else:
            click.echo(fileplan.text(p))
        if not p["ok"]:
            sys.exit(1)
        if detailed_exitcode and not fileplan.empty(p):
            sys.exit(2)

    @app.cli.command("lint")
    @click.option("--warnings-as-errors", is_flag=True)
    def lint_cmd(warnings_as_errors):
        """Check conventions; exits 1 on errors."""
        issues = lint.run()
        n_accepted = len(lint.run_all()) - len(issues)
        for i in issues:
            click.echo(f"{i['severity']:<8} {i['kind']:<8} {i['ref']:<32} {i['message']}")
        s = lint.summary(issues)
        click.echo(f"\n{s['error']} error(s), {s['warning']} warning(s), {s['info']} note(s)"
                   + (f", {n_accepted} accepted" if n_accepted else ""))
        if s["error"] or (warnings_as_errors and s["warning"]):
            sys.exit(1)

    @app.cli.command("import-from")
    @click.argument("source", type=click.Choice(["csv", "netbox", "phpipam"]))
    @click.option("--zone", required=True, help="The zone everything comes in under (a code like DC_TC)")
    @click.option("--zone-map", "zone_map", multiple=True, metavar="NETWORK=ZONE", help="Another zone for one network (repeatable)")
    @click.option("--hosts", "hosts_file", type=click.Path(exists=True, dir_okay=False), help="csv: hosts file (name, ip, mac, network, …)")
    @click.option("--networks", "networks_file", type=click.Path(exists=True, dir_okay=False), help="csv: networks file (name, prefix, vlan, gateway, …)")
    @click.option("--url", help="netbox / phpipam: the address of the server")
    @click.option("--app-id", help="phpipam: the API application's id")
    @click.option("--username", help="phpipam: user name; the password is read from LABDEX_IMPORT_PASSWORD or asked for")
    @click.option("--no-verify-tls", is_flag=True, help="Don't check the server's certificate")
    @click.option("--apply", "do_apply", is_flag=True, help="Add them. Without it nothing is kept: a preview")
    def import_from_cmd(source, zone, zone_map, hosts_file, networks_file, url, app_id, username, no_verify_tls, do_apply):
        """Add networks and hosts from NetBox, phpIPAM or CSV files; what already exists is skipped.

        The NetBox token is read from LABDEX_IMPORT_TOKEN (never put on the command line)."""
        import os

        from . import importers
        data = {"source": source, "verify_tls": not no_verify_tls, "url": url, "app_id": app_id, "username": username,
                "token": os.environ.get("LABDEX_IMPORT_TOKEN", "")}
        if source == "netbox" and not data["token"]:
            data["token"] = click.prompt("NetBox API token", hide_input=True)
        if source == "phpipam":
            data["password"] = os.environ.get("LABDEX_IMPORT_PASSWORD") or click.prompt("phpIPAM password", hide_input=True)
        for key, path in (("hosts_text", hosts_file), ("networks_text", networks_file)):
            if path:
                with open(path, encoding="utf-8-sig") as f:
                    data[key] = f.read()
        pairs = [m.partition("=") for m in zone_map]
        if any(not k or not v for k, _, v in pairs):
            raise click.UsageError("--zone-map wants NETWORK=ZONE")
        try:
            out = importers.run(importers.build_plan(data), zone, {k: v for k, _, v in pairs}, apply=do_apply)
        except store.ValidationError as exc:
            raise click.ClickException("; ".join(f"{e['field']}: {e['message']}" for e in exc.errors)) from None
        for kind in ("networks", "hosts"):
            for n in out["created"][kind]:
                click.echo(f"{'added' if do_apply else 'would add':<10} {kind[:-1]:<8} {n}")
        for sk in out["skipped"]:
            click.echo(f"{'skipped':<10} {sk['kind']:<8} {sk['name']}: {sk['why']}")
        for f in out["failed"]:
            click.echo(f"{'FAILED':<10} {f['kind']:<8} {f['name']}: {'; '.join(f['errors'])}")
        for w in out["warnings"]:
            click.echo(f"note: {w}", err=True)
        click.echo(f"\n{len(out['created']['networks'])} network(s), {len(out['created']['hosts'])} host(s) "
                   f"{'added' if do_apply else 'to add (preview: run again with --apply)'}; {len(out['skipped'])} skipped, {len(out['failed'])} failed")
        if do_apply and (out["created"]["networks"] or out["created"]["hosts"]):
            audit.record("import", "inventory", source, None, {"networks": len(out["created"]["networks"]), "hosts": len(out["created"]["hosts"])},
                         summary=f"added from {source}")
            db.session.commit()

    @app.cli.command("changeset")
    @click.argument("file", type=click.Path(exists=True, dir_okay=False))
    @click.option("--name", help="Name for the history entries (default: the file name)")
    @click.option("--apply", "do_apply", is_flag=True, help="Save the changes. Without it nothing is kept: a preview")
    def changeset_cmd(file, name, do_apply):
        """Preview or apply a YAML file of network, host and alias changes as one unit: all or nothing.

        Exits 1 when any change is refused. See docs/guide/change-sets.md for the format."""
        import os

        from . import changesets
        try:
            with open(file, encoding="utf-8") as f:
                patch = changesets.parse(f.read())
            rep = changesets.run(patch, name or os.path.basename(file), None, apply=do_apply)
        except changesets.PatchError as exc:
            raise click.ClickException(str(exc)) from None
        for o in rep["operations"]:
            click.echo(f"{o['action'] or o['op']:<8} {o['type']:<8} {o['name']}" + (f"  ({', '.join(o['fields'])})" if o["fields"] else ""))
            for e in o["errors"]:
                click.echo(f"    ! {e}")
        if rep["ok"]:
            for i in rep["lint"]["new"]:
                click.echo(f"new lint  {i['severity']:<8} {i['message']}")
            for i in rep["lint"]["resolved"]:
                click.echo(f"resolved  {i['message']}")
            click.echo(f"aliases +{len(rep['aliases']['added'])} -{len(rep['aliases']['removed'])} ~{len(rep['aliases']['changed'])}; "
                       f"DNS +{len(rep['dns']['added'])} -{len(rep['dns']['removed'])}")
        if rep["applied"]:
            click.echo("applied")
        elif rep["ok"]:
            click.echo("preview only: nothing was saved (run again with --apply)")
        else:
            click.echo("nothing was saved", err=True)
            sys.exit(1)

    @app.cli.command("openapi")
    @click.option("-o", "--output", type=click.Path(dir_okay=False), help="Write to a file instead of the terminal")
    def openapi_cmd(output):
        """The OpenAPI 3 description of the REST API, as JSON."""
        import json

        from . import openapi
        text = json.dumps(openapi.build(app), indent=2, sort_keys=False) + "\n"
        if output:
            with open(output, "w", encoding="utf-8") as f:
                f.write(text)
            click.echo(f"Wrote {output}", err=True)
        else:
            click.echo(text, nl=False)

    @app.cli.command("diff")
    @click.option("--since", default="7d", show_default=True, help="24h, 7d, 2w or a date")
    @click.option("--until", default=None, help="Same forms; default: now")
    @click.option("--fields", is_flag=True, help="Show before and after of every field")
    def diff_cmd(since, until, fields):
        """What changed in the inventory between two points in time."""
        try:
            start = audit.parse_since(since)
            end = audit.parse_since(until) if until else None
        except ValueError as e:
            raise click.UsageError(f"{e}: use 24h, 7d, 2w or a date like 2026-10-01") from None
        rows = audit.changes_since(start, end, only_visible=False)
        sign = {"created": "+", "deleted": "-", "updated": "~"}
        for r in rows:
            extra = f"  ({', '.join(r['fields'])})" if r["fields"] and not fields else ""
            click.echo(f"{sign[r['change']]} {r['object_type']:<10} {r['object_name']}{extra}")
            if fields:
                for d in r["diff"]:
                    click.echo(f"    {d['path']}: {d['before']!r} -> {d['after']!r}")
        click.echo(f"\n{len(rows)} object(s) changed since {start:%Y-%m-%d %H:%M} UTC", err=True)

    # ------------------------------------------------------------------ users
    @app.cli.group("user")
    def user_group():
        """Manage users."""

    @user_group.command("create")
    @click.argument("username")
    @click.option("--admin", is_flag=True)
    @click.password_option()
    def user_create(username, admin, password):
        problem = security.password_problem(password, username)
        if problem:
            raise SystemExit(f"password refused: {problem}")
        if db.session.scalar(db.select(User).where(User.username == username.lower())):
            raise SystemExit("user exists")
        db.session.add(User(username=username.lower(), display_name=username, is_admin=admin,
                            password_hash=security.hash_password(password)))
        audit.record("create", "user", username.lower(), None, {"username": username.lower(), "is_admin": admin}, actor=CLI)
        db.session.commit()
        click.echo(f"Created {'admin ' if admin else ''}{username.lower()}.")

    @user_group.command("password")
    @click.argument("username")
    @click.password_option()
    def user_password(username, password):
        user = db.session.scalar(db.select(User).where(User.username == username.lower()))
        if user is None:
            raise SystemExit("no such user")
        problem = security.password_problem(password, username)
        if problem:
            raise SystemExit(f"password refused: {problem}")
        user.password_hash = security.hash_password(password)
        from . import auth
        auth.end_sessions(user)
        audit.record("update", "user", user.username, summary="password set on the command line", actor=CLI)
        db.session.commit()
        click.echo("Password updated; existing sessions are signed out.")

    @user_group.command("reset-mfa")
    @click.argument("username")
    def user_reset_mfa(username):
        """Turn off a user's two-factor sign-in (a lost phone, no recovery codes left)."""
        user = db.session.scalar(db.select(User).where(User.username == username.lower()))
        if user is None:
            raise SystemExit("no such user")
        user.mfa = None
        from . import auth
        auth.end_sessions(user)
        audit.record("update", "user", user.username, summary="two-factor sign-in reset on the command line", actor=CLI)
        db.session.commit()
        click.echo("Two-factor sign-in is off for this user; administrators set it up again at their next sign-in.")

    @app.cli.group("token")
    def token_group():
        """Manage API tokens."""

    @token_group.command("create")
    @click.argument("username")
    @click.argument("name")
    @click.option("--read-only", is_flag=True)
    @click.option("--days", type=int, default=0, help="Expire after N days (0 = never).")
    def token_create(username, name, read_only, days):
        user = db.session.scalar(db.select(User).where(User.username == username.lower()))
        if user is None:
            raise SystemExit("no such user")
        full, prefix, hashed = security.new_token()
        db.session.add(ApiToken(user=user, name=name, prefix=prefix, token_hash=hashed, read_only=read_only,
                                expires_at=utcnow() + timedelta(days=days) if days else None))
        audit.record("create", "token", f"{user.username}/{name}", summary="API token created on the command line", actor=CLI)
        db.session.commit()
        click.echo(full)

    # ---------------------------------------------------------------- plugins
    @app.cli.command("plugins")
    def plugins_cmd():
        """List plugins and configured integrations."""
        reg = app.extensions["labdex"]["registry"]
        for s in sorted(reg.specs.values(), key=lambda s: s.id):
            click.echo(f"{s.id:<16} {s.kind:<12} {'builtin' if s.builtin else 'local':<8} {s.error or s.name}")
        for e in reg.errors:
            click.echo(f"ERROR {e['path']}: {e['error']}")
        click.echo("")
        for i in db.session.scalars(db.select(Integration).order_by(Integration.name)):
            click.echo(f"{i.name:<24} {i.plugin_id:<16} {'enabled' if i.enabled else 'disabled'}")

    @app.cli.command("action")
    @click.argument("name")
    @click.argument("action")
    @click.option("--apply", "do_apply", is_flag=True, help="Apply the plan right away.")
    def action_cmd(name, action, do_apply):
        """Run an integration action and wait for it."""
        from .plugins import jobs
        integ = db.session.scalar(db.select(Integration).where(Integration.name == name))
        if integ is None:
            raise SystemExit(f"no integration '{name}'")
        app.config["LABDEX_JOBS_SYNC"] = True
        job = jobs.start(integ, action, created_by="cli")
        db.session.expire_all()
        job = db.session.get(Job, job.id)
        if job.status == "planned":
            for c in job.plan or []:
                click.echo(f"  {c['op']:<7} {c['kind']:<8} {c['name']}  {c.get('summary', '')}")
            if do_apply:
                jobs.apply(job, "cli")
                db.session.expire_all()
                job = db.session.get(Job, job.id)
        click.echo((job.log or "").rstrip())
        click.echo(f"job #{job.id}: {job.status}")
        if job.status == "failed":
            sys.exit(1)


    @app.cli.command("worker")
    @click.option("--slots", default=2, show_default=True, help="Jobs run at the same time.")
    def worker_cmd(slots):
        """Run queued jobs and the scheduler. Set LABDEX_WORKER=external on the web server so it leaves them to this process."""
        from .plugins import jobs
        if app.config.get("LABDEX_WORKER") != "external":
            click.echo("note: LABDEX_WORKER isn't 'external' here; the web server may pick up jobs as well", err=True)
        click.echo(f"labdex worker {jobs.worker_id()}: {slots} slot(s), scheduler {'on' if app.config.get('LABDEX_SCHEDULER') else 'off'}")
        jobs.run_worker(app, slots=slots)


def register_plugin_tools(app: Flask) -> None:
    from pathlib import Path

    @app.cli.group("plugin")
    def plugin_group():
        """Sign and pack plugins (for authors and the marketplace)."""

    @plugin_group.command("keygen")
    @click.argument("private_key", type=click.Path(dir_okay=False))
    def plugin_keygen(private_key):
        """Create an Ed25519 signing key. Keep the private file secret; share the public key."""
        import os
        from .plugins.trust import keygen
        if Path(private_key).exists():
            raise SystemExit(f"{private_key} exists; not overwriting")
        pem, pub = keygen()
        fd = os.open(private_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        Path(private_key + ".pub").write_text(pub)
        click.echo(f"Private key: {private_key} (keep it secret)\nPublic key:  {private_key}.pub\n\n{pub}")

    @plugin_group.command("repo")
    @click.argument("source", type=click.Path(file_okay=False, exists=True))
    @click.argument("output", type=click.Path(file_okay=False))
    @click.option("--key", "key_path", type=click.Path(dir_okay=False, exists=True), required=True)
    @click.option("--name", required=True, help="The repository's name, shown when people add it.")
    @click.option("--description", default="")
    def plugin_repo(source, output, key_path, name, description):
        """Build a signed repository: sign each plugin folder in SOURCE, zip it into OUTPUT
        and write OUTPUT/index.json. Publish OUTPUT on any web server."""
        from .plugins.installer import InstallError, build_repository
        try:
            doc = build_repository(Path(source), Path(output), Path(key_path).read_bytes(), name, description)
        except (InstallError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        for p in doc["plugins"]:
            click.echo(f"  {p['id']:<20} {p['version']:<8} {p['url']}")
        click.echo(f"Signed index for '{name}' with key {doc['key_id']}: {Path(output) / 'index.json'}")

    @plugin_group.command("build-index")
    @click.argument("sources", type=click.Path(dir_okay=False, exists=True))
    @click.argument("output", type=click.Path(file_okay=False))
    @click.option("--key", "key_path", type=click.Path(dir_okay=False, exists=True), required=True)
    @click.option("--token", envvar="GITHUB_TOKEN", default="", help="A GitHub token (more API calls per hour); or set GITHUB_TOKEN.")
    def plugin_build_index(sources, output, key_path, token):
        """Build a signed Marketplace index from SOURCES (a YAML list of plugin git repositories
        and other indexes): every signed release becomes a version. Writes OUTPUT/index.json."""
        import yaml
        from .plugins.installer import InstallError, build_index_from_sources
        try:
            doc = build_index_from_sources(yaml.safe_load(Path(sources).read_text()) or {}, Path(output), Path(key_path).read_bytes(), token=token)
        except (InstallError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        for p in doc["plugins"]:
            click.echo(f"  {p['id']:<20} {p['version']:<8} {len(p.get('versions') or [])} version(s)")
        for msg in doc["problems"]:
            click.echo(f"  ! {msg}", err=True)
        click.echo(f"Signed index '{doc['name']}' with key {doc['key_id']}: {Path(output) / 'index.json'}")
        if doc["problems"] and not doc["plugins"]:
            raise SystemExit(1)

    @plugin_group.command("yank")
    @click.argument("output", type=click.Path(file_okay=False, exists=True))
    @click.argument("plugin_id")
    @click.argument("version")
    @click.option("--key", "key_path", type=click.Path(dir_okay=False, exists=True), required=True)
    @click.option("--reason", default="", help="Why it's withdrawn, shown to people who have it. Leave out to un-withdraw.")
    def plugin_yank(output, plugin_id, version, key_path, reason):
        """Withdraw one version in a repository built with `plugin repo` (it stays downloadable;
        installs warn, updates skip it) and re-sign OUTPUT/index.json."""
        from .plugins.installer import InstallError, yank
        try:
            yank(Path(output), Path(key_path).read_bytes(), plugin_id, version, reason)
        except (InstallError, ValueError, OSError) as exc:
            raise SystemExit(str(exc)) from exc
        click.echo(f"{plugin_id} {version}: {'withdrawn: ' + reason if reason else 'offered again'}")

    @plugin_group.command("fetch-repo")
    @click.argument("url")
    @click.argument("output", type=click.Path(file_okay=False))
    @click.option("--key", "key_path", type=click.Path(dir_okay=False, exists=True), required=True,
                  help="Your private key: the published index must be signed with it.")
    def plugin_fetch_repo(url, output, key_path):
        """Download a published repository (index and every archive it lists) into OUTPUT, so the
        next `plugin repo` keeps its older versions. Checks the signature and every checksum."""
        import hashlib
        from urllib.parse import urljoin
        import requests
        from cryptography.hazmat.primitives import serialization
        from .plugins.installer import versions_of
        from .plugins.trust import key_id, load_public, verify_index
        mine = key_id(serialization.load_pem_private_key(Path(key_path).read_bytes(), password=None).public_key())
        try:
            r = requests.get(url, timeout=30)
        except requests.RequestException as exc:
            raise SystemExit(f"{url}: {exc}") from exc
        if r.status_code == 404:
            click.echo("Nothing published yet.")
            return
        r.raise_for_status()
        doc = r.json()
        pub = load_public(str(doc.get("public_key", "")))
        verify_index(doc, pub)
        if key_id(pub) != mine:
            raise SystemExit(f"the published index is signed with {key_id(pub)}, not your key {mine}")
        out = Path(output)
        out.mkdir(parents=True, exist_ok=True)
        n = 0
        for p in doc.get("plugins") or []:
            for v in versions_of(p):
                if not v["url"] or "/" in v["url"] or (out / v["url"]).is_file():
                    continue
                z = requests.get(urljoin(url, v["url"]), timeout=60)
                if z.status_code != 200 or hashlib.sha256(z.content).hexdigest() != v["sha256"]:
                    click.echo(f"  skipped {v['url']} (missing or checksum differs)")
                    continue
                (out / v["url"]).write_bytes(z.content)
                n += 1
        (out / "index.json").write_text(r.text)
        click.echo(f"Fetched the index and {n} archive(s) into {out}")

    @plugin_group.command("sign")
    @click.argument("directory", type=click.Path(file_okay=False, exists=True))
    @click.option("--key", "key_path", type=click.Path(dir_okay=False, exists=True), required=True)
    @click.option("--signer", required=True, help="Your name, shown to people installing it.")
    def plugin_sign(directory, key_path, signer):
        """Write SIGNATURE.json covering every file in the plugin folder."""
        from .plugins.trust import sign
        doc = sign(Path(directory), Path(key_path).read_bytes(), signer)
        click.echo(f"Signed {doc['id']} {doc['version']}: {len(doc['files'])} files, key {doc['key_id']}")

    @plugin_group.command("prune")
    @click.argument("directory", type=click.Path(file_okay=False, exists=True))
    def plugin_prune(directory):
        """Delete from DIRECTORY (a copy made for a release) what its .releaseignore lists,
        plus the repository's own files (.git, .github, .gitignore …). Run it before `sign`."""
        from .plugins.installer import prune_release
        for rel in prune_release(Path(directory)):
            click.echo(f"  left out {rel}")

    @plugin_group.command("pack")
    @click.argument("directory", type=click.Path(file_okay=False, exists=True))
    @click.option("-o", "--output", type=click.Path(dir_okay=False), required=True)
    def plugin_pack(directory, output):
        """Zip a plugin folder for upload or a marketplace (prints the sha256 for the index)."""
        import hashlib
        import zipfile
        root = Path(directory)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(root.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    zf.write(p, Path(root.name) / p.relative_to(root))
        click.echo(f"{output}  sha256 {hashlib.sha256(Path(output).read_bytes()).hexdigest()}")


def register_backup(app: Flask) -> None:
    from . import backup as bk

    @app.cli.group("backup")
    def backup_group():
        """Create, check and restore backups."""

    @backup_group.command("create")
    @click.option("-o", "--output", type=click.Path(dir_okay=False), required=True)
    @click.option("--passphrase", envvar="LABDEX_BACKUP_PASSPHRASE", default="",
                  help="Or set LABDEX_BACKUP_PASSPHRASE. Without one the backup is encrypted to the vault.")
    @click.option("--unencrypted", is_flag=True, help="Without a passphrase or a vault: write it unencrypted.")
    def backup_create(output, passphrase, unencrypted):
        try:
            name, data, manifest = bk.create(app.config["LABDEX_VERSION"], passphrase, unencrypted=unencrypted)
        except bk.BackupError as exc:
            raise SystemExit(str(exc)) from exc
        with open(output, "wb") as f:
            f.write(data)
        how = {"passphrase": ", encrypted with the passphrase", "vault": ", encrypted: the vault passphrase opens it"}
        click.echo(f"Wrote {output} ({len(data)} bytes{how.get(manifest['encryption'], ', NOT encrypted')}).")

    @backup_group.command("check")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--passphrase", envvar="LABDEX_BACKUP_PASSPHRASE", default="")
    def backup_check(path, passphrase):
        import json
        try:
            blob = open(path, "rb").read()
            files = bk.open_archive(blob, passphrase or (click.prompt(_backup_prompt(blob), hide_input=True) if bk.is_encrypted(blob) else ""))
        except bk.BackupError as exc:
            raise SystemExit(f"Not OK: {exc}") from exc
        m = json.loads(files["manifest.json"])
        click.echo(f"OK: labdex {m['labdex']}, made {m['created']} on {m['host']}: {', '.join(sorted(files))}")

    @backup_group.command("restore")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--passphrase", envvar="LABDEX_BACKUP_PASSPHRASE", default="")
    @click.option("--inventory-only", is_flag=True, help="Only replace the inventory (keeps users, integrations, history).")
    @click.option("--yes", is_flag=True)
    def backup_restore(path, passphrase, inventory_only, yes):
        """Restore a backup. A full restore replaces the database file: stop the server first."""
        from pathlib import Path
        blob = open(path, "rb").read()
        if bk.is_encrypted(blob) and not passphrase:
            passphrase = click.prompt(_backup_prompt(blob), hide_input=True)
        try:
            files = bk.open_archive(blob, passphrase)
        except bk.BackupError as exc:
            raise SystemExit(str(exc)) from exc
        if inventory_only or not ({"labdex.db", "database.json"} & set(files)):
            if not yes:
                click.confirm("Replace the inventory with the one in this backup?", abort=True)
            counts = inventory.import_yaml(files["inventory.yaml"].decode(), commit=False)
            audit.record("import", "inventory", Path(path).name, summary=f"restored from backup: {counts['hosts']} hosts", actor=CLI)
            db.session.commit()
            click.echo("Inventory restored.")
            return
        url = app.config["SQLALCHEMY_DATABASE_URI"]
        if not url.startswith("sqlite:///") or "labdex.db" not in files:
            # PostgreSQL (or a backup made on PostgreSQL): load the portable dump into this database
            if not yes:
                click.confirm(f"Stop labdex first. Replace everything in {db.engine.url.render_as_string(hide_password=True)} "
                              "with the database from this backup?", abort=True)
            import json as _json
            from . import dbdump
            try:
                with db.engine.begin() as conn:
                    counts = dbdump.load(conn, _json.loads(files["database.json"]))
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            click.echo(f"Database restored: {counts.get('host', 0)} hosts, {sum(counts.values())} rows.")
            click.echo("Secrets need the same secret.key as when the backup was made.")
            return
        target = Path(url[len("sqlite:///"):])
        if not yes:
            click.confirm(f"Stop labdex first. Replace {target} with the database from this backup?", abort=True)
        db.session.remove()
        db.engine.dispose()
        if target.exists():
            target.rename(target.with_suffix(".db.before-restore"))
        for ext in ("-wal", "-shm"):
            Path(str(target) + ext).unlink(missing_ok=True)
        target.write_bytes(files["labdex.db"])
        target.chmod(0o600)
        click.echo(f"Database restored ({target}; the old one is {target.with_suffix('.db.before-restore').name}).")
        click.echo("Secrets need the same secret.key as when the backup was made.")


def main():
    from . import create_app

    FlaskGroup(create_app=create_app)()


def register_db(app: Flask) -> None:
    @app.cli.group("db")
    def db_group():
        """Schema migrations (Alembic). The server runs 'upgrade' by itself at start-up."""

    @db_group.command("current")
    def db_current():
        """Show the schema revision of the database and the newest one."""
        from . import schema
        from .models import db
        with db.engine.connect() as conn:
            click.echo(f"database: {schema.current(conn) or 'none'}   newest: {schema.head()}   ({db.engine.url.get_backend_name()})")

    @db_group.command("upgrade")
    def db_upgrade():
        """Migrate the database to the newest schema."""
        from . import schema
        for line in schema.upgrade() or ["already up to date"]:
            click.echo(line)

    @db_group.command("copy")
    @click.option("--to", "target", required=True, help="Database URL to copy into, e.g. postgresql://labdex:pw@db/labdex")
    @click.option("--yes", is_flag=True)
    def db_copy(target, yes):
        """Copy this database into another one (SQLite → PostgreSQL or back). The target is migrated first, then emptied."""
        from sqlalchemy import create_engine
        from . import dbdump, schema
        from .models import db
        if target.startswith(("postgres://", "postgresql://")):
            target = "postgresql+psycopg://" + target.split("://", 1)[1]
        dst = create_engine(target)
        if not yes:
            click.confirm(f"Replace everything in {dst.url.render_as_string(hide_password=True)}?", abort=True)
        with db.engine.connect() as conn:
            if schema.current(conn) != schema.head():
                raise SystemExit("migrate this database first: flask --app labdex db upgrade")
            data = dbdump.dump(conn)
        from alembic import command
        with dst.begin() as conn:
            command.upgrade(schema.config(conn), "head")
        with dst.begin() as conn:
            counts = dbdump.load(conn, data)
        dst.dispose()
        click.echo(f"Copied {sum(counts.values())} rows ({counts.get('host', 0)} hosts). Point LABDEX_DB at the new database and restart.")

    @db_group.command("revision")
    @click.option("-m", "--message", required=True)
    def db_revision(message):
        """(Developers) write a new migration from the difference between models and database."""
        from alembic import command
        from . import schema
        from .models import db
        with db.engine.begin() as conn:
            command.revision(schema.config(conn), message=message, autogenerate=True)
