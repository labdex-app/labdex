# Host agents

The **agent** is a small service on a Linux host that keeps one outgoing connection to labdex. The
host needs no open port. Over that connection the agent:

- sends a heartbeat with metrics every half minute (CPU, load, memory, `/`, uptime, network bytes);
- discovers services: listening ports and the process behind each one (PID, user, command line,
  parent), running systemd units and running Docker or Podman containers;
- reports waiting updates and whether a reboot is needed (the [Patches](patches.md) page);
- runs jobs that labdex signs, from a fixed list. There is no way to send it a shell command.

Writes are off until you switch them on, one capability at a time, in two places: on the
host (when you install the agent) and in labdex (an administrator). Until then the agent only reads.

## Install it

On the host's page, open the **Agent** tab and choose **Enrol an agent**. labdex shows a command with
a one-time token that works for an hour. Run it on the host as root:

```sh
curl -fsSLo install.sh https://lantern.example.net/api/agents/install.sh
sudo sh install.sh --url https://lantern.example.net --token lxe_… --sha256 …
```

The address in the command is always `https://`, because the agent only talks to labdex over TLS.
labdex takes it from *Settings › General › Address of this labdex*; without one, from what a
trusted reverse proxy forwards (`X-Forwarded-Proto` and `X-Forwarded-Host` from
`LABDEX_TRUSTED_PROXIES`), and last from your browser's address. When it had to guess, the Agent
tab says so under the command. Behind a proxy that ends TLS, set the address once. On hosts without
`curl` (a minimal Debian), the command falls back to `wget`.

Read `install.sh` before you run it. It:

