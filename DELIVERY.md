# ci-workflows delivery

Follows engineering standard r63.

This repository ships reusable workflows and their Python tools; it builds no artifact and deploys nothing. Staging: none.

## Hosted checks

- **Tier 1, PR gate.** The required [`ci-gate`](.github/workflows/ci.yml) job runs on every pull request (`opened`, `synchronize`, `reopened`, `edited`). It compiles every tracked Python file, checks the PR title and body against the [PR template](.github/pull_request_template.md) with [`pr_format_check.py`](.github/scripts/pr_format_check.py), then runs every unit test through [`verify_ci_gate.py`](.github/scripts/verify_ci_gate.py). Every PR runs every check, so no input needs to force a full rerun.
- **Tier 2, main guard.** The same [`ci-gate`](.github/workflows/ci.yml) workflow runs on every push to `main`.
- **Job limits.** Each job's `timeout-minutes` lives in its workflow file and is at most `max(3, ceil(p95 × 1.5))` minutes. The sample behind it is in [`.github/ci-timings.json`](.github/ci-timings.json): `ci-gate` p95 0.12 min over 11 first-attempt runs, so its limit is 3 minutes. A measurement older than 35 days fails `ci-gate`; refresh it from the latest first-attempt runs at least monthly. A limit only goes down; raising one needs a new measurement and is never part of a fix PR.

## ci-gate enforcement

[`verify_ci_gate.py`](.github/scripts/verify_ci_gate.py) (standard library only) fails `ci-gate` when any check below fails. On pull requests it runs twice: once from the base commit (the rules being replaced) and once from the PR (the rules proposed); both must pass. The same holds for the PR format check.

- **Discover.** Test files are every tracked `tests/**/test_*.py` file, read from `git ls-files`. An untracked test file, a tracked `test_*.py` outside `tests/`, a tracked file under `tests/` that defines a `TestCase` but is not named `test_*.py`, or two test files with one module name fail.
- **Collect.** Native unittest IDs are collected from every file before any test runs. Import or load errors, a file with zero tests and duplicate IDs fail.
- **Execute exactly once.** Each file runs as its own suite. Every collected ID must start once and report one outcome; missing, extra or duplicate IDs fail even when the counts match. Failures, errors, unexpected successes and class or module fixture errors fail.
- **Skips.** Skip and expected-failure markers (static scan) and runtime skips fail unless the test ID is in `ALLOWED_SKIPS` in the verifier, with a reason. The list is empty. `load_tests` hooks are rejected because they can filter tests.
- **Isolate.** `time.sleep` and `asyncio.sleep` calls fail the static scan. At runtime, `time.sleep` from repository code, outbound IPv4/IPv6 `connect`, `connect_ex` and `sendto`, `socket.create_connection` and `socket.getaddrinfo` raise and are recorded, so a test that swallows the error still fails.
- **Bound.** Each file's wall time runs from import through module teardown; above 30 s fails (exactly 30.0 s passes). A 60 s hang guard per file stops a stuck test and names its file; the job limit above bounds the whole run.
- **Job limits.** Every job in the measured workflow must have an entry in `.github/ci-timings.json` and a `timeout-minutes` within the formula above.
- **Proof.** [`tests/pr_policy/test_ci_gate_guard.py`](tests/pr_policy/test_ci_gate_guard.py) holds passing fixtures and a deliberately failing fixture for each check, including duplicate-for-missing substitution and the exact 30 s boundary.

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
| Tier 3 full-suite schedule | Tier 1 and Tier 2 already run the whole suite (122 tests, about 3 s locally) on every PR and every push to `main`, so a schedule would check nothing more. | 2027-03-15 |
| Git-native change detection | Selecting affected tests would save a few seconds per run; running every test on every PR is simpler and checks more. | 2027-03-15 |
| PR feedback sample of 30 to 150 runs | The repository has 11 `CI` runs so far; `.github/ci-timings.json` records all of them. Re-measure once 30 first-attempt runs exist. | 2027-01-15 |
| Gate run from protected base logic | `pull_request` runs the PR's own workflow file, so a PR can change how `ci-gate` calls the scripts. The scripts also run from the base commit, and every change under `.github/` is critical and needs an independent review before merge. | 2027-03-15 |
| Regression budgets, confirmation sampling and drift alerts | No file is near the 30 s ceiling (slowest about 2 s) and the suite is about 3 s, so per-PR timing comparison would measure runner noise. The ceiling is enforced on every run. | 2027-03-15 |
