"""OpenTofu stacks of an infrastructure repository, run as they are.

`tofu plan -out` is the plan: each resource change becomes a labdex Change with its before and
after (values OpenTofu marks sensitive are hidden). The plan file is kept in labdex's data folder
and the apply runs exactly that file, so what was reviewed is what gets applied. State stays in
the backend the stack's code names; labdex keeps none of it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from labdex.ansiblevault import masker
from labdex.plugins import confine
from labdex.plugins.base import Change, Plugin as Base, PluginError

ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# variables that would change which binary or config tofu loads: never from the settings
BLOCKED_ENV = {"PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH", "TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR", "TF_DATA_DIR"}
SENSITIVE = "(sensitive)"


def parse_env(text: str, what: str) -> dict:
    out = {}
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not ENV_KEY.match(key):
            raise PluginError(f"{what}, line {n}: write KEY=value")
        if key in BLOCKED_ENV:
            raise PluginError(f"{what}, line {n}: {key} can't be set here")
        out[key] = value.strip()
    return out


def hide_sensitive(value, mask):
    """Replace what OpenTofu's *_sensitive structure marks (true, or nested lists/maps of it)."""
    if mask is True:
        return SENSITIVE if value is not None else None
    if isinstance(value, dict) and isinstance(mask, dict):
        return {k: hide_sensitive(v, mask.get(k)) for k, v in value.items()}
    if isinstance(value, list) and isinstance(mask, list):
        return [hide_sensitive(v, mask[i] if i < len(mask) else None) for i, v in enumerate(value)]
    return value


def changes_from_plan(stack: str, plan: dict) -> list[dict]:
    """labdex Change dicts for the resource changes of `tofu show -json <plan>`."""
    out = []
    for rc in plan.get("resource_changes") or []:
        ch = rc.get("change") or {}
        actions = ch.get("actions") or []
        if actions in (["no-op"], ["read"]):
            continue
        if actions == ["create"]:
            op, what = "create", "created"
        elif actions == ["update"]:
            op, what = "update", "changed"
        elif actions == ["delete"]:
            op, what = "delete", "destroyed"
        elif sorted(actions) == ["create", "delete"]:
            op, what = "update", "replaced (destroyed and created again)"
        else:
            op, what = "other", "/".join(actions)
        addr = rc.get("address") or rc.get("name") or "?"
        before = hide_sensitive(ch.get("before"), ch.get("before_sensitive"))
        after = hide_sensitive(ch.get("after"), ch.get("after_sensitive"))
        if ch.get("after_unknown") and isinstance(after, dict):
            after = {**after, **{k: "(known after apply)" for k, v in ch["after_unknown"].items() if v is True and after.get(k) is None}}
        out.append({"op": op, "kind": rc.get("type") or "resource", "name": f"{stack}: {addr}",
                    "summary": f"{addr} {what}", "before": before, "after": after,
                    "data": {"stack": stack, "address": addr, "actions": actions}})
    return out


