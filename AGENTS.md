# ci-workflows

## Project facts

- Repository: `OpsTechs3-Platform/ci-workflows` (public). Board: private, not linked.
- UI project: no. Environment: CI only; nothing here deploys.
- Lead thread: Skill Owner. [Release plan](https://github.com/OpsTechs3-Platform/ci-workflows/milestones).
- Links: [Delivery](DELIVERY.md) (checks, pinning, rollback), [PR lane policy](PR-POLICY.md). The engineering standard and the project-delivery-orchestration skill are private; this file states the rules contributors must follow.

## Purpose and goal

Reusable GitHub Actions workflows and the stdlib Python tools they run: preset label sync, PR hygiene reports, conflict labels and PR lane admission. Caller repositories pin a commit of this repository and run these workflows with their own token. The goal is one shared, auditable implementation that any repository can adopt without copying code.

## Architecture and single sources

- [PR-POLICY.md](PR-POLICY.md) owns the lane policy, events, permissions and rollout steps; [labels.json](labels.json) owns the preset label catalog and size ranges.
- Each caller owns its lanes and path globs in the CI settings file of its own repository (see PR-POLICY.md); this repository never holds a caller's settings.
- Writer jobs use only default-branch code and settings and never check out PR code.
- Where this file and the code or configuration disagree, the code wins; fix this file in the same PR.

## Commands

No setup, build or dependencies: Python 3 standard library only.

- Full test suite (`ci-gate` runs it after compiling every tracked Python file): `python3 -I -B -m unittest discover -s tests/pr_policy -p "test_*.py"`
- One test file: `python3 -I -B -m unittest discover -s tests/pr_policy -p test_hygiene.py`

## Coding rules

- Python uses the standard library only, so callers need no install step and no third-party code runs with their token.
- Pin every third-party action to a full commit SHA with its version in a comment (for example `actions/checkout@<sha> # v7.0.1`); tags can move, a SHA cannot.
- Grant each job the fewest permissions it needs and set `persist-credentials: false` on checkouts.
- Set `timeout-minutes` on every job to at most `max(3, ceil(p95 × 1.5))` minutes, where p95 is the job's measured run time; a limit only goes down, and raising one needs a new measurement.
- Never retry, skip or weaken a test to get green; fix the cause or revert.
- This repository is public: no secrets, personal emails, private hostnames, IP addresses, local paths or private project, board or repository names in code, tests, docs, commit messages or PR text.

## Critical paths

A change is critical when it touches `.github/workflows/`, the root Python tools or `labels.json` (they run as CI and release gates in caller repositories); when it deletes, skips or weakens a test; or when it makes previously private material public. A critical change gets one independent review at the exact head and merges only with that review and a green `ci-gate`. Any other change (for example docs, added tests or refactors) merges on a green `ci-gate` with no review.

## Data safety and privacy

The tools read PR metadata and labels through the caller's token and keep no data of their own. Secrets stay in callers' GitHub secrets; never echo tokens or write them to files or logs.
