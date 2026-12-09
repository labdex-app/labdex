"""The agent: enrol once, then keep one outgoing WebSocket link to the hub and run the jobs it sends.

Hosts need no inbound port. The link loop is modelled on floorbit-agent's (bitsandbricks-ch/floorbit-agent,
floorbit_agent/__init__.py, AGPL-3.0-only, the same author and licence): a connect timeout, backoff up
to MAX_BACKOFF, an idle timeout, no redirects (the key would go along), stopping for good when the
key is refused, and a heartbeat file for `labdex-agent health`.

Files (all in the state folder, /var/lib/labdex-agent, owned by the agent's user, mode 0600):

    credentials.json   agent id, key, host name, hub URL and the hub's job-signing public key
    client.pem         this agent's client certificate and its private key (mTLS), renewed over the link
    seen.json          ids of jobs already run, until they expire (no replays)
    audit.log          one JSON line per job received, refused, started and finished
    buffer/            results and heartbeats waiting for the hub (spool.py)
    heartbeat          the time the hub last answered
"""
from __future__ import annotations

import configparser
import contextlib
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, UTC
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from . import host, protocol
from .jobs import HANDLERS, Context, Runner
from .protocol import BadJob

__version__ = "0.1.0"

CONFIG = "/etc/labdex-agent/agent.conf"
STATE = "/var/lib/labdex-agent"
# agent.conf pq: the key exchanges the link offers (OpenSSL names). prefer leaves OpenSSL's own
# defaults (hybrid post-quantum first from OpenSSL 3.5; classical on older ones).
PQ_GROUPS = {"prefer": None, "require": "X25519MLKEM768:SecP256r1MLKEM768:SecP384r1MLKEM1024:MLKEM1024",
             "cnsa": "MLKEM1024"}
CONNECT_TIMEOUT = 15
LINK_IDLE = 90            # the hub answers every heartbeat: quiet this long, it's gone
MAX_BACKOFF = 60
HEALTHY_FOR = 120
BUNDLE_WAIT = 120


class Refused(RuntimeError):
    """The hub won't take this agent (unknown or revoked key, root not allowed, protocol): stop, don't retry."""


# ----------------------------------------------------------------------------- config
class Config:
    """/etc/labdex-agent/agent.conf, an INI file:

        [agent]
        url = https://lantern.example.net
        # write capabilities this host accepts (patch, reboot, ansible); empty: read-only
        allow =
        # a CA bundle for a hub with a private certificate authority
        ca_file =
        state_dir = /var/lib/labdex-agent
        # key exchange on the link: prefer (default), require (ML-KEM or no link) or cnsa
        # (pure ML-KEM-1024); require and cnsa need Python 3.15+ and OpenSSL 3.5+
        pq = prefer
    """

    def __init__(self, path: str = CONFIG, **override):
        cp = configparser.ConfigParser()
        cp.read(path)
        s = cp["agent"] if cp.has_section("agent") else {}
        self.url = str(override.get("url") or s.get("url", "")).rstrip("/")
        allow = override.get("allow")
        if allow is None:
            allow = [a.strip() for a in s.get("allow", "").replace(",", " ").split() if a.strip()]
        unknown = set(allow) - set(protocol.CAPABILITIES)
        if unknown:
            raise SystemExit(f"labdex-agent: unknown capabilities in allow: {', '.join(sorted(unknown))}")
        self.allow = set(allow)
        self.ca_file = override.get("ca_file") or s.get("ca_file", "")
        self.state_dir = override.get("state_dir") or s.get("state_dir", STATE)
        self.pq = str(override.get("pq") or s.get("pq", "") or "prefer").strip().lower()
        if self.pq not in PQ_GROUPS:
            raise SystemExit(f"labdex-agent: pq must be prefer, require or cnsa, not {self.pq!r}")

    def ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.ca_file or None)
        # TLS 1.3 only: both ends are ours, and post-quantum key exchange needs it
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        groups = PQ_GROUPS[self.pq]
        if groups:
            if not hasattr(ctx, "set_groups"):
                raise SystemExit(f"labdex-agent: pq = {self.pq} needs Python 3.15 or newer (or the Go agent)")
            try:
                ctx.set_groups(groups)
            except ssl.SSLError as e:
                raise SystemExit(f"labdex-agent: pq = {self.pq} needs OpenSSL 3.5 or newer ({ssl.OPENSSL_VERSION})") from e
        client = os.path.join(self.state_dir, CLIENT_PEM)
        if os.path.exists(client):
            ctx.load_cert_chain(client)  # presented when the hub or its proxy asks for it
        return ctx


