"""Reviewed migration evidence and the serialized writer's durable slot ledger."""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path

from github_policy import GitHub

STATE_FILE = Path(".github/lane-state.json")
PREFIX = "Lane policy state managed by GitHub Actions. Do not edit.\n\n```json\n"


def empty_state():
    return {"active": False, "verified": {}, "entries": {}, "serial": 0}


def encode(state):
    return PREFIX + json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n```"


def decode(comment):
    body = comment["body"]
    if (comment["user"]["login"] != "github-actions[bot]" or not body.startswith(PREFIX)
            or not body.endswith("\n```")):
        raise ValueError("Invalid lane state comment")
    return json.loads(body[len(PREFIX):-4])


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def require_merged(github, rollout):
    if type(rollout) is not int or rollout <= 0 or github.pull(rollout).get("merged") is not True:
        raise ValueError("Expected a merged rollout PR")


def bound_comment(github, binding, key):
    number = binding[key]
    if type(number) is not int or number <= 0:
        raise ValueError("Expected a positive lane comment ID")
    path = f"{github.root}/issues/comments/{number}"
    comment = github.api(path)
    if (comment["id"] != number or
            not comment["issue_url"].endswith(f"/{github.root}/issues/{binding['rollout']}")):
        raise ValueError("Lane comment does not belong to the rollout PR")
    return path, comment


def snapshot(github, root):
    binding = json.loads((root / STATE_FILE).read_text())
    require_merged(github, binding["rollout"])
    _, comment = bound_comment(github, binding, "snapshot_id")
    evidence = decode(comment)
    if (binding["snapshot_id"] == binding["comment_id"] or
            digest(comment["body"]) != binding["sha256"] or evidence["rollout"] != binding["rollout"]):
        raise ValueError("Migration snapshot does not match the reviewed binding")
    return evidence["verified"]


def validate_state(state):
    def positive(value):
        return type(value) is int and value > 0

    def sha(value):
        return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value)

    if (not isinstance(state, dict) or type(state.get("active")) is not bool or
            not isinstance(state.get("verified"), dict) or not isinstance(state.get("entries"), dict)
            or type(state.get("serial")) is not int or state["serial"] < 0):
        raise ValueError("Invalid lane state")
    for key, cycle in state["verified"].items():
        if (not re.fullmatch("[1-9][0-9]*", key) or not isinstance(cycle, list) or len(cycle) != 2
                or not sha(cycle[0]) or (cycle[1] is not None and not positive(cycle[1]))):
            raise ValueError(f"Invalid lane exemption for PR #{key}")
    seen = set()
    for key, row in state["entries"].items():
        lanes = row.get("lanes") if isinstance(row, dict) else None
        if (not isinstance(lanes, list) or not lanes or
                any(not isinstance(name, str) or not name.startswith("lane:") for name in lanes)
                or len(lanes) != len(set(lanes)) or not positive(row.get("number"))
                or key != str(row["number"]) or not positive(row.get("id"))
                or row["id"] > state["serial"] or row["id"] in seen or not sha(row.get("head"))
                or row.get("phase") not in ("reserved", "ready", "parking", "draft")
                or not isinstance(row.get("created_at"), str) or not row["created_at"]
                or any(k not in row or (row[k] is not None and not positive(row[k])) for k in ("event", "run_id"))):
            raise ValueError(f"Invalid lane entry for PR #{key}")
        seen.add(row["id"])


def read_state(github, root):
    binding = json.loads((root / STATE_FILE).read_text())
    if binding == {"comment_id": None}:
        return None, empty_state()
    path, comment = bound_comment(github, binding, "comment_id")
    state = decode(comment)
    validate_state(state)
    return path, state


def save_state(github, path, state):
    validate_state(state)
    updated = github.api(path, method="PATCH", data={"body": encode(state)})
    if decode(updated) != state:
        raise ValueError("Lane state write not confirmed")


def lifecycle(events):
    return max((event for event in events if event["event"] in
                {"ready_for_review", "reopened", "converted_to_draft", "closed", "merged"}),
               key=lambda event: (event["created_at"], event["id"]), default=None)


def ready_cycle(pr, events):
    latest = lifecycle(events)
    if latest and latest["event"] in {"closed", "merged"}:
        raise ValueError("Timeline ends in closure")
    if latest and latest["event"] == "converted_to_draft":
        raise ValueError(f"PR #{pr['number']} has no matching ready event yet")
    return [pr["head"]["sha"], latest["id"] if latest else None]


def transition(state, pr, lanes, phase, event):
    state["serial"] += 1
    number = pr["number"]
    state["entries"][str(number)] = {
        "number": number, "head": pr["head"]["sha"], "lanes": sorted(lanes),
        "created_at": pr["created_at"], "id": state["serial"], "phase": phase,
        "event": event, "run_id": None,
    }


def confirm_run(github, root, number, head, transition_id, run_id, attempt):
    started = github.api(f"{github.root}/actions/runs/{run_id}/attempts/{attempt}")["run_started_at"]
    pr = github.pull(number)
    events = github.timeline(number)
    cycle = ready_cycle(pr, events)
    latest = lifecycle(events)
    if (pr["state"] != "open" or pr["draft"] or cycle[0] != head or
            not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", started) or
            (latest and started <= latest["created_at"])):
        raise ValueError("Expected a fresh run on the current ready head")
    _, state = read_state(github, root)
    if state["active"]:
        entry = state["entries"].get(str(number))
        if (not entry or entry["number"] != number or entry["phase"] != "ready"
                or [entry["head"], entry["event"]] != cycle or str(entry["id"]) != transition_id
                or entry["run_id"] != run_id):
            raise ValueError("Run does not belong to the latest ready transition")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    env = os.environ
    confirm_run(GitHub(env["GITHUB_REPOSITORY"]), args.repo_root,
                int(env["PR_NUMBER"]), env["PR_HEAD"], env.get("TRANSITION", ""),
                int(env["GITHUB_RUN_ID"]), int(env["GITHUB_RUN_ATTEMPT"]))


if __name__ == "__main__":
    main()
