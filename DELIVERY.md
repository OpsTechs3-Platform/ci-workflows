# ci-workflows delivery

Follows engineering standard r63.

This repository ships reusable workflows and their Python tools; it builds no artifact and deploys nothing. Staging: none.

## Hosted checks

- **Tier 1, PR gate.** The required [`ci-gate`](.github/workflows/ci.yml) job runs on every pull request, including drafts (`opened`, `synchronize`, `reopened`, `edited`, `labeled`, `unlabeled`). A label change starts a fresh run, so a review label toggle re-reads the critical-review verdict under the live policy. A ready transition alone changes no tested input and starts no duplicate run. PR and dispatch runs cancel older runs for the same PR. It compiles every tracked Python file, checks the PR title and body against the [PR template](.github/pull_request_template.md) with [`pr_format_check.py`](.github/scripts/pr_format_check.py), then runs every unit test through [`verify_ci_gate.py`](.github/scripts/verify_ci_gate.py). Every PR runs every check, so no input needs to force a full rerun.
- **Tier 2, main guard.** The [main fast guard](.github/workflows/main-fast.yml) compiles tracked Python files and runs the offline critical review and policy refresh tests on pushes to `main`. A newer push cancels the previous guard. Policy refresh runs independently for each policy push.
- **Job limits.** Each job's `timeout-minutes` lives in its workflow file and is at most `max(3, ceil(p95 × 1.5))` minutes. The sample behind it is in [`.github/ci-timings.json`](.github/ci-timings.json): `ci-gate` p95 0.12 min over the 6 first-attempt `pull_request` runs of merged PRs (push runs are not part of the sample), so its limit is 3 minutes. A measurement older than 35 days fails `ci-gate`; refresh it from the latest first-attempt PR runs at least monthly. A limit only goes down. Raising one takes two PRs: first a reviewed re-measurement, then the limit change, because `ci-gate` caps every limit at the base commit's measurement.

## Critical review

For PRs, [ci-gate](.github/workflows/ci.yml) resolves the target branch tip and reads both the [checker](.github/critical-review.py) and [policy](.github/critical-paths.json) there before running PR code. A changed checker or policy since the tested merge base requires a fresh merge. A moving policy ref, incomplete file list or API error fails the check. The remaining checks run even when a verdict is missing.