# ----------------------------------------------------------------------------- the client certificate
CLIENT_PEM = "client.pem"


def new_request():
    """A fresh EC key and a certificate request for it. The hub uses only the key: it names the
    certificate after the agent itself."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP384R1())  # CNSA 1.0's curve; the hub always took P-384
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "labdex-agent")]))
           .sign(key, hashes.SHA384()))
    return key, csr.public_bytes(serialization.Encoding.PEM).decode()


def save_certificate(state_dir: str, key, cert_pem: str) -> None:
    """Keep the certificate with its key in one file, written at once, so a reconnect never pairs
    a new certificate with an old key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    spki = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if cert.public_key().public_bytes(*spki) != key.public_key().public_bytes(*spki):
        raise ValueError("the certificate is for another key")
    pem = cert.public_bytes(serialization.Encoding.PEM).decode() + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    _write_private(os.path.join(state_dir, CLIENT_PEM), pem)


def tls_info(sock) -> dict:
    """What the link's TLS handshake settled on, for hello. The group is known only where Python
    can tell (SSLSocket.group, Python 3.15+); "pq" is None when it can't."""
    if not isinstance(sock, ssl.SSLSocket):
        return {}
    group = sock.group() if hasattr(sock, "group") else None
    cipher = sock.cipher()
    return {"version": (sock.version() or "").replace("TLSv", "TLS "), "group": group or "",
            "cipher": cipher[0] if cipher else "", "pq": ("MLKEM" in group) if group else None}


def certificate_info(state_dir: str) -> dict:
    """SHA-256 and expiry of the saved client certificate, {} when there is none."""
    import hashlib
    try:
        with open(os.path.join(state_dir, CLIENT_PEM), encoding="utf-8") as f:
            text = f.read()
        der = ssl.PEM_cert_to_DER_cert(text[:text.index("-----END CERTIFICATE-----") + 25])
    except (OSError, ValueError):
        return {}
    from cryptography import x509
    cert = x509.load_der_x509_certificate(der)
    return {"sha256": hashlib.sha256(der).hexdigest(), "not_after": not_after(cert).isoformat()}


def not_after(cert) -> datetime:
    """When a certificate runs out, as an aware UTC time. cryptography 42 added not_valid_after_utc;
    distributions still ship older ones (Ubuntu 24.04: 41), which only have the naive not_valid_after."""
    value = getattr(cert, "not_valid_after_utc", None)
    if value is None:
        value = cert.not_valid_after.replace(tzinfo=UTC)
    return value


