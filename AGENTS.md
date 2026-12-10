# Rules for coding agents

These rules are for AI coding agents (Claude Code, Codex, Copilot, ...) working on labdex.
Humans: see [CONTRIBUTING.md](CONTRIBUTING.md); the same rules apply to you in spirit.
`CLAUDE.md` imports this file.

## What this is

A small inventory for homelabs that treats zones and names as first-class, and generates what the rest of the lab needs (firewall aliases, DNS, Ansible inventory, DHCP, banners). The [README](README.md) says where things are and how to run it.

## Workflow

1. **Branch:** work on your own branch, never push to `main`. One topic per branch and pull request.
2. **Before you push**, run what CI runs and make it pass locally:
   - `cd backend && pip install -e ".[server,postgres,uptimekuma,test]" ruff`
   - `pytest -q`
   - `ruff check labdex tools tests`
   - `cd frontend && npm ci && npm run lint && npm run build`
   - `mkdocs build --strict` when you touched `docs/`
3. **Pull request:** open it as a **draft** and fill in the template
   (`.github/pull_request_template.md`). Link the issue.
4. **CI:** wait for the checks in `.github/workflows/`. Fix failures
   yourself. Never skip, disable or weaken a check or a test to get green.
5. **Done** means the task is complete, the checklist is ticked and the checks are green: then mark
   the pull request ready for review. Leave it a draft only while work is open or you are blocked,
   and say why in the description.
6. **Auto-merge** ([handbook decision 0017](https://github.com/bitsandbricks-ch/handbook/blob/main/decisions/0017-auto-merge-by-default.md)):
   once it is ready for review, turn on GitHub auto-merge with squash; GitHub merges it when
   **CI passed** and the required reviews are in. Nobody merges by hand. These stay manual, for the
   maintainer to merge, and you don't turn auto-merge on for them:
   - merges that deploy or publish to public production;
   - version pull requests (`mason bump`);
   - pull requests on keys, signing, sign-in, the plugin sandbox or the release workflows
     (`release.yml`, `image.yml`; the security paths in `.github/CODEOWNERS`);
   - handbook pull requests.
7. **Never** force-push to a branch someone else works on, and never push a tag. Versions,
   tags and releases are the maintainer's call.
8. Keep the pull request description current when you push more commits.

## Rules

- **Ask, don't guess.** Never make up facts about the project, its users or its author (features,
  history, numbers, names). Leave a `TODO` and ask instead.
- **No secrets** in code, commits, screenshots, logs or docs. Use example values (`example.com`).
- **Names:** the brand is written "BitsAndBricks". Public text names the author as "Mike" only.
- **Releases:** don't change the version or push tags; the maintainer releases with `mason bump` and `mason release tag`.
- **Workflows:** pin every action to a full commit sha with the version as a comment
  (`uses: actions/checkout@<sha> # v7.0.1`), keep `permissions` minimal, and never put
  `${{ github.event.* }}` text straight into a `run:` script (pass it through `env:`).
- **Dependencies:** add one only when it clearly pays for itself, and say why in the pull request.
- Write short comments that explain why, not what.
- Stay inside the repository. Ask before deleting files you didn't create.
- **Code owners:** `.github/CODEOWNERS` routes keys, signing, sign-in, the plugin sandbox and the release workflow to the security team. Point those changes out in the pull request.
- Development setup and more detail: [CONTRIBUTING.md](CONTRIBUTING.md).
