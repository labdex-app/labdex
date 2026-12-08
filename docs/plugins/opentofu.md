# OpenTofu stacks

The **OpenTofu stacks** integration runs the [OpenTofu](https://opentofu.org) stacks of an
infrastructure repository as they are. `tofu plan` is the plan, with every resource's before and
after, and `tofu apply` runs that same saved plan once it is approved. The stacks stay plain
OpenTofu: CI, a laptop and labdex all run the same code, so labdex is never the only way to apply
them.

Add it under **Plugins › OpenTofu stacks › Add**, in the site whose things the stacks make. Use one
integration per environment (`public-prod`, `public-test`, …), each with its own stacks,
credentials and [approval policy](../guide/plans.md#approval-policies).

## What it needs

- The `tofu` CLI in labdex: build the image with `docker build --build-arg TOFU=1 .` (a pinned
  OpenTofu, checked against the release's checksum). *Check setup* says what's missing.
- The repository: from git (a read-only deploy key, and the git server's host keys so they are
  checked) or a folder mounted into the container.
- **Stacks**: the folders that are each one `tofu apply`, such as `tofu/stacks/cloudflare-dns/prod`.

## Settings

| Setting | |
| --- | --- |
| Stacks | Stack folders in the repository |
| Environment | `KEY=value` lines for every run, e.g. `TF_HTTP_USERNAME=labdex`. Not for secrets |
| Secret environment | `KEY=value` lines with credentials: `CLOUDFLARE_API_TOKEN=…`, `TF_HTTP_PASSWORD=…`, `TF_ENCRYPTION=…`. Stored encrypted and masked in every log |
| SOPS age key | For stacks that read SOPS files with the `carlpett/sops` provider |
| Allow plans that destroy or replace | Off by default: such a plan can be reviewed but not applied |
| tofu command | `tofu` unless it lives elsewhere |

`PATH`, `HOME`, `TF_CLI_CONFIG_FILE`, `TF_PLUGIN_CACHE_DIR` and `TF_DATA_DIR` can't be set: they
would change which program or configuration runs. `TF_*`, `AWS_*`, `CLOUDFLARE_*` and `SOPS_*`
variables of the labdex container itself are not passed on, so a run only sees what its
integration gives it.

State stays where the stack's `backend` block says (GitLab's http backend, S3, …). labdex keeps no
state, only the plan file between plan and apply.

## Plan and apply

*Plan and apply* pulls the repository, then for each stack runs `tofu init` (with
`-lockfile=readonly` when the stack commits its `.terraform.lock.hcl`, so providers stay pinned)
and `tofu plan -out`. Each resource that changes is one line of the plan, with its before and after;
values OpenTofu marks sensitive show as *(sensitive)*. A stack with nothing to change adds nothing,
so on a schedule the action is the drift check. Plans always need an approval.

The apply runs the saved plan file of each stack and refuses when:

- the repository moved to another commit since the plan;
- the plan file is gone or changed since the review (labdex compares its SHA-256);
- some changes of a stack were unticked: a tofu plan applies whole;
- it destroys or replaces anything while *Allow plans that destroy or replace* is off.

Plan files can hold secrets: they are written with mode 0600 in the integration's data folder and
deleted after the apply.

## With merge requests

The handbook way is *plan in the merge request, apply after merge*. Keep `tofu plan` in CI on
merge requests, and point this integration at the main branch: after a merge, *Plan and apply*
shows the plan again in labdex and applies it after your approval, inside a change window if the
policy has one.