For [critical changes](AGENTS.md#critical-paths), the independent reviewer checks the full diff and confirms that all other required checks passed at the current head. Post a standalone line `VERDICT: GO <full head SHA>` or `VERDICT: NO_GO <full head SHA>` in a PR comment from a configured reviewer account. After a new verdict, rerun the failed job once to read it. The newest listed verdict decides. A malformed line or NO_GO blocks merging. Only the checker can carry an older GO forward, when every changed critical path has the same mode and blob at both revisions or is absent from both. Renames include the old path. Unlisted changes need no verdict.

Workflow edits always require a manual check for an independent GO naming the exact current head before enabling auto-merge, because PRs supply their workflow YAML. All merges still require green CI.

On policy or checker pushes to main, [policy refresh](.github/workflows/policy-reeval.yml) requests a new CI run for each open PR lacking current evidence, including drafts. Only policy refresh dispatches can check a draft. The dispatch checks the PR branch, head and both merge parents before running the same gate. Forks cannot be dispatched here. If refresh reports a failure, require a fresh PR run before merging.

## ci-gate enforcement

To reproduce a failure locally, see the [commands for the full test gate, a single test file and the PR format check](AGENTS.md#commands).

[`verify_ci_gate.py`](.github/scripts/verify_ci_gate.py) (standard library only) fails `ci-gate` when any check below fails. On pull requests it runs twice: once from the base commit (the rules being replaced) and once from the PR (the rules proposed); both must pass, and both read the base commit's timing measurement. The same two runs apply to the PR format check.

- **Discover.** Test files are every tracked `tests/**/test_*.py` file, read from `git ls-files`. An untracked test file, a tracked `test_*.py` outside `tests/`, a tracked file under `tests/` that defines a `TestCase` but is not named `test_*.py`, or two test files with one module name fail.
- **Collect.** Native unittest IDs are collected from every file before any test runs. Import or load errors, a file with zero tests and duplicate IDs fail.
- **Execute exactly once.** Each file runs as its own suite. Every collected ID must start once and report one outcome; missing, extra or duplicate IDs fail even when the counts match. Failures, errors, unexpected successes and class or module fixture errors fail.
- **Skips and filters.** Skip and expected-failure markers (static scan, import aliases resolved) and runtime skips fail unless the test ID is in `ALLOWED_SKIPS` in the verifier, with a reason. The list is empty. Any module-level `load_tests` (function, assignment or import) and star imports fail the static scan, and a module that has `load_tests` after import fails before its tests are loaded.
- **Isolate.** `time.sleep` and `asyncio.sleep` calls fail the static scan, aliases included. At runtime, during import and tests, `time.sleep` and `asyncio.sleep` from repository code, outbound IPv4/IPv6 `connect`, `connect_ex` and `sendto`, `socket.create_connection` and `socket.getaddrinfo` raise and are recorded, so a test that swallows the error still fails.
- **Bound.** Each file is imported afresh and its import is timed; its run is timed from the first test to module teardown. The two intervals are summed, and a total above 30 s fails (exactly 30.0 s passes). A 60 s hang guard covers the import and, separately, the run, and names the file; the job limit above bounds the whole run.
- **Job limits.** Every job in the measured workflow must have an entry in `.github/ci-timings.json` and a `timeout-minutes` within the formula above, and on PRs within the base commit's measurement too; a job the base never measured (new or renamed) gets the 3-minute floor. A stale base measurement passes only when the PR adds a newer sample. The workflow parser accepts only block-style jobs (ids at two spaces, plain keys at four, comments allowed); duplicate jobs or job keys and any other syntax under `jobs:` fail.
- **Proof.** [`tests/pr_policy/test_ci_gate_guard.py`](tests/pr_policy/test_ci_gate_guard.py) holds passing fixtures and a deliberately failing fixture for each check, including duplicate-for-missing substitution and the exact 30 s boundary.

## Releases and pinning

- A release is a commit on `main`. Callers pin `uses: OpsTechs3-Platform/ci-workflows/.github/workflows/<file>@<full commit SHA>`, never a branch. A pinned commit never changes.
- If a release tag is added, it is never moved or reused.
- Callers adopt a change by opening a PR in their own repository that bumps the pinned SHA; their own `ci-gate` checks it.
- DEV promotion: none. Nothing here deploys; a caller's repin PR is the promotion step.

## Broken main (revert-first)

When `main-fast` is red, check the span since the last green guard, including any cancelled runs. Revert the breaking commit through a Tier 1 PR within about 15 minutes, then fix forward with a test. A caller hit by a bad release repins the prior good SHA in its own PR; no caller is updated automatically.

## Flaky tests

The suite is local stdlib unit tests that make no network calls; two tests read today's UTC date and compute their expected results from it. There is no quarantine file; a flaky test is fixed or reverted.

## Deviations

| Rule | Reason | Review |
|---|---|---|
| Tier 3 full-suite schedule | Tier 1 runs the whole suite (about 5 s locally) on every PR. There is no separate integration or end-to-end suite. Until a schedule is added, only the fast guard checks merged commits and there is no daily full run on main. | 2027-03-15 |
| Git-native change detection | Selecting affected tests would save a few seconds per run; running every test on every PR is simpler and checks more. | 2027-03-15 |
| Regression budgets, confirmation sampling and drift alerts | No file is near the 30 s ceiling (slowest about 4 s) and the suite is about 5 s, so per-PR timing comparison would measure runner noise. The ceiling is enforced on every run. | 2027-03-15 |

## Known gaps

| Gap | Effect until closed | Owner | Due |
|---|---|---|---|
| `ci.yml` is not run from the base branch | `pull_request` runs the PR's own workflow file, so a PR can change how `ci-gate` calls the scripts. The scripts and timings also come from the base commit, and every change under `.github/` needs an independent review before merge. Closes when a base-only workflow runs the gate. | Repository lead | 2027-01-31 |
| PR timing sample below 30 runs | `.github/ci-timings.json` holds 6 first-attempt PR runs. Re-measure when 30 exist. | Repository lead | 2027-01-15 |