1. installs `sudo` from the distribution, but only if it is missing;
2. downloads the agent from labdex and checks it against `--sha256`. By default this is the Go
   agent, one static binary (`/opt/labdex-agent/labdex-agent`) for amd64 or arm64. With `--python`
   it is the Python agent instead, [below](#the-python-agent);
3. creates the system user `labdex-agent` (no shell, no home);
4. writes `/etc/labdex-agent/agent.conf` and the sudo rules in `/etc/sudoers.d/labdex-agent`
   (checked with `visudo` first);
5. swaps the token for the host's own key (`/var/lib/labdex-agent/credentials.json`, mode 0600;
   labdex keeps only a hash of it) and a client certificate (`client.pem`, mode 0600, see
   [below](#client-certificates));
6. installs and starts the systemd service `labdex-agent`.

Options:

| | |
| --- | --- |
| `--allow "patch reboot ansible"` | the writes this host accepts. Without it the agent is read-only. |
| `--root` | run the agent as root instead of `labdex-agent`. labdex must allow root for this host too: only an administrator can tick *run it as root* when making the token. Ansible needs it. |
| `--ca-file /path/ca.pem` | for a labdex with a certificate from your own CA. |
| `--python` | install the Python agent instead of the Go one ([below](#the-python-agent)). |
| `--sha256 …` | the agent's hash, from labdex. For the Go agent, once per architecture; the binary for this host must match one of them. |
| `--uninstall` | stop and remove the agent again: its service, sudo rules, config and program. The key, certificate and audit log stay in `/var/lib/labdex-agent`; add `--purge` to remove them and the `labdex-agent` user too. Revoke the agent on the Agent tab as well. |

Running it again installs the agent anew with a new token, and revokes the older one.
Without `curl` on the host, it downloads with Python instead; fetch `install.sh` itself the same way:

```sh
python3 -c "import urllib.request as u; open('install.sh','wb').write(u.urlopen('https://lantern.example.net/api/agents/install.sh').read())"
```

The hub URL must be `https://`: the key travels over it.

### The Go agent and the Python agent

There are two agents. They speak the same [protocol](../develop/agent-protocol.md), pass the same
shared test cases and the same install rehearsal, and install with the same script, user, sudo
rules and systemd unit.

The **Go agent** is the default: one static binary, so the host needs no Python for the agent
itself. The labdex image builds the binaries for amd64 and arm64 and serves them, and the command
on the Agent tab installs it, with one `--sha256` per architecture:

```sh
sudo sh install.sh --url https://lantern.example.net --token lxe_… --sha256 <amd64> --sha256 <arm64>
```

Ansible jobs still need Python on the host: the agent only starts `ansible-playbook`. When labdex
runs from source, build the binaries into `backend/labdex/agent/bin/` (or point
`LABDEX_AGENT_BIN_DIR` at them): `cd agent && GOOS=linux GOARCH=amd64 go build -o
../backend/labdex/agent/bin/labdex-agent-linux-amd64 ./cmd/labdex-agent`. Without them, labdex
offers only the Python agent, and the Agent tab's command says `--python`.

#### The Python agent

With `--python`, `install.sh` installs the Python agent (`/opt/labdex-agent/labdex-agent.pyz`). It
needs Python 3.11 or newer, which the script installs from the distribution if it is missing. The
agent runs from its own venv, `/opt/labdex-agent/venv`, apart from the system's packages:

- the venv gets a current `cryptography` (42 or newer) from PyPI;
- where PyPI or the venv module's pip can't be had, the venv uses the distribution's
  `python3-cryptography` instead (installed if missing). The agent works with older versions too,
  such as 41 on Ubuntu 24.04.

The agent brings its other libraries along. The Agent tab shows its command under *The Python
agent instead*.

## What runs with privileges

The agent runs as `labdex-agent`. Its sudo rules allow exactly these command lines and nothing else
(see them with `labdex-agent sudoers`):

| Command | Why | When |
| --- | --- | --- |
| `ss -Htulpn` | which process listens on a port | always (read-only) |
| `docker ps …`, `podman ps …` | running containers | always (read-only) |
| `systemd-run … apt-get update`, `… apt-get dist-upgrade`, `… dnf upgrade` | install updates | with `patch` |
| `shutdown -r +1` | reboot after updates | with `reboot` |

The agent's user is never put in the `docker` group, because that is as good as root. Write jobs run
through `systemd-run`, outside the agent's sandbox, one at a time, and show up in the journal as
`labdex-agent-patch` or `labdex-agent-ansible`.

The service runs in a systemd sandbox: `ProtectSystem=strict` (the only folder it can write is
`/var/lib/labdex-agent`), `ProtectHome`, `PrivateTmp`, `ProtectControlGroups`, a capability bounding
set that holds only what sudo needs to become root and what `ss` needs to see a socket's process,
and limits on memory and tasks (see `backend/labdex/agent/dist/labdex-agent.service`).

Some hardening is left off on purpose. With a user of its own, systemd turns on
`NoNewPrivileges` by itself as soon as a service has any of `PrivateDevices`,
`ProtectKernelTunables`, `ProtectKernelModules`, `ProtectKernelLogs`, `ProtectClock`,
`ProtectHostname`, `RestrictNamespaces`, `RestrictRealtime`, `RestrictAddressFamilies`,
`LockPersonality`, `MemoryDenyWriteExecute` or `SystemCallArchitectures`. Under
`NoNewPrivileges`, sudo can't run, so every sudo rule above would fail. This was checked on
Debian 12 with systemd 252.

## Jobs

| Job | Writes? | What it does |
| --- | --- | --- |
| `ping` | no | answers, to test the link |
| `facts` | no | OS, kernel, CPU, memory, disks |
| `discovery.services` | no | listening ports with their processes, systemd units, containers |
| `patch.report` | no | updates waiting, reboot needed |
| `patch.apply` | `patch` (and `reboot` to reboot) | install the waiting updates, then report again |
| `ansible.run` | `ansible`, and a root agent | run a playbook from the site's git repository on this host |
| `ansible.session` | `ansible`, Go agent only | let labdex reach this host's sshd through the link for one Ansible run ([below](#ansible-through-the-agent)) |

Every job is signed with labdex's own key (see [the job-signing key](#the-job-signing-key)). The agent saved the public
half when it enrolled. It runs a job only when all of these hold:

- the signature is good;
- the job is for this agent;
- it hasn't expired (ten minutes);
- it hasn't run before;
- it is on the list above;
- for a write, the capability is on in `agent.conf`.

A job that fails a check is refused, and the refusal goes back to labdex.

### The job-signing key

The key decides what every agent runs, so labdex keeps it like the Ansible SSH CA: in the
[vault](vault.md), as `labdex/agent-signing-key`, and signs jobs only while the vault is unsealed.
After a restart, jobs wait (and expire after ten minutes) until an administrator unseals it; the
Agents page says so. Enrolment hands out the public half it remembers from the last unseal, or
needs the vault unsealed once.

- **An older install** kept it as `<data>/agent-signing.key`. The first time the vault is
  unsealed, labdex moves that key into the vault and overwrites and removes the file. It is the same
  key, so the agents keep working.
- **No vault yet:** the key stays a plain file in the data folder, and the Agents page warns.
- **From a file** instead: `LABDEX_AGENT_SIGNING_KEY_FILE` names a PEM file (Ed25519, PKCS#8)
  mounted read-only from outside the data folder, for example a Docker secret.

Don't delete the vault entry: enrolled agents pinned its public key and refuse jobs signed with
any other. Without it labdex stops signing and says so, rather than make a new key; restore it from
a backup, or enrol the agents again.

**Discovery** and **update reports** run on a schedule (every hour and every six hours by
default, changeable on the Agent tab, `0` turns them off) and on demand. Discovered ports go to the
**Discovery** page (source `agent`) for each of the host's addresses they listen on; ports that
listen only on loopback stay on the host's Agent tab. Passwords, tokens and keys in command lines
are masked before they leave the host (`--password ***`, `DB_PASS=***`, `https://user:***@…`),
and so are the short password flags of tools that have them (`mysql -p***`, `sshpass -p ***`,
`redis-cli -a ***`, `curl -u user:***`, `smbclient -U user%***`). A secret passed any other way,
for example as a bare argument, still shows: keep secrets in files or the environment.

**Ansible** runs never carry a playbook or a command. labdex packs the folder that holds the playbook
from the site's git working copy at its current commit (a `.tar.gz`, at most 8 MB). It sends the
agent the bundle's SHA-256, the commit, the playbook path and the variables, all signed. The agent
fetches the bundle over the same connection and checks the hash. It unpacks the bundle with no
absolute paths, no `..` and no links, then runs `ansible-playbook -i localhost, -c local` through
`systemd-run`. Tick *check only* for `--check --diff`.

## Ansible through the agent

With the **Go agent**, labdex can run Ansible on a host without reaching its SSH port over the
network: `ansible-playbook` runs in labdex as usual, and its SSH connections go through the agent's
link to the host's own sshd on `127.0.0.1`. labdex holds every key; the host keeps none. The design
and its reasons are in [Ansible through the agent](../develop/design/ansible-through-the-agent.md).

A host goes through its agent in every Ansible run (features, the Ansible runner, plugins) when all
of these hold; otherwise it uses plain SSH with the integration's settings, as before:

- its agent is the Go agent and is linked;
- `ansible` is on at both ends: `--allow ansible` on the host, and the switch on the Agent tab;
- the agent reported sshd's host keys (it does when `/etc/ssh/ssh_host_*_key.pub` exist);
- the vault is unsealed: the SSH certificate authority lives there.

Plugins that run isolated don't go through the agent: labdex's SSH certificate authority isn't
theirs to use, like global secrets.

For each run, labdex makes a key and a certificate per host, for the user `labdex-ansible@<host>`,
valid for an hour and only from `127.0.0.1`, so it is useless anywhere but through that host's
agent. Host keys are pinned from what the agent reported, never trusted on first use. The
certificate authority is made the first time it is needed, as the vault entry
`labdex/ansible-ssh-ca`.

**Become** (root) is off unless an administrator ticks *Ansible may become root* on the Agent tab
(`ansible_become`), and the host allows it too. Become runs any code as root, so that is what it
grants.

The host has to trust the certificate authority and have the `labdex-ansible` user. TODO: until
`install.sh --ansible` does this (next step), set it up by hand: the CA's public key from the vault
entry in `/etc/ssh/labdex-ansible-ca.pub`, `TrustedUserCAKeys` and an `AuthorizedPrincipalsFile`
for `labdex-ansible` with the line `from="127.0.0.1,::1" labdex-ansible@<host>`.

The agent's audit log has a line for every session and pipe (bytes each way, never the bytes
themselves), labdex's history has the `ansible.session` job, and sshd's log names the run in the
certificate's key id (`run-…/<who>/<host>`).

## All agents

**Agents** in the sidebar lists every host's agent: linked or not, when it was last seen, whether it
runs as root, which writes are on at both ends, whether the link used its client certificate, and
its latest CPU, memory and `/` use. The tiles filter the list, for example to agents that link
without a certificate before you switch `LABDEX_AGENT_MTLS` to `required`. *No agent* lists the
hosts that have none yet, each with a link to enrol one.

## Adopt what it found

The **Discovered** card on the Agent tab lists the host's listening ports, its running systemd
services and its containers. **Add as service** declares one as a service of the host, in the
host's site file like any other edit (and in the audit). A port takes its name from its container,
unit or process (`redis` for `redis-server` on 6379); a port bound only to loopback gets the note
"listens on loopback only". A unit is added without a port. What the host already declares shows
its service's name instead of the button.

## Reroll the key, renew the certificate

**Reroll key** on the Agent tab gives you a new one-time command for the host. It is the install
command again, with the writes the host allowed (`--allow`) and `--root` if the agent runs as root.
When it runs, the host gets a new key and labdex revokes the old one. Until then the old key keeps
working, so a reroll you never run locks nothing out.

**Renew certificate** asks the linked agent for a new client certificate now, rather than 30 days
before the current one runs out. The current certificate works until the agent links with the new
one. It needs a linked agent. Both actions are in the audit (`reroll`, `cert-renew`).

## Revoke

**Revoke** on the Agent tab stops the key at once: labdex closes the live connection within a
second, and the agent stops and stays stopped (`RestartPreventExitStatus=3`). Enrolling a host again
revokes its older agent.

## Client certificates

On top of its key, each agent has a client certificate for mutual TLS. labdex is a small
certificate authority for its own agents and nothing else (`<data>/agent-ca.key` and
`agent-ca.pem`). At enrolment the agent makes a key pair on the host and sends a certificate
request with the token. labdex signs a certificate for a year, named after the agent, and keeps
its SHA-256. The private key never leaves the host. On every link the agent presents the
certificate in the TLS handshake, and labdex checks that it is from this CA, in date, for this
agent and the one on record. Thirty days before it runs out, labdex asks the agent for a new
one over the link. The old one keeps working until the agent links with the new one. **Revoke**
makes the key and the certificate worthless at once, so there is no revocation list.

`LABDEX_AGENT_MTLS` decides how strict this is:

| | |
| --- | --- |
| `required` | no link and no enrolment without a certificate. The default on a new install |
| `optional` | agents get certificates; a certificate that is presented must be right, but an agent that never linked with its certificate still links without one. The default where agents were enrolled before this rule came in, so an upgrade locks none of them out |
| `off` | keys only |

A certificate is **sticky**: once an agent has linked with its certificate, labdex refuses any
later link of that agent without it, in `optional` mode too, and signs a new certificate only on
a link that presented the current (or, during a renewal, the previous) one. Someone with a stolen
key alone can neither link nor get a certificate of their own. If a proxy stops passing
certificates on, those agents stay away until it does again; **Reroll key** gives a host a fresh
start.

`optional` still lets an agent whose certificate never reached labdex link on its key alone. The
Agents page warns while the mode isn't `required` and counts the links without a certificate;
switch to `required` once every agent shows *used*. The Agent tab shows the certificate's expiry
and whether the current link presented it.

The certificate has to reach labdex from whoever terminates TLS:

- **labdex itself**, with gunicorn's own TLS: add `--cert-reqs 1 --ca-certs /data/agent-ca.pem`
  to its `--certfile`/`--keyfile`.
- **A reverse proxy**: it asks for a client certificate, checks it against labdex's CA
  (`/api/agents/ca.pem`), and passes it on in a header. Name the header in
  `LABDEX_AGENT_CERT_HEADER` and put the proxy in `LABDEX_TRUSTED_PROXIES`. The proxy must
  overwrite the header on every request, so a client can't set it. Enrolment comes without a
  certificate, so make it optional, not required, at the proxy.

**Caddy**

```caddy
lantern.example.net {
    tls {
        client_auth {
            mode verify_if_given
            trust_pool file /etc/caddy/labdex-agent-ca.pem
        }
    }
    reverse_proxy labdex:8000 {
        header_up X-Client-Cert {http.request.tls.client.certificate_der_base64}
    }
}
```

**nginx**

```nginx
ssl_client_certificate /etc/nginx/labdex-agent-ca.pem;
ssl_verify_client optional;
location / {
    proxy_set_header X-Client-Cert $ssl_client_escaped_cert;
    proxy_pass http://labdex:8000;
}
```

**Traefik**

```yaml
tls:
  options:
    labdex-agents:
      clientAuth:
        caFiles: [/etc/traefik/labdex-agent-ca.pem]
        clientAuthType: VerifyClientCertIfGiven
http:
  middlewares:
    labdex-agent-cert:
      passTLSClientCert:
        pem: true   # sent as X-Forwarded-Tls-Client-Cert
```

With Traefik, set `LABDEX_AGENT_CERT_HEADER=X-Forwarded-Tls-Client-Cert`.

New CAs use EC P-384 with SHA-384, and agents ask for P-384 certificates. A CA made by an older
labdex (P-256) keeps working and keeps signing; it is not replaced on its own.

## Post-quantum key exchange

The link is TLS 1.3 only. Its key exchange is hybrid post-quantum (ML-KEM with X25519 or an
NIST curve) when both the agent and whoever terminates TLS in front of labdex support it, so
traffic recorded today can't be decrypted later by a quantum computer. Signatures (certificates,
signed jobs) are still classical; see the
[design note](../develop/design/post-quantum.md).

The Agents page shows, for each link, the TLS version and key exchange the agent saw, and counts
links that are *Not post-quantum*. The agent sees what the server in front of labdex offered, so
this checks your proxy as well.

On the host, `pq` in `/etc/labdex-agent/agent.conf` decides what the agent offers:

| `pq` | |
| --- | --- |
| `prefer` (default) | post-quantum hybrid first, classical if the hub or proxy has none |
| `require` | only key exchanges with ML-KEM: no link rather than a classical one |
| `cnsa` | only pure ML-KEM-1024, as the CNSA 2.0 TLS profile asks. The server must have it switched on (Go and OpenSSL don't offer it by default) |

On labdex, `LABDEX_AGENT_PQ=required` closes any link whose agent doesn't report post-quantum key
exchange (close code 4496; the agent tries again later), and makes Ansible's SSH inside the agent
pipe use only post-quantum key exchange and AES-256-GCM. The default, `prefer`, only shows it.

The Python agent (`--python`) uses the host's Python and OpenSSL. Hybrid post-quantum needs
OpenSSL 3.5 or newer (Debian 13, Ubuntu 25.04 and later); on older hosts it is classical. It also
can't report its key exchange before Python 3.15, so with `LABDEX_AGENT_PQ=required` use the Go
agent.

Whoever terminates TLS in front of labdex has to offer it too:

- **gunicorn's own TLS** or **nginx**: OpenSSL 3.5 or newer offers `X25519MLKEM768` by default.
  With nginx you can name them: `ssl_protocols TLSv1.3;` and
  `ssl_ecdh_curve X25519MLKEM768:SecP384r1MLKEM1024:X25519;` (add `MLKEM1024` for agents with `pq = cnsa`).
- **Caddy** and **Traefik** use Go's TLS: recent releases offer the hybrids by default. Don't
  narrow `curves` (Caddy) or `curvePreferences` (Traefik) to classical ones. Traefik:
  `minVersion: VersionTLS13` and, for `pq = cnsa`, add `MLKEM1024` to `curvePreferences`.

Check the Agents page after a change: it shows what the agents actually got.

## Offline

When labdex can't be reached, the agent retries with backoff up to a minute. Job results and
heartbeats wait in `/var/lib/labdex-agent/buffer` (at most 64 MB and seven days) and go out, oldest
first, when the connection is back. labdex ignores a result it already has. Jobs that waited more
than ten minutes for an agent that wasn't connected expire.

## Audit

labdex records enrolment tokens, enrolments, revocations, settings changes, every job you start and
its outcome in the history of the host (object type `agent`). Scheduled read-only runs are recorded
only when they fail. The agent writes its own log, `/var/lib/labdex-agent/audit.log`: one JSON line
for every job it accepted, refused or finished, without the job's output.

## Metrics

`GET /api/agents/metrics` returns each connected agent's latest heartbeat in the Prometheus text
format, as `labdex_agent_*` with `host` and `agent` labels. Point VictoriaMetrics at it with an API
token for longer history.

labdex keeps 48 hours itself: one sample per host every 5 minutes (CPU, memory, `/`, load and
network). The Agent tab and the host's Overview draw them as small charts, and a linked agent
counts as a live source for the host's health, so its 48 h strip fills without a monitoring plugin.

The latest values also show in labdex while the agent is linked: CPU, memory and disk use (`/`)
on the host page, as columns on the hosts list and in a host's Guests table, and as each site's
average under *Capacity* in the Overview's Sites table. Hosts without a linked agent show a dash.

## On the host

```sh
systemctl status labdex-agent
labdex-agent health                 # exit 0 while labdex answered in the last two minutes
labdex-agent show discovery         # what discovery would report, printed here, nothing sent
labdex-agent sudoers                # the sudo rules for this host's capabilities
```

`labdex-agent` (in `/usr/local/bin`) is the Go agent, a link to `/opt/labdex-agent/labdex-agent`. For
the Python agent it is a wrapper that runs `/opt/labdex-agent/venv/bin/python -I
/opt/labdex-agent/labdex-agent.pyz`.
Its log is in the journal: `journalctl -u labdex-agent`. Write jobs log there too, as
`labdex-agent-patch` and `labdex-agent-ansible`.

## Running labdex for agents

Each connected agent holds one of the web server's threads. The image starts gunicorn with 64
threads. With many agents, raise `--threads` in the container's command. Behind a reverse
proxy, pass WebSockets through for `/api/agents/link`.

The agent replaces `labdex-patch-report`, which still works for hosts without an agent.
