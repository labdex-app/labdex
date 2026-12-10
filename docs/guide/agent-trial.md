# A first agent, read-only

Try the [agent](agent.md) on one host before you roll it out. Use a VM that nothing depends on,
and leave the writes off: the agent then only reads, and you can take it all back with one command.

## Before you start

- **The host:** Debian 12 or newer, Ubuntu 22.04 or newer, Fedora or RHEL 9, amd64 or arm64, with
  systemd. The command installs the Go agent, which needs no Python; for the
  [Python agent](agent.md#the-python-agent) the host needs Python 3.11 or newer. A VM or a
  container with systemd will do. Take a snapshot first if it is a VM.
- **labdex:** reachable from the host over `https://`, with this host in the inventory. If its
  certificate is from your own CA, copy that CA's certificate to the host for `--ca-file`.
- **A reverse proxy in front of labdex** must pass WebSockets through for `/api/agents/link`.
  For client certificates, set it up as in [Client certificates](agent.md#client-certificates)
  first, or set `LABDEX_AGENT_MTLS=optional` for the trial (a new install defaults to `required`).
- **Outgoing only:** the host opens one connection to labdex. Open no port on the host.

## Rehearse it first (optional)

With Docker on your computer and a labdex checkout, rehearse all of this in a throwaway
container with systemd, against a local labdex that requires client certificates:

```sh
cd backend && pip install -e ".[server]" && python tools/agent_rehearsal.py
```

It builds the Go agent first, so it needs Go too (or add `--agent python`). It installs read-only,
checks the link, the certificate and the read-only jobs, revokes, and uninstalls. It ends with
`all 15 checks passed`, or says what failed. It touches nothing outside the
container and a temporary folder.

## Install

1. In labdex, open the host, then the **Agent** tab, and choose **Enrol an agent**. Leave *run it
   as root* unticked. Copy the command; its token works once, for an hour.
2. On the host, download `install.sh` and read it. Then run the command, without `--allow` and
   without `--root`:

    ```sh
    curl -fsSLo install.sh https://lantern.example.net/api/agents/install.sh
    less install.sh
    sudo sh install.sh --url https://lantern.example.net --token lxe_… --sha256 …
    ```

3. It ends with `labdex agent installed and running as labdex-agent`.

## Check it

On the host:

```sh
systemctl status labdex-agent        # active (running)
labdex-agent health                  # "the hub answered … s ago"
sudo cat /etc/sudoers.d/labdex-agent # only ss and docker/podman ps: no apt, no shutdown
journalctl -u labdex-agent -n 20
```

In labdex, on the host's **Agent** tab:

- the agent is *linked* and *runs as* `labdex-agent`. Under the settings, every capability says
  *host doesn't allow*;
- under *certificate*, it says *used on this link* (if your proxy passes certificates);
- choose **Ping**, then **Facts**, then **Discover services**. Each one shows up under the jobs,
  and the discovery tables fill in. The ports also appear on the **Discovery** page (source `agent`);
- after a minute, the metrics show CPU, memory and `/`;
- **History** for the host lists the token, the enrolment and each job.

## What it changed on the host

| | |
| --- | --- |
| `/opt/labdex-agent/labdex-agent` | the Go agent |
| `/usr/local/bin/labdex-agent` | a link to it |
| `/etc/labdex-agent/agent.conf` | the hub's URL, writes allowed (none) |
| `/etc/sudoers.d/labdex-agent` | the read-only sudo rules |
| `/etc/systemd/system/labdex-agent.service` | the service |
| `/var/lib/labdex-agent/` | key, certificate, audit log, offline buffer (mode 0700) |
| user and group `labdex-agent` | no shell, no home |

With `--python`, `/opt/labdex-agent/labdex-agent.pyz` and its venv `/opt/labdex-agent/venv` take the
Go agent's place, and `/usr/local/bin/labdex-agent` is a two-line wrapper that runs it.

Packages are installed only if `sudo` was missing (with `--python`, also `python3`, or the
distribution's `cryptography` when PyPI can't be reached); the script says which.

## Take it back

```sh
sudo sh install.sh --uninstall --purge
```

This stops and removes all of the above. Then choose **Revoke** on the host's Agent tab, so the key
and certificate are dead in labdex as well. Revoking first works too: the agent stops at once and
stays stopped until you uninstall it.

## When something is wrong

| You see | Look at |
| --- | --- |
| `enrolment refused (403): unknown, used or expired enrolment token` | make a new token: each works once, for an hour |
| `the hub URL must be https://` | the URL in the command; labdex needs HTTPS for agents |
| the agent logs `no link to …` and keeps trying | the reverse proxy: WebSockets for `/api/agents/link` |
| `the hub wants a valid client certificate` | the proxy doesn't pass the certificate, while `LABDEX_AGENT_MTLS` is `required` |
| the service stopped with status 3 | labdex refused the agent (revoked, or root not allowed); `journalctl -u labdex-agent` says which |
| discovery notes `the sudo rule for ss is missing` | `sudo cat /etc/sudoers.d/labdex-agent`, and that the service has no `NoNewPrivileges` (see [What runs with privileges](agent.md#what-runs-with-privileges)) |
