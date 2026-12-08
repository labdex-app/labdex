# OpenTofu stacks

A [labdex](https://github.com/labdex-app/labdex) plugin. Runs the OpenTofu stacks of an
infrastructure repository as they are: `tofu plan` is the plan, with every resource's before and
after, and `tofu apply` runs that same saved plan after review. State stays in the stack's own
backend; credentials come from the vault as environment variables.

**Version** 0.1 · **Works with** labdex >=1.26 · **Plugin id** `opentofu`

> [!WARNING]
> Built with AI, for home labs only: labdex and its plugins were written largely with an AI
> coding assistant (Claude), directed and reviewed by a human. They haven't had an independent
> security audit and may contain security problems. Run them on a trusted home network.
> This first version has been tested against a fake `tofu`, not yet against real stacks.

Needs labdex built with `--build-arg TOFU=1`. See *Plugins › OpenTofu stacks* in the labdex docs.