class Plugin(Base):
    # ---------------------------------------------------------------- source
    @property
    def home(self) -> Path:
        """This integration's own folder in labdex's data folder: checkout, plans, provider cache.
        One per integration, so two environments never share a checkout or a plan file."""
        return Path(self.ctx.data_dir) / "opentofu" / re.sub(r"[^A-Za-z0-9_.-]+", "_", self.ctx.name)

    @property
    def source_dir(self) -> Path:
        s = self.settings
        if (s.get("source") or "git") == "git":
            return Path(s.get("path") or (self.home / "src"))
        if not s.get("path"):
            raise PluginError("set the repository folder")
        return Path(s["path"])

    def _require_source(self) -> Path:
        d = self.source_dir
        if not d.is_dir():
            raise PluginError(f"{d} doesn't exist; " + ("run 'Pull repository' first" if (self.settings.get("source") or "git") == "git" else "mount it into the container"))
        return d.resolve()

    def _commit(self, src: Path) -> str:
        if not (src / ".git").exists() or shutil.which("git") is None:
            return ""
        p = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True)
        return p.stdout.strip() if p.returncode == 0 else ""

    def run_pull(self, params):
        s = self.settings
        if (s.get("source") or "git") != "git":
            raise PluginError("the source is a folder; nothing to pull")
        if not s.get("repo_url"):
            raise PluginError("set the git repository")
        git = shutil.which("git")
        if git is None:
            raise PluginError("git isn't installed")
        dest = self.source_dir
        branch = s.get("branch") or "main"
        with tempfile.TemporaryDirectory(prefix="labdex-git-") as tmp:
            env = {**os.environ, "HOME": tmp, "GIT_TERMINAL_PROMPT": "0"}
            if s.get("deploy_key"):
                key = Path(tmp) / "key"
                fd = os.open(key, os.O_WRONLY | os.O_CREAT, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(s["deploy_key"].strip() + "\n")
                kh = Path(tmp) / "known_hosts"
                if (s.get("git_known_hosts") or "").strip():
                    kh.write_text(s["git_known_hosts"].strip() + "\n")
                    strict = "yes"
                else:
                    self.log("no git server host keys set: accepting the key the server shows (set 'Git server host keys')")
                    strict = "accept-new"
                env["GIT_SSH_COMMAND"] = f"ssh -i {key} -o IdentitiesOnly=yes -o StrictHostKeyChecking={strict} -o UserKnownHostsFile={kh}"
            if (dest / ".git").is_dir():
                cmds = [[git, "-C", str(dest), "fetch", "--depth", "1", "origin", branch],
                        [git, "-C", str(dest), "reset", "--hard", "FETCH_HEAD"]]
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                cmds = [[git, "clone", "--depth", "1", "--branch", branch, s["repo_url"], str(dest)]]
            for cmd in cmds:
                self.log("$ " + " ".join(cmd[1:]))
                p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
                for line in (p.stdout + p.stderr).splitlines():
                    self.log(line)
                if p.returncode:
                    raise PluginError(f"git failed ({p.returncode})")
        return {"message": f"{s['repo_url']} @ {branch} {self._commit(dest)[:10]}"}

    # ------------------------------------------------------------------ tofu
    def _tofu(self) -> str:
        want = (self.settings.get("tofu_path") or "tofu").strip()
        exe = shutil.which(want)
        if exe is None:
            raise PluginError("tofu isn't installed in this labdex instance (build the image with TOFU=1)")
        exe = str(Path(exe).resolve())
        # the setting names where tofu is, never another program: a binary called tofu (or
        # tofu-<version>), not inside the repository or labdex's data folder, which a run can change
        name = Path(exe).name
        data = Path(self.ctx.data_dir).resolve()
        if not (name == "tofu" or name.startswith("tofu-")) or Path(exe).is_relative_to(data) or any(
                Path(exe).is_relative_to(Path(p).resolve()) for p in (self.settings.get("path"),) if p):
            raise PluginError(f"tofu command: {want} isn't an OpenTofu binary outside the repository and labdex's data folder")
        return exe

    def _stacks(self, src: Path, only: str = "") -> list[str]:
        stacks = [str(x).strip().strip("/") for x in (self.settings.get("stacks") or []) if str(x).strip()]
        if not stacks:
            raise PluginError("name at least one stack folder")
        for st in stacks:
            p = (src / st).resolve()
            if not p.is_relative_to(src):
                raise PluginError(f"stack {st} is outside the repository")
            if not p.is_dir():
                raise PluginError(f"stack {st} not found in the repository")
        if only:
            only = only.strip().strip("/")
            if only not in stacks:
                raise PluginError(f"{only} isn't one of this integration's stacks")
            return [only]
        return stacks

    def _plan_file(self, stack: str) -> Path:
        d = self.home / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return d / (re.sub(r"[^A-Za-z0-9_.-]+", "_", stack) + ".tfplan")

    def _env(self, tmp: Path) -> tuple[dict, callable]:
        s = self.settings
        plain = parse_env(s.get("environment") or "", "Environment")
        secret = parse_env(s.get("secret_environment") or "", "Secret environment")
        # a clean start: nothing of labdex's own environment but the basics (confine.ENV_KEEP)
        env = {k: v for k, v in confine.environment().items() if not k.startswith("ANSIBLE_")}
        env.update({"HOME": str(tmp), "TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "NO_COLOR": "1",
                    "TF_PLUGIN_CACHE_DIR": str(self.home / "plugin-cache")})
        Path(env["TF_PLUGIN_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
        env.update(plain)
        env.update(secret)
        hidden = set(secret.values())
        if s.get("sops_age_key"):
            agef = tmp / "sops-age.txt"
            fd = os.open(agef, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(s["sops_age_key"].strip() + "\n")
            env["SOPS_AGE_KEY_FILE"] = str(agef)
            hidden.add(s["sops_age_key"].strip())
        return env, masker(hidden)

    def _run(self, args: list[str], cwd: Path, env: dict, mask, ok=(0,), quiet=False) -> subprocess.CompletedProcess:
        self.log(f"$ tofu {' '.join(args)}  ({cwd.name})")
        # providers, external data sources and the stack's code run here: confined to the
        # repository, this integration's folder and the run's temporary folder (confine.py)
        src = self._require_source()
        self.home.mkdir(parents=True, exist_ok=True)
        cmd = confine.command([self._tofu(), *args], write=[src, self.home, env["HOME"]], log=self.log)
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=3600)
        if not quiet or p.returncode not in ok:
            for line in (p.stdout + p.stderr).splitlines():
                self.log(mask(line))
        if p.returncode not in ok:
            raise PluginError(f"tofu {args[0]} failed in {cwd.name} ({p.returncode})")
        return p

    def _init(self, stack_dir: Path, env: dict, mask) -> None:
        # the committed lock file pins the providers: tofu refuses to change it here
        args = ["init", "-input=false", "-no-color"]
        if (stack_dir / ".terraform.lock.hcl").is_file():
            args.append("-lockfile=readonly")
        self._run(args, stack_dir, env, mask)

    # --------------------------------------------------------------- actions
    def test(self):
        exe = self._tofu()
        v = subprocess.run([exe, "version"], capture_output=True, text=True).stdout.splitlines()
        src = self._require_source()
        stacks = self._stacks(src)
        parse_env(self.settings.get("environment") or "", "Environment")
        parse_env(self.settings.get("secret_environment") or "", "Secret environment")
        return f"OK: {(v or ['tofu'])[0]}, {len(stacks)} stack(s) in {src}"

    def plan_plan(self, params):
        if (self.settings.get("source") or "git") == "git":
            self.run_pull({})
        src = self._require_source()
        commit = self._commit(src)
        out = []
        with tempfile.TemporaryDirectory(prefix="labdex-tofu-") as tmp:
            env, mask = self._env(Path(tmp))
            for stack in self._stacks(src, params.get("stack") or ""):
                d = src / stack
                pf = self._plan_file(stack)
                self._init(d, env, mask)
                p = self._run(["plan", "-input=false", "-no-color", "-lock-timeout=60s", "-detailed-exitcode", f"-out={pf}"],
                              d, env, mask, ok=(0, 2))
                if p.returncode == 0:
                    self.log(f"{stack}: no changes")
                    pf.unlink(missing_ok=True)
                    continue
                os.chmod(pf, 0o600)  # a plan file can hold secrets
                shown = self._run(["show", "-json", "-no-color", str(pf)], d, env, mask, quiet=True)
                try:
                    plan = json.loads(shown.stdout)
                except ValueError as exc:
                    raise PluginError(f"{stack}: tofu show -json gave no JSON") from exc
                found = changes_from_plan(stack, plan)
                digest = hashlib.sha256(pf.read_bytes()).hexdigest()
                for c in found:
                    c["data"].update({"plan_file": pf.name, "sha256": digest, "commit": commit, "count": len(found)})
                out += [Change(**c) for c in found]
                if not found:  # outputs only, say
                    out.append(Change("other", "outputs", f"{stack}: outputs", "only outputs change", None, None,
                                      {"stack": stack, "plan_file": pf.name, "sha256": digest, "commit": commit, "count": 1, "actions": []}))
        return out

    def apply_plan(self, changes, params):
        src = self._require_source()
        by_stack: dict[str, list] = {}
        for c in changes:
            by_stack.setdefault(c.data["stack"], []).append(c)
        destroys = [c.name for c in changes if "delete" in (c.data.get("actions") or [])]
        if destroys and not self.settings.get("allow_destroy"):
            raise PluginError("the plan destroys or replaces " + ", ".join(destroys[:5])
                              + ("…" if len(destroys) > 5 else "") + "; turn on 'Allow plans that destroy or replace' to apply it")
        now = self._commit(src)
        applied = []
        with tempfile.TemporaryDirectory(prefix="labdex-tofu-") as tmp:
            env, mask = self._env(Path(tmp))
            for stack, cs in by_stack.items():
                d = cs[0].data
                if len(cs) != d["count"]:
                    raise PluginError(f"{stack}: a tofu plan applies whole; untick nothing in it, or change the code")
                if d.get("commit") and now != d["commit"]:
                    raise PluginError(f"the repository moved from {d['commit'][:10]} to {now[:10] or '?'} since the plan; plan again")
                pf = self._plan_file(stack)
                if pf.name != d["plan_file"] or not pf.is_file() or hashlib.sha256(pf.read_bytes()).hexdigest() != d["sha256"]:
                    raise PluginError(f"{stack}: the saved plan is gone or changed since the review; plan again")
                self._init(src / stack, env, mask)
                self._run(["apply", "-input=false", "-no-color", "-lock-timeout=60s", str(pf)], src / stack, env, mask)
                pf.unlink(missing_ok=True)
                applied.append(stack)
        return {"stacks": applied, "changes": len(changes)}