def _write_private(path: str, data: str) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_credentials(state_dir: str) -> dict | None:
    try:
        with open(os.path.join(state_dir, "credentials.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the enrolment token would go along
        return None


def enrol(cfg: Config, token: str, *, allow_http: bool = False, root: bool | None = None) -> dict:
    """Swap a one-time enrolment token for this host's own key. Writes credentials.json."""
    if not cfg.url:
        raise SystemExit("labdex-agent: set url in the config or pass --url")
    if not cfg.url.startswith("https://") and not allow_http:
        raise SystemExit("labdex-agent: the hub URL must be https:// (the key travels over it)")
    key, csr = new_request()
    body = json.dumps({"token": token, "hostname": socket.gethostname(), "version": __version__, "csr": csr,
                       "protocol": protocol.PROTOCOL, "root": os.geteuid() == 0 if root is None else root, "allow": sorted(cfg.allow)}).encode()
    req = urllib.request.Request(f"{cfg.url}/api/agents/enrol", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "X-Requested-With": "labdex-agent"})
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=cfg.ssl_context()))
    try:
        with opener.open(req, timeout=30) as r:
            creds = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise SystemExit(f"labdex-agent: enrolment refused ({e.code}): {detail}") from e
    for k in ("agent_id", "key", "host", "signing_key"):
        if not isinstance(creds.get(k), str) or not creds[k]:
            raise SystemExit(f"labdex-agent: the hub's answer has no {k}")
    creds["url"] = cfg.url
    cert = creds.pop("client_cert", None)
    creds.pop("ca_cert", None)
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(cfg.state_dir, CLIENT_PEM))  # an older enrolment's: worthless now
    if isinstance(cert, str) and cert:
        save_certificate(cfg.state_dir, key, cert)
    _write_private(os.path.join(cfg.state_dir, "credentials.json"), json.dumps(creds, indent=2))
    return creds


# ----------------------------------------------------------------------------- audit and replay guard
class AuditLog:
    """The agent's own record of every job: one JSON line each, never the job's output."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def write(self, event: str, **fields) -> None:
        line = json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, separators=(",", ":"), default=str)
        with self._lock:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass  # a full disk must not stop the agent; the hub keeps its own audit


class SeenJobs:
    """Job ids already taken, kept until they expire: a recorded job sent again is refused."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self._ids = {k: float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, AttributeError):
            self._ids = {}

    def add(self, job_id: str, expires: float) -> bool:
        """False when the id was seen already."""
        now = time.time()
        with self._lock:
            self._ids = {k: v for k, v in self._ids.items() if v + protocol.MAX_SKEW > now}
            if job_id in self._ids:
                return False
            self._ids[job_id] = expires
            with contextlib.suppress(OSError):
                _write_private(self.path, json.dumps(self._ids))
            return True


