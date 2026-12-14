"""Validate lane labels, reserve ready slots and keep excess PRs as drafts."""

import argparse
import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from github_policy import GitHub, label_names, load_labels
from lane_state import empty_state, read_state, ready_cycle, validate_state
from pr_hygiene import Policy as LabelPolicy, label_changes, settings


WAITING = "lane-full"


class Policy(LabelPolicy):
    def __init__(self, labels, settings):
        super().__init__(labels, settings)
        self.cap = settings.get("lane_cap", 3)
        if type(self.cap) is not int or self.cap < 1:
            raise ValueError("ci-settings.json lane_cap must be a positive integer")
        self.dispatch_pr_workflow = settings.get("dispatch_pr_workflow", True)
        if type(self.dispatch_pr_workflow) is not bool:
            raise ValueError("ci-settings.json dispatch_pr_workflow must be a boolean")
        self.state_path = None
        self.state = empty_state()

    @property
    def active(self):
        return self.state["active"]

    def ready_by_lane(self, pulls):
        ready = defaultdict(list)
        by_number = {str(pr["number"]): pr for pr in pulls}
        # A reserved ready write counts even if the list still says draft or omits it.
        for number, entry in self.state["entries"].items():
            if entry["phase"] != "draft":
                lanes = set(entry["lanes"])
                listed = by_number.get(number)
                if listed and not listed["draft"] and lanes:
                    lanes |= (label_names(listed) & self.lanes) or self.lanes
                by_number[number] = {**by_number.get(number, {}), "number": int(number),
                                     "head": {"sha": entry["head"]}, "state": "open", "draft": False,
                                     "created_at": entry["created_at"],
                                     "labels": [{"name": name} for name in sorted(lanes)]}
        for pr in by_number.values():
            if pr["state"] == "open" and not pr["draft"]:
                # Until repaired an unknown ready lane can occupy any sibling's slot.
                for lane in (label_names(pr) & self.lanes) or self.lanes:
                    ready[lane].append(pr)
        return ready


def load_policy(github, root=Path.cwd()):
    policy = Policy(load_labels(), settings(root))
    policy.state_path, policy.state = read_state(github, root)
    return policy


def ready_order(github, pr, lane, verified):
    events = github.timeline(pr["number"])
    ready = labeled = pr["created_at"]
    for event in events:
        if event["event"] in {"ready_for_review", "reopened"}:
            ready = max(ready, event["created_at"])
        elif event["event"] == "labeled" and event["label"]["name"] == lane:
            labeled = max(labeled, event["created_at"])
    incumbent = verified.get(str(pr["number"])) == ready_cycle(pr, events)
    unknown = not any(name.startswith("lane:") for name in label_names(pr))
    return not (incumbent or unknown), max(ready, labeled), pr["number"]


class RankingError(ValueError):
    def __init__(self, number, lane):
        self.number = number
        super().__init__(f"Cannot rank PR #{number} in {lane}")


def overflow(github, policy, ready, lane):
    if not policy.active or len(ready) <= policy.cap:
        return []
    ranked = []
    for pr in ready:
        try:
            order = ready_order(github, pr, lane, policy.state["verified"])
        except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
            raise RankingError(pr["number"], lane) from error
        ranked.append((order, pr))
    ranked.sort()
    return [pr for (subject_to_cap, _, _), pr in ranked[policy.cap:] if subject_to_cap]


def require_live_ready(github, number):
    pr = github.pull(number)
    if pr["state"] != "open" or pr["draft"]:
        raise ValueError(f"PR #{number} must be open and ready for review to pass the full gate")
    return pr


def read_budget(revision, path):
    if not path:
        raise ValueError("A budget declaration requires a configured budget file")
    try:
        data = subprocess.check_output(["git", "show", f"{revision}:{path}"], timeout=15)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Budget declarations require {path} in both the base and the merge") from error
    budget = json.loads(data)
    if not isinstance(budget, dict):
        raise ValueError(f"Invalid budget in {path}")
    return budget


def ci_limits(budget):
    limits = {("pool", name): count for name, count in budget.get("pools", {}).items()}
    for row in budget.get("caps", []):
        limits["cap", row["cap"]] = row["max_seconds"]
    if "jobs_cap" in budget:
        limits["jobs"] = budget["jobs_cap"]
    return limits


def check_declarations(pr, settings):
    names = label_names(pr)
    if "preview" in names and not (settings.get("preview_host") or "").strip():
        raise ValueError("preview requires a configured preview host")
    for label, key in (("context-increase", "context_budget"), ("ci-budget-increase", "ci_budget")):
        if label not in names:
            continue
        before = read_budget("HEAD^1", settings.get(key))
        after = read_budget("HEAD", settings.get(key))
        if label == "ci-budget-increase":
            max_days = before["exception"]["max_days"]
            before, after = ci_limits(before), ci_limits(after)
            body = pr.get("body") or ""
            dates = re.findall(r"^Expires:[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*$", body, re.M)
            today = datetime.now(timezone.utc).date()
            if (len(dates) != 1 or not 0 <= (date.fromisoformat(dates[0]) - today).days <= max_days
                    or not re.search(r"^(?:Why|Reason):[^\S\n]*\S", body, re.M)
                    or not re.search(r"^Cost:[^\S\n]*\S", body, re.M)):
                raise ValueError(f"ci-budget-increase requires Reason, Cost and Expires within {max_days} days")
        if not any(value > before.get(name, 0) for name, value in after.items()):
            raise ValueError(f"{label} requires a matching budget increase")


def require_admitted(github, policy, number, transition_id=None):
    validate_state(policy.state)
    pr = require_live_ready(github, number)
    check_declarations(pr, policy.settings)
    if not policy.active:
        return
    lanes = policy.pr_lanes(pr)
    if lanes != policy.lanes_for_files(github.changed_files(number)):
        raise ValueError(f"PR #{number} lane labels do not match the changed paths")
    if transition_id is not None:
        entry = policy.state["entries"].get(str(number))
        if (not entry or str(entry["id"]) != transition_id or entry["head"] != pr["head"]["sha"]
                or entry["phase"] not in {"ready", "reserved"}):
            raise ValueError("Wait for the writer to dispatch this ready transition")
    pulls = [other for other in github.pulls() if other["number"] != number] + [pr]
    ready = policy.ready_by_lane(pulls)
    for lane in sorted(lanes):
        if any(other["number"] == number for other in overflow(github, policy, ready[lane], lane)):
            raise ValueError(f"PR #{number} is waiting for a ready slot in {lane}")


def update_process_labels(github, policy, pr, repo_root):
    additions, removals = label_changes(github, policy, pr, repo_root)
    for label in sorted(additions):
        github.add_label(pr["number"], label)
    for label in sorted(removals):
        github.remove_label(pr["number"], label)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check",))
    parser.add_argument("number", type=int)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    github = GitHub(os.environ["GITHUB_REPOSITORY"])
    policy = load_policy(github, args.repo_root)
    require_admitted(github, policy, args.number, os.environ.get("TRANSITION"))
