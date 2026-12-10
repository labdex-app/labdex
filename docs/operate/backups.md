# Backups

The `backup` module exists from the first start and backs up daily to
`/data/backups`. Each backup holds a database snapshot and the inventory YAML as
`.tar.gz`, always encrypted with AES-256-GCM. Targets: a folder (local or NFS) or S3
(AWS, MinIO, Garage). Retention is a number of backups.

**How a backup is encrypted**

- **To the vault** (default, no passphrase set on the module): labdex makes a key pair when
  the [vault](../guide/vault.md) is set up (or first unsealed after an upgrade). Backups are
  encrypted to its public half, so they run while the vault is sealed. The private half is
  wrapped with the vault's master key and travels in each backup's header, so the **vault
  passphrase, as it was when the backup was made**, opens it. Keep old passphrases as long as
  you keep backups made with them.
- **With a passphrase of its own** (the module's *Own encryption passphrase*): scrypt and
  AES-256-GCM. That passphrase is a secret setting, so it lives in the vault, and backups wait
  for the vault to be unsealed.
- Until the vault is set up and with no passphrase, backups are refused. *Write unencrypted
  backups* (folder only) allows them; not recommended.

Backups from 1.26 and older open as before.

Keep the vault passphrase and `secret.key` somewhere else (password manager, offline).

```sh
labdex backup check labdex-backup-20261023-020000.tar.gz.enc   # asks for the vault passphrase
labdex backup restore FILE --inventory-only       # just the inventory, the server may run
labdex backup restore FILE                        # the whole database: stop the server first
```

Every backup carries a portable `database.json`, so it restores into SQLite or
PostgreSQL alike.
