# Threat model

The ways into labdex and onto the hosts it manages, what guards each one, and what is left.
Update this page whenever a pull request adds a way in (an API, an agent message, a plugin hook,
a webhook).

TODO: the web UI and REST API, sign-in, plugins and webhooks are not written up here yet. Until
they are, see [Security review (1.0)](operate/security-review.md) and [Security](operate/security.md).

## Repository code run by labdex (Ansible, OpenTofu)

| | |
| --- | --- |
| Way in | A playbook, `ansible.cfg`, inventory script, lookup, OpenTofu provider or `external` data source from a repository an integration points at. It runs on the labdex machine during a plan, before anyone approves. |
| Who can use it | Anyone who can push to that repository (or the branch labdex pulls), and anyone who can change where an integration points. The program and folder (`tofu_path`, `path`) and `connection` change only for administrators, not with `integration:admin`. |
| What it can do | Run as labdex's user, with network access, and change what the repository's own folders hold. |
| Guards | Each run starts through `confine_exec.py`, locked with Landlock: read the system, Python and its own folders, write only its own folders; `secret.key`, the database, backups, agent keys, `git/`, `plugins/` and other integrations' folders are out of reach and can't be named by a setting. A clean environment (no `LABDEX_*`). labdex's own process is not dumpable, so `/proc/<pid>/environ` and its memory stay closed. `tofu` must be an OpenTofu binary outside the repository. |
| Left | The run can use the integration's own credentials (deploy key, provider tokens, SOPS key, SSH key) and reach the network. Without Landlock in the kernel only the clean environment holds, unless `LABDEX_PLUGIN_SANDBOX=strict`. An Ansible integration an administrator set to *Connection: local* runs unconfined, because it manages the labdex machine itself. Protect the branch labdex pulls like production. |

## Host agent link

| | |
| --- | --- |
| Way in | The agent dials out to labdex over a WebSocket on TLS (`/api/agents/link`); the host opens no port. |
| Who can use it | An agent with a key labdex issued at enrolment (stored as a hash) and a client certificate from labdex's agent CA: always with `LABDEX_AGENT_MTLS=required` (the default on a new install), and in `optional` mode once the agent has linked with its certificate (sticky). A new certificate (`csr`) needs a link that presented the current one. |
| What it can do | Run jobs from a fixed list, each signed by labdex's job-signing key and checked by the agent (signature, addressee, times, replay, type, capability). No job runs a shell command. Writes need a capability switched on at both ends; root is a per-host opt-in at both ends. |
| Guards | Revoke closes the link at once; audit on both ends; the agent's systemd sandbox and narrow sudo rules. See [Agent protocol](develop/agent-protocol.md). |
| Left | Whoever holds labdex's job-signing key can run any listed job on every agent. The key is kept in the sealed vault (or a file mounted read-only from outside the data folder with `LABDEX_AGENT_SIGNING_KEY_FILE`), so a copy of `/data` or of the database alone isn't enough; only an install without a vault keeps it as a plain file, and the Agents page says so. In `optional` mode an agent that never presented its certificate (a proxy that doesn't pass it on) links on its key alone; the Agents page warns. Job signatures are still Ed25519 (the [CNSA 2.0](develop/design/post-quantum.md) interim) until the protocol has a post-quantum signature. |

## Ansible pipes through the agent (Go agent)

| | |
| --- | --- |
| Way in | A signed `ansible.session` job opens a session (at most 60 min); in it labdex opens byte pipes that the agent connects to `127.0.0.1:<ssh_port>` on its host, and nowhere else. |
| Who can use it | Only labdex, in the process that holds the agent's link, through a signed job, on a host whose `agent.conf` allows `ansible` and whose agent an administrator switched `ansible` on for. sshd still authenticates every connection. |
| What it can do | Whatever sshd lets the SSH user do. labdex logs in as `labdex-ansible` with certificates of its own, per run and per host, valid for at most an hour and only from `127.0.0.1`; with become switched on for the host (at both ends), that is full root. The host's sudo rule for `labdex-ansible` is the gate for become: labdex's own switch is only an inventory variable (`ansible_become: false`), which a play's or task's `vars` can override, so a host without become must have no sudo rule for `labdex-ansible`. |
| Guards | Fixed address and port in the agent; at most 4 pipes per session and 8 in all; pipes close on session end, expiry, a dropped link or revoke; audit lines for every session and pipe (bytes, never content); sshd's own log. |
| Left | labdex holds every key (job signing, SSH CA, vault), so a compromised labdex is root on every host with become. Hardening and backups: [Ansible through the agent](develop/design/ansible-through-the-agent.md#5-risks). |

## SSH keys through the agent (Go agent)

| | |
| --- | --- |
| Way in | A signed `ssh_keys.apply` job makes the agent run its own program as root (one fixed sudo line through `systemd-run`) with the wanted keys on stdin. `ssh_keys.report` does the same, read-only, for every login user's key fingerprints. |
| Who can use it | Only labdex administrators: the job is built from the keys and grants in labdex, and the generic job API refuses it. On a host whose `agent.conf` allows `ssh_keys` and names `ssh_users`, and whose agent an administrator switched `ssh_keys` on for. |
| What it can do | Decide which public keys may log in as the users in `ssh_users`, by writing `/etc/ssh/labdex/<user>.keys` and `<user>.break-glass`. With `--ssh-keys-only` that is everyone who can log in as those users. Never a user outside `ssh_users`, never a home folder, never a key with options. |
| Guards | The root side verifies labdex's signature on the job itself, against the job-signing key and agent id that `install.sh` pinned as root in `/etc/labdex-agent/hub.json` (`labdex-agent pin-hub`), and refuses a job older than the last one it applied, so the agent's own user can pass a job on but can't make one up or replay an old one. It reads `ssh_users` and `allow` from root-owned `agent.conf` itself; strict key checks at both ends; `/etc/ssh/labdex` must be root's and not writable by others; files replaced at once; files opened without following links; an apply never removes a break-glass key; audit in labdex for every key, grant, break-glass key and apply, and in the agent's log. labdex keeps only public keys; a break-glass private key it makes is shown once and not stored. |
| Left | A compromised labdex (or its job-signing key) can put its own key on every host with `ssh_keys` on, as any user in `ssh_users`. Keep `root` out of `ssh_users` unless needed, and keep the break-glass key offline. |

