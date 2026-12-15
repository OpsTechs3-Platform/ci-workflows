# ci-workflows delivery

Follows engineering standard r62.

This repository ships reusable workflows and their Python tools; it builds no artifact and deploys nothing. Staging: none.

## Hosted checks

- **Tier 1, PR gate.** The required [`ci-gate`](.github/workflows/ci.yml) job runs on every pull request. It compiles every tracked Python file, then runs the full unit suite in `tests/pr_policy`. Every PR runs every check, so no input needs to force a full rerun.
- **Tier 2, main guard.** The same [`ci-gate`](.github/workflows/ci.yml) workflow runs on every push to `main`.
- **Job limits.** Each job's `timeout-minutes` lives in its workflow file and is at most `max(3, ceil(p95 × 1.5))` minutes of that job's measured run time.

## Releases and pinning

- A release is a commit on `main`. Callers pin `uses: OpsTechs3-Platform/ci-workflows/.github/workflows/<file>@<full commit SHA>`, never a branch. A pinned commit never changes.
- If a release tag is added, it is never moved or reused.
- Callers adopt a change by opening a PR in their own repository that bumps the pinned SHA; their own `ci-gate` checks it.
- DEV promotion: none. Nothing here deploys; a caller's repin PR is the promotion step.

## Broken main (revert-first)

When `ci-gate` is red on `main`, revert the breaking commit through a Tier 1 PR within about 15 minutes, then fix forward with a test. A caller hit by a bad release repins the prior good SHA in its own PR; no caller is updated automatically.

## Flaky tests

The suite is local stdlib unit tests that make no network calls; two tests read today's UTC date and compute their expected results from it. There is no quarantine file; a flaky test is fixed or reverted.

## Deviations

| Rule | Reason | Review |
|---|---|---|
| Tier 3 full-suite schedule | Tier 1 and Tier 2 already run the whole suite (82 tests, under 1 s locally) on every PR and every push to `main`, so a schedule would check nothing more. | 2027-03-15 |
| Git-native change detection | Selecting affected tests would save under a second per run; running every test on every PR is simpler and checks more. | 2027-03-15 |