# ----------------------------------------------------------------------------- the agent
class Agent:
    def __init__(self, cfg: Config, creds: dict, runner: Runner | None = None, log=print):
        from .spool import Spool
        self.cfg = cfg
        self.creds = creds
        self.url = creds.get("url") or cfg.url
        self.runner = runner or Runner()
        self.log = log
        os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
        self.audit = AuditLog(os.path.join(cfg.state_dir, "audit.log"))
        self.seen = SeenJobs(os.path.join(cfg.state_dir, "seen.json"))
        self.spool = Spool(os.path.join(cfg.state_dir, "buffer"), log=log)
        self.heartbeat_file = os.path.join(cfg.state_dir, "heartbeat")
        self.metrics = host.Metrics()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="labdex-agent-job")
        self._stop = threading.Event()
        self._ws = None
        self._tls: dict = {}
        self._ws_lock = threading.Lock()
        self._bundles: dict[str, Future] = {}
        self.heartbeat_every = protocol.HEARTBEAT
        self.last_contact = 0.0
        self._pending_key = None  # the key of a certificate request the hub hasn't answered yet

    # -- sending
    def _send(self, message: dict) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            with self._ws_lock:
                ws.send(json.dumps(message, separators=(",", ":"), default=str))
            return True
        except Exception:  # the link dropped: the caller buffers it
            return False

    def _send_or_buffer(self, message: dict) -> None:
        if not self._send(message):
            self.spool.put([message | {"buffered": True}])

    def _replay(self) -> int:
        sent = 0
        while not self._stop.is_set():
            batch = self.spool.oldest()
            if batch is None:
                break
            name, records = batch
            if not all(self._send(r) for r in records):
                break
            self.spool.done(name)
            sent += len(records)
        return sent

    # -- the link
    def _headers(self) -> dict:
        return {protocol.KEY_HEADER: self.creds["key"], protocol.VERSION_HEADER: __version__,
                protocol.PROTOCOL_HEADER: str(protocol.PROTOCOL)}

    def _hello(self) -> dict:
        return {"t": "hello", "version": __version__, "protocol": protocol.PROTOCOL, "hostname": socket.gethostname(),
                "root": self.runner.root, "allow": sorted(self.cfg.allow), "jobs": sorted(HANDLERS),
                "facts": host.facts(), "buffered": len(self.spool),
                "certs": True, "cert_sha256": certificate_info(self.cfg.state_dir).get("sha256", ""),
                "tls": self._tls}

    def link(self) -> None:
        """One link: open it, say hello, then take messages until it closes. Raises Refused to stop for good."""
        import simple_websocket
        ws_url = "ws" + self.url[len("http"):] + "/api/agents/link"
        ctx = self.cfg.ssl_context() if ws_url.startswith("wss://") else None
        try:
            ws = simple_websocket.Client.connect(ws_url, headers=self._headers(), ping_interval=25,
                                                 max_message_size=protocol.MAX_MESSAGE, ssl_context=ctx)
        except simple_websocket.ConnectionError as e:
            if getattr(e, "status_code", None) in (401, 403, 426):
                raise Refused(f"the hub refused this agent ({e.status_code}): enrol it again") from e
            raise
        self._ws = ws
        self._tls = tls_info(getattr(ws, "sock", None))
        try:
            self._send(self._hello())
            while not self._stop.is_set():
                try:
                    raw = ws.receive(timeout=LINK_IDLE)
                except simple_websocket.ConnectionClosed:
                    code = ws.close_reason
                    if code == protocol.CLOSE_CERT:
                        raise ConnectionError(f"the hub wants a valid client certificate: {ws.close_message or ''}") from None
                    if code == protocol.CLOSE_PQ:
                        raise ConnectionError(f"the hub wants post-quantum key exchange: {ws.close_message or ''}") from None
                    if code in protocol.FATAL_CLOSES:
                        raise Refused(f"the hub closed the link for good ({code}: {ws.close_message or ''})") from None
                    raise ConnectionError(f"the hub closed the link ({code})") from None
                if raw is None:
                    raise TimeoutError(f"the link was quiet for {LINK_IDLE} s")
                self._contact()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.handle(message)
        finally:
            self._ws = None
            with contextlib.suppress(Exception):
                ws.close()

    def handle(self, message: dict) -> None:
        t = message.get("t")
        if t == "welcome":
            self.heartbeat_every = max(1, min(int(message.get("heartbeat") or protocol.HEARTBEAT), 300))
            self.log(f"[agent] linked to {self.url} as {message.get('host')}")
            n = self._replay()
            if n:
                self.log(f"[agent] sent {n} buffered record(s)")
        elif t == "job":
            self.take(message)
        elif t == "renew":
            self._pending_key, csr = new_request()
            self._send({"t": "csr", "csr": csr})
        elif t == "cert":
            key, self._pending_key = self._pending_key, None
            if message.get("error") or key is None:
                self.log(f"[agent] no new client certificate: {message.get('error') or 'none was asked for'}")
                return
            try:
                save_certificate(self.cfg.state_dir, key, str(message.get("cert", "")))
            except (OSError, ValueError) as e:
                self.log(f"[agent] couldn't save the new client certificate: {e}")
                return
            self.log("[agent] saved a new client certificate; it is used from the next link")
        elif t == "bundle":
            fut = self._bundles.get(str(message.get("sha256")))
            if fut is not None and not fut.done():
                if message.get("error"):
                    fut.set_exception(BadJob(str(message["error"])))
                else:
                    try:
                        fut.set_result(protocol.unb64(str(message.get("data", ""))))
                    except ValueError as e:
                        fut.set_exception(BadJob(f"bad bundle data: {e}"))

    def _contact(self) -> None:
        now = time.time()
        if now - self.last_contact >= 10:
            with contextlib.suppress(OSError):
                with open(self.heartbeat_file, "w", encoding="utf-8") as f:
                    f.write(f"{now:.0f}\n")
        self.last_contact = now

    # -- jobs
    def take(self, message: dict) -> None:
        try:
            env = protocol.verify(self.creds["signing_key"], message, self.creds["agent_id"])
        except BadJob as e:
            self.audit.write("refused", reason=str(e))
            job_id = None
            with contextlib.suppress(Exception):
                job_id = json.loads(message.get("job") or "{}").get("id")
            if isinstance(job_id, str):
                self._send_or_buffer({"t": "result", "id": job_id, "ok": False, "refused": True, "error": str(e)})
            return
        job_id, job_type, params = env["id"], env["type"], env["params"]
        missing = protocol.capabilities_for(job_type, params) - self.cfg.allow
        if missing:
            return self._refuse(env, f"capability not switched on in this host's agent.conf: {', '.join(sorted(missing))}")
        if not self.seen.add(job_id, env["expires"]):
            return self._refuse(env, "job already run (replay)", answer=False)
        self.audit.write("accepted", id=job_id, type=job_type, params=params, by=env.get("by", ""))
        self._send({"t": "ack", "id": job_id})
        self.pool.submit(self._run, env)

    def _refuse(self, env: dict, why: str, answer: bool = True) -> None:
        self.audit.write("refused", id=env["id"], type=env["type"], reason=why)
        if answer:
            self._send_or_buffer({"t": "result", "id": env["id"], "ok": False, "refused": True, "error": why})

    def _run(self, env: dict) -> None:
        job_id, job_type = env["id"], env["type"]
        started = time.time()
        ctx = Context(self.runner, self.cfg.allow, self.cfg.state_dir, fetch_bundle=self.fetch_bundle)
        try:
            result = HANDLERS[job_type](env["params"], ctx)
            ok, error = bool(result.get("ok", True)) if isinstance(result, dict) else True, ""
            if isinstance(result, dict) and result.get("error"):
                error = str(result["error"])
        except BadJob as e:
            result, ok, error = None, False, str(e)
        except Exception as e:  # a failing job is a result, not a dead agent
            result, ok, error = None, False, f"{type(e).__name__}: {e}"
        finished = time.time()
        self.audit.write("finished", id=job_id, type=job_type, ok=ok, error=error[:300], seconds=round(finished - started, 2))
        self._send_or_buffer({"t": "result", "id": job_id, "ok": ok, "result": result, "error": error,
                              "started": started, "finished": finished})

    def fetch_bundle(self, sha256: str) -> bytes:
        fut: Future = Future()
        self._bundles[sha256] = fut
        try:
            if not self._send({"t": "bundle.get", "sha256": sha256}):
                raise BadJob("the link is down: can't fetch the bundle")
            return fut.result(timeout=BUNDLE_WAIT)
        except FutureTimeout:
            raise BadJob("the hub didn't send the bundle in time") from None
        finally:
            self._bundles.pop(sha256, None)

    # -- heartbeats
    def _beat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_every):
            self._send_or_buffer({"t": "heartbeat", "ts": time.time(), "metrics": self.metrics.collect()})

    # -- running
    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                ws.close()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def run(self) -> None:
        """Link until stopped; reconnect with backoff. Raises Refused when the hub won't take this agent."""
        threading.Thread(target=self._beat_loop, name="labdex-agent-beat", daemon=True).start()
        backoff = 1
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.link()
            except Refused:
                raise
            except Exception as e:  # network trouble: wait and try again
                if self._stop.is_set():
                    break
                if time.monotonic() - started > 60:
                    backoff = 1  # it was up a while: a fresh drop, not a hub that keeps refusing
                self.log(f"[agent] no link to {self.url} ({e}); trying again in {backoff} s")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)


def health(state_dir: str, now: float | None = None) -> tuple[bool, str]:
    now = time.time() if now is None else now
    try:
        with open(os.path.join(state_dir, "heartbeat"), encoding="utf-8") as f:
            age = now - float(f.read().strip())
    except (OSError, ValueError):
        return False, "the hub hasn't answered yet"
    if age > HEALTHY_FOR:
        return False, f"the hub last answered {age:.0f} s ago"
    return True, f"the hub answered {age:.0f} s ago"
