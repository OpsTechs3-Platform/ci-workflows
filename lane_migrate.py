"""Migrate, verify and activate the policy under the repository writer lock."""

import argparse
import json
import os
from pathlib import Path

from github_policy import GitHub, label_names
from lane_state import decode, digest, empty_state, encode, ready_cycle, require_merged, save_state, snapshot, transition
from lane_admission import load_policy, update_process_labels


def migrate(github, policy, repo_root, *, dry_run):
    if policy.active:
        raise ValueError("Run migration before enabling lane enforcement")
    if not dry_run:
        missing = policy.labels.keys() - {row["name"] for row in github.pages("labels")}
        if missing:
            raise ValueError(f"Run preset label sync first. Missing labels: {', '.join(sorted(missing))}")

    for listed in github.pulls():
        number = listed["number"]
        pr = github.pull(number)
        if pr["state"] != "open":
            continue
        if dry_run:
            lanes = policy.lanes_for_files(github.changed_files(number))
            print(f"PR #{number} would use {', '.join(sorted(lanes))}")
            for name in sorted(label_names(pr) - policy.labels.keys()):
                print(f"PR #{number} carries a label outside the preset catalog: {name!r}")
        else:
            update_process_labels(github, policy, pr, repo_root)

    if dry_run:
        return
    verified = {}
    for listed in github.pulls():
        number = listed["number"]
        pr = github.pull(number)
        if pr["state"] != "open":
            continue
        if policy.pr_lanes(pr) != policy.lanes_for_files(github.changed_files(number)):
            raise ValueError(f"Migration readback failed for PR #{number}")
        if not pr["draft"]:
            verified[str(number)] = ready_cycle(pr, github.timeline(number))
    return verified


def apply(github, policy, root, rollout):
    if policy.state_path or not rollout or rollout <= 0:
        raise ValueError("Specify the rollout PR before binding a state comment")
    require_merged(github, rollout)
    verified = migrate(github, policy, root, dry_run=False)

    def post(value):
        comment = github.api(f"{github.root}/issues/{rollout}/comments", method="POST", data={"body": encode(value)})
        if decode(comment) != value:
            raise ValueError("Initial lane readback failed")
        return comment["id"]

    evidence = {"rollout": rollout, "verified": verified}
    binding = {"rollout": rollout, "snapshot_id": post(evidence), "sha256": digest(encode(evidence)),
               "comment_id": post(empty_state())}
    print("Review and bind in .github/lane-state.json", json.dumps(binding))
    return binding


def activate(github, policy, root):
    if not policy.state_path or policy.active:
        raise ValueError("Bind the verified migration comment before activation")
    snapshot(github, root)
    latest = migrate(github, policy, root, dry_run=False)
    state = empty_state()
    for key, cycle in latest.items():
        pr = github.pull(int(key))
        if pr["state"] != "open" or pr["draft"] or ready_cycle(pr, github.timeline(int(key))) != cycle:
            raise ValueError(f"PR #{key} changed during activation")
        transition(state, pr, policy.pr_lanes(pr), "ready", cycle[1])
    reviewed = snapshot(github, root)
    state["verified"] = {n: cycle for n, cycle in latest.items() if reviewed.get(n) == cycle}
    state["active"] = True
    save_state(github, policy.state_path, state)
    policy.state = state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--rollout", type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    for option in ("dry-run", "apply", "activate"):
        mode.add_argument(f"--{option}", action="store_true")
    args = parser.parse_args()
    github = GitHub(os.environ["GITHUB_REPOSITORY"])
    policy = load_policy(github, args.repo_root)
    if args.dry_run:
        migrate(github, policy, args.repo_root, dry_run=True)
    elif args.apply:
        apply(github, policy, args.repo_root, args.rollout)
    else:
        activate(github, policy, args.repo_root)
