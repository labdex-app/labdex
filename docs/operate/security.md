# Security

## Deploying

- Put labdex behind a reverse proxy over HTTPS. Cookies are Secure whenever the request came
  over HTTPS: list the proxy in `LABDEX_TRUSTED_PROXIES` so its `X-Forwarded-Proto` counts, or
  set the public URL (Settings › General). `LABDEX_COOKIE_SECURE=true` forces it.
  SSO headers are only trusted from `LABDEX_TRUSTED_PROXIES`.
- The container runs as an unprivileged user with a read-only root filesystem; only
  `/data` is writable.
- Give every integration its own least-privilege API user or token.
- Set up the [vault](../guide/vault.md) right after the first sign-in: secret settings and
  backups need it. Keep its passphrase and `secret.key` apart from the backups.

## What labdex does

- Passwords are hashed with scrypt; sign-in is throttled after 5 failures per user
  and client address (the real client behind a trusted proxy) and 20 per user overall.
  Passwords copied from examples (`change-me-please` and the like) are refused. The
  administrator made from `LABDEX_ADMIN_PASSWORD` changes it at the first sign-in.
- **Two-factor sign-in** (TOTP, any authenticator app) is required for administrators who
  sign in with a password (`LABDEX_MFA=admins`, the default; `everyone` asks it of all). Each
  code works once; ten recovery codes, each once. A lost phone: another administrator resets
  it (*Users*), or `labdex user reset-mfa NAME`. With OpenID Connect or an SSO proxy, the
  provider's own second factor counts: require it there.
- API tokens are stored hashed, expire (90 days unless you pick 30 or 365), can be read-only,
  and reveal vault secrets only when made with *may reveal secrets*.
- Sessions live on the server: signing out ends the session for real, *Account › Sign out
  everywhere else* ends the others, and a password change or reset ends them too.
- Session cookies are HttpOnly and SameSite=Strict; every write needs the header
  `X-Requested-With: labdex`, so other sites can't post to labdex. A strict
  Content-Security-Policy, no framing.
- Secret settings (an API token typed into an integration, a notification channel's password)
  go into the vault under `labdex/…`, and the setting keeps only a reference. Values typed in
  before 1.27, encrypted with `secret.key`, move there at the next unseal. Secrets are never
  returned by the API and are masked in job logs.
- A save that changes where a kept secret goes (an integration's URL or hosts, a host's
  address or variables, a feature's playbooks) needs `secret:apply` on that secret, like
  pointing at it for the first time.
- The [vault](../guide/vault.md) is sealed after every start: its master key is
  wrapped with a passphrase that labdex never stores (scrypt, AES-256-GCM, a key per
  version), so a backup or a copy of the database alone opens nothing. Every reveal is
  in History.
- Every change is in History with who, when and what.
- Plugins are checked (manifest, version range, signature) before any of their code
  runs; a plugin whose files no longer match its signature isn't loaded.
- Backups are always encrypted (AES-256-GCM): to the vault's backup key (ECDH P-384), so the
  vault passphrase opens them and they run while it's sealed, or with a passphrase of their
  own (scrypt N=2^17). Checked before a restore.

See the [security review](security-review.md) for what was checked before 1.0.

## Verifying a release

Release images and archives are signed with cosign, keyless, from the release
workflow, and come with an SPDX SBOM:

```sh
cosign verify ghcr.io/labdex-app/labdex:1 \
  --certificate-identity-regexp 'https://github.com/labdex-app/labdex/.github/workflows/release.yml@refs/tags/v.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
cosign verify-blob labdex-1.0.0.tar.gz --bundle labdex-1.0.0.tar.gz.bundle \
  --certificate-identity-regexp 'https://github.com/labdex-app/labdex/.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Reporting a problem

Please report security problems privately through GitHub's *Report a vulnerability*
on the repository, not in a public issue. What's supported, what happens after a report and
what doesn't count: [SECURITY.md](https://github.com/labdex-app/labdex/blob/main/SECURITY.md).
