# Design: revealing SOPS values

Status: **built, off by default.** It needs an operator to list files and put an age key in the
vault before anything shows.

## 1. Why

Some passwords are only needed when everything else is broken: a break-glass account for a host
whose normal sign-in (keys, SSO) doesn't work. A lab that keeps its infrastructure in git often
keeps those passwords in SOPS files there, next to the playbooks that set them. Reading one then
means a machine with the right age key and the `sops` CLI, which is exactly what may be out of
reach during a lockout. labdex already syncs that repository and has a sealed vault, an audit
history and a reveal flow, so it can show one value when an administrator needs it.

## 2. What it does

- **Opt-in per file, outside the UI.** `LABDEX_SOPS_REVEAL=home:ansible/breakglass.sops.yaml,…`
  lists the files (site and path in its repository). Nothing else in the repository can be read
  this way, and nobody signed in to labdex can widen the list. Empty: the API answers 404 and the
  Vault page shows nothing.
- **A key of its own, in the vault.** The age private key lives in the KV vault
  (`LABDEX_SOPS_REVEAL_KEY_REF`, default `vault:labdex/sops-reveal#age_key`). After a restart the
  vault is sealed, so no value can be revealed until an administrator unseals it. The key should
  be a recipient of the listed files only (a `creation_rules` entry in `.sops.yaml` for those
  paths), never a key that opens the whole repository or a cluster's secrets, so a compromised
  labdex leaks only the break-glass values.
- **Administrators, browser sessions, step-up.** Only administrators, only from a browser
  session (no API tokens, no forward-auth header sessions). Before a reveal: the labdex password
  in the last 5 minutes, or, for accounts that sign in with OIDC and have no labdex password, a
  provider sign-in in the last 5 minutes. That sign-in asks the provider for `prompt=login` and
  `max_age=0`; if the ID token's `auth_time` is older than 5 minutes, it doesn't count.
- **One value at a time.** The Vault page lists the encrypted keys of each file (key names are
  readable in a SOPS file). Reveal or copy fetches one value, which hides itself after 30
  seconds.
- **At the synced commit.** Values come from the site's last synced commit, so what's revealed
  is what's on the branch labdex follows, and the history names the commit.
- **Audited, never logged.** Every reveal and every refusal is written to the history: who, from
  where, which file and key, which commit. The value never is, and neither the key nor the value
  touches the disk outside a private temporary folder that is removed right after `sops` runs.
  `sops` runs with only that key (no `SOPS_*`, cloud or Vault variables from labdex's
  environment).

## 3. What it needs

- The `sops` CLI in the image (`ANSIBLE=1` or `TOFU=1` builds have it).
- The site's git source set up and synced.
- An age key pair made for this, its public key added as a recipient of the listed files, its
  private key saved in the vault at the reference above.

## 4. Crypto

The age key is whatever the repository uses: X25519, or the hybrid ML-KEM-768 + X25519 `age1pq`
keys of age 1.4 and SOPS 3.13. Neither is CNSA 2.0 (ML-KEM-1024); a repository that follows CNSA
records that as a dated exception, as it does for SOPS in general. The vault's own encryption is
covered by the vault's design.

## 5. Not done (yet)

- A notification (Discord, mail) on every reveal. The history has it; a push would make a reveal
  hard to miss.
- Rights narrower than "administrator" (`secret:apply` on a path such as `sops/<site>/…`).
- Values from SOPS files that aren't YAML or JSON (dotenv, INI, binary).
