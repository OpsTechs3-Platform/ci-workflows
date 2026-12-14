# PR label hygiene

Publish the Python tools and `labels.json` at the release root and the reusable
workflows under `.github/workflows/`. Each caller pins the release commit
and uses its own repository token.

1. Sync the preset catalog on the default branch and schedule it daily.
   Sync needs issues write. It creates and updates presets and reports
   extra labels without deleting them.
2. Call PR hygiene on `pull_request_target` with contents and pull requests
   read. The report uses trusted default-branch settings and generated-file
   attributes. It reads changed paths and reports missing, stale and unknown
   labels without changing the PR. Every matching lane counts, including
   both sides of a rename. A bare `*` supplies the fallback.
3. On pushes to the default branch and hourly, grant the separate conflict
   scan pull requests write. It adds `needs-rebase` on known conflicts,
   removes it on confirmed clean merges and leaves unknown states alone.
   Open drafts are included. Only authors declare preview and budget labels.

The [catalog](labels.json) owns label definitions and size ranges. Each caller
repository selects lanes and path globs in its `.github/ci-settings.json`.

## Rollout

1. Ship the dispatchable check and workflows with `comment_id` null in
   `.github/lane-state.json`. Run label sync on the default branch. It
   creates and updates presets and reports extra labels for manual cleanup.
   Schedule it daily.
2. Dispatch Reconcile PR lanes on the default branch with `migration=dry-run`.
   Inspect the proposed labels. Each changed path, including the old path
   of a rename, contributes every matching `lane_paths` glob. A bare `*`
   supplies the fallback. The mapping covers the selected preset `lanes`.
3. Dispatch `migration=apply` with the repository's merged rollout PR number
   in `rollout_pr`. This reconciles labels on open PRs, including drafts,
   and verifies them against changed files. Resolve unknown labels and
   repeat if verification fails. Actions posts two comments on the merged
   PR. The first freezes the verified ready PR numbers, head SHAs and
   latest ready or reopen event IDs. The second holds mutable writer state
   and starts inactive.
4. Review the snapshot against the apply log. Commit the printed JSON
   binding in `.github/lane-state.json` through a reviewed change. It pins
   `rollout`, `snapshot_id`, the snapshot body’s `sha256` and the separate
   writer `comment_id`. Binding alone leaves enforcement off. Run
   `migration=activate` on the default branch. The serialized job checks
   the merged PR, comment ownership, association and digest, repeats
   migration and readback, then verifies the snapshot again before saving
   the active ledger. A failed readback leaves the policy inactive.
   Only matching entries from both verifications keep their slots. A new
   head or ready cycle loses the exemption even in the same second.
5. Inspect the activation run and the writer comment's `active` flag.
   Keep both comments intact. A missing writer comment fails closed.
   To disable enforcement, revert the binding through a reviewed change.

## Events and permissions

- The lane writer on `pull_request_target` uses default-branch code, settings and
  generated-file attributes. Call it at open, push, reopen, edit, label
  changes and ready transitions. Base pushes and hourly runs also repair
  labels. The separate hygiene scan checks conflicts. Grant contents read, pull requests write
  and Actions write. Never check out a PR in a writer job.
- Call promotion on `pull_request` closed and converted-to-draft events and
  every 15 minutes. A read-only job bundles trusted policy. The writer
  receives only pull requests write and Actions write. Both workflows
  serialize all lane changes in the same repository concurrency group.
  Every pass checks overflow and waiting drafts, including incomplete
  writes from previous runs. Failures are reported by PR after other lanes
  have had a chance to advance.
- Each ready PR counts in every lane it touches. A missing lane reserves
  capacity in all lanes until repaired. The default `lane_cap` is 3.
  The writer counts durable ready and reserved entries. It keeps the
  slot after list acknowledgement, across missing list rows and stale
  draft reads. Closure, merge or confirmed draft conversion releases it.
  Closure requires agreement between the individual PR, open list and
  latest lifecycle event. A conflict preserves the slot and exemption
  and stops promotion for the pass. Other per-PR failures are isolated.
- On the next pass a confirmed draft releases an interrupted reservation
  and competes in normal waiting order if it still has the marker. A
  push to a reserved PR repairs only that PR. Before saving a new head,
  classify its current paths and check the head again. A damaged ledger
  stops the writer and gate. Restore the last validated state from the
  comment history before resuming. Never reset the serial.
- Before a readiness write or admission label repair, the writer saves the
  PR number, head, lanes, a monotonic transition ID and an empty run ID.
  Human ready events also receive a fresh binding. The writer dispatches
  `pr_workflow` on the same-repository branch with `pr`, `head` and
  `transition`. Set the dispatch run name to `Lane PR {pr} transition
  {transition}`. Only a matching Actions run confirms dispatch. Scheduled
  passes recover unconfirmed runs and replace unsuccessful completed
  checks on ready PRs. A retry can dispatch twice when readback lags.
- Parking and rollback also dispatch CI. A fork branch cannot identify
  a ref in the caller's repository. Fork drafts stay queued. A branch must
  contain the dispatchable workflow. A failed promotion dispatch restores
  the draft and its waiting label. The next pass retries unfinished work.
- The PR check verifies admission before expensive jobs and again at the
  gate. It validates dispatch inputs, branch, head and merge parents.
  The last step requires an open ready PR at that head and an Actions run
  attempt started strictly after the latest ready event. Equal timestamps
  and a timeline ending in conversion fail closed. After activation, the
  latest transition, lifecycle event and recorded run ID must all match.
  Drafts cannot pass the partial gate.
- Only authors declare `preview`, `context-increase` and `ci-budget-increase`.
  CI verifies the configured host or an actual budget increase. A CI
  exception needs Why or Reason, Cost and one Expires date within the
  base budget's `exception.max_days` window. Until both revisions have the
  configured CI budget file, CI budget declarations fail.
  Process-label authorship remains indistinguishable for agents sharing
  one App identity.

## Public repositories (no `pull_request_target`)

Public repositories that avoid `pull_request_target` can adopt the policy with
read-only PR reporting and default-branch/scheduled reconciliation:

- Call `pr-hygiene-report.yml` on `pull_request` with `contents: read` and
  `pull-requests: read` (never `pull_request_target`). The reusable workflow
  requests no write permissions anywhere.
- Call `pr-hygiene.yml` (`conflicts`) on `push` to the default branch and on
  `schedule` with `contents: read` and `pull-requests: write`.
- Call `lane-writer.yml` on `push` to the default branch, `schedule`, and
  `workflow_dispatch` (never `pull_request_target`). Same-repository
  `pull_request` triggers are also accepted when a caller opts in.
- Set `"dispatch_pr_workflow": false` in `.github/ci-settings.json` when the
  repository runs CI natively on `pull_request` and does not allow
  `workflow_dispatch` on PR branches. The writer still reconciles labels,
  parks overflow PRs, promotes waiting drafts and clears `lane-full` without
  calling `gh workflow run`; without branch dispatch, parking and promotion
  also apply cleanly to fork PRs (the writer runs only on base-repo code and
  never checks out PR code).
- `label-sync.yml` reads `ci-workflows`'s `labels.json` directly, so callers
  do not need to maintain a duplicate `.github/labels.json`.
