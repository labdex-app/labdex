# Ansible and features

Features are a tree (`server` → `server.packages` → `server.packages.pve`) with
variables and playbooks or roles. Hosts get features; variables merge root to leaf,
then the host's own variables. Making `kube.cluster.oak` makes `kube` and `kube.cluster`
too when they don't exist yet (empty, ready for their own variables), in the UI, the API
and a YAML import.

```yaml
features:
  - {path: server, vars: {ntp: 10.10.3.253, pkgs: [vim, curl]}}
  - {path: server.packages, playbooks: [playbooks/packages.yml]}
  - {path: kube, vars: {version: v1.30.6}, roles: [k3s]}
  - {path: kube.cluster.oak, vars: {version: v1.31.2, vip: 10.10.128.10}}
hosts:
  - name: srv-vm-k3s-01
    features: [server.packages, kube.cluster.oak]
    vars: {k3s_role: server}
```

The **Ansible runner** applies features from a folder or a git repository: playbooks,
then roles, ancestors first, each limited to the hosts that have the feature.
`--check --diff` is the plan, the real run happens on apply. Per host it can apply
the host's features, run a command or install packages.

Variables can point at a secret instead of holding it: `{$secret: grafana-admin}`.
The value is filled in only while Ansible runs and is masked in logs. Files encrypted
with `ansible-vault` work with the vault password setting; see
[Templates and Ansible Vault](../operate/templates.md).

The same variables and `feature_<path>` groups are in the Ansible inventory export,
so your own `ansible-playbook` runs see them too.

## A repository's playbooks as they are

*Run a playbook* runs any playbook of the repository the way you would by hand, so labdex is never
the only way to run it:

| Setting | |
| --- | --- |
| Inventory for playbook runs | `labdex` (generated), `repository` (the repository's own), or `both` (labdex's first, the repository's after it, so it wins) |
| Repository inventories | e.g. `ansible/inventory/home` |
| Repository ansible.cfg | e.g. `ansible.cfg`; *Check SSH host keys* still decides host key checking |
| Galaxy requirements | e.g. `ansible/requirements.yml`, installed once per version of the file |
| Playbook folders | only playbooks in these folders can run |
| SOPS age key | for SOPS files read with `community.sops` (the image has `sops` with `ANSIBLE=1`) |

The plan is `--check --diff` at the repository's current commit, and the diff is what you approve.
Playbook runs always need an approval, and name their hosts or groups (`--limit`) unless you turn
that off. The apply refuses when the repository moved since the plan. Use one integration per
environment, each in its site with its own inventory, credentials and approval policy.

### Runs are confined

A playbook, its `ansible.cfg`, an inventory script or a lookup runs code on the labdex machine. So
`ansible-playbook` starts locked with Landlock (`LABDEX_PLUGIN_SANDBOX`, as for the plugin sandbox):
it reads the system, Python, the plugin and roles, and writes only the repository, the run's own
temporary folder and the account's `~/.ansible/tmp`. labdex's `secret.key`, database, backups and
agent keys are out of reach, and the run's environment holds only the basics, `ANSIBLE_*` and what
the integration gives it. A playbook that writes local files writes them into the repository.
Without Landlock in the kernel the job log says so; `LABDEX_PLUGIN_SANDBOX=strict` refuses to run.
The *Folder* and *Connection* settings are for administrators only. *Connection: local* manages
the labdex machine itself, so such a run is not confined to its folders (only its environment is
cleaned) and the job log says so; a host with `ansible_connection: local` in a repository's
inventory is still confined.
