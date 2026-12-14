"""One serialized GitHub Actions writer for ready slots and their CI dispatches."""

import argparse
import copy
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode

from github_policy import GitHub, label_names
from lane_state import lifecycle, save_state, transition, validate_state
from lane_admission import RankingError, WAITING, load_policy, overflow, update_process_labels

ERRORS = (KeyError, OSError, ValueError, subprocess.SubprocessError)


def run_gh(github, *args):
    subprocess.run(["gh", *args, "--repo", github.repo], timeout=45, check=True)


def dispatch(github, policy, pr):
    head = pr["head"]
    if (head.get("repo") or {}).get("full_name") != github.repo:
        raise ValueError("Cannot dispatch a fork branch in the calling repository")
    entry = policy.state["entries"][str(pr["number"])]
    run_gh(github, "workflow", "run", policy.settings["pr_workflow"], "--ref", head["ref"],
           "-f", f"pr={pr['number']}", "-f", f"head={head['sha']}", "-f", f"transition={entry['id']}")


def observed_run(github, policy, pr, entry):
    workflow = policy.settings["pr_workflow"]
    branch = pr["head"]["ref"]
    query = urlencode({"event": "workflow_dispatch", "head_sha": entry["head"], "branch": branch,
                       "per_page": 100})
    runs = github.api(f"{github.root}/actions/workflows/{workflow}/runs?{query}")["workflow_runs"]
    title = f"Lane PR {pr['number']} transition {entry['id']}"
    return max((run for run in runs if run["display_title"] == title and
                run["event"] == "workflow_dispatch" and run["head_branch"] == branch and
                run["head_sha"] == entry["head"] and run["actor"]["login"] == "github-actions[bot]"),
               key=lambda run: run["id"], default=None)


class Writer:
    def __init__(self, github, policy):
        validate_state(policy.state)
        self.github = github
        self.policy = policy
        self.failed = set()
        self.attempted = set()
        self.checked = set()
        self.parked = set()
        self.blocked_lanes = set()
        self.closure_conflict = False
        self.inherited = {key: row["id"] for key, row in policy.state["entries"].items()
                          if row["phase"] == "reserved"}
        self.write_uncertain = False

    @property
    def entries(self):
        return self.policy.state["entries"]

    def commit(self, state):
        if state == self.policy.state:
            return
        # A failed PATCH response can hide a committed write. Only a new
        # writer with a fresh ledger may advance the serial after that.
        if self.write_uncertain:
            raise ValueError("Reload lane state after an unconfirmed write")
        self.write_uncertain = True
        save_state(self.github, self.policy.state_path, state)
        self.policy.state = state
        self.write_uncertain = False

    def begin(self, pr, phase, event, lanes):
        state = copy.deepcopy(self.policy.state)
        transition(state, pr, lanes, phase, event)
        self.commit(state)

    def update(self, number, **changes):
        state = copy.deepcopy(self.policy.state)
        key = str(number)
        if changes:
            state["entries"][key].update(changes)
        else:
            state["entries"].pop(key, None)
            state["verified"].pop(key, None)
        self.commit(state)

    def guard(self, number, operation, *args):
        if number in self.failed:
            return
        try:
            return operation(number, *args)
        except ERRORS as error:
            self.failed.add(number)
            print(f"::error::PR #{number} reconciliation failed: {error}")

    def observe(self, number, listed, *, confirming=False):
        pr = self.github.pull(number)
        entry = self.entries.get(str(number))
        if pr["state"] == "closed" or pr.get("merged"):
            # A single stale closed response must never erase a reopened
            # incumbent. A missing timeline is also insufficient evidence.
            try:
                latest = lifecycle(self.github.timeline(number))
            except ERRORS:
                self.closure_conflict = True
                raise
            if (confirming or listed or pr["state"] != "closed" or not latest
                    or latest["event"] not in {"closed", "merged"}
                    or (entry and entry["event"] and latest["id"] <= entry["event"])):
                self.closure_conflict = True
                raise ValueError("Closure not confirmed by list, PR and timeline")
            self.update(number)
            return
        if pr["state"] != "open" or (not confirming and not listed and entry):
            self.closure_conflict = True
            raise ValueError("Open list and individual PR state disagree")
        if listed and listed["head"]["sha"] != pr["head"]["sha"]:
            raise ValueError("Head observations disagree")
        if not entry and pr["draft"] and (listed is None or listed["draft"]):
            return pr
        latest = lifecycle(self.github.timeline(number))
        event = latest["id"] if latest else None
        if latest and latest["event"] in {"closed", "merged"}:
            self.closure_conflict = True
            raise ValueError("Timeline says closed but the PR is open")
        if entry and entry["event"] is not None and (event is None or event < entry["event"]):
            raise ValueError("Lifecycle read regressed")
        if pr["draft"]:
            self.observe_draft(pr, listed, entry, latest)
        else:
            self.observe_ready(pr, entry, latest)
        return pr

    def observe_draft(self, pr, listed, entry, latest):
        number = pr["number"]
        event = latest["id"] if latest else None
        converted = latest and latest["event"] == "converted_to_draft"
        if entry and entry["phase"] == "reserved":
            if (self.inherited.get(str(number)) != entry["id"] or not listed or not listed["draft"]
                    or (latest and latest["event"] not in {"converted_to_draft", "reopened"})):
                raise ValueError("Unconfirmed reservation still holds its slot")
            # The previous pass stopped before readiness, or a later draft
            # superseded it. Re-enter through normal FIFO and classification.
            self.update(number)
        elif not converted or (entry and entry["phase"] == "ready" and entry["event"] == event):
            raise ValueError("Waiting for confirmation of draft conversion")
        elif entry and entry["phase"] == "parking" and entry["head"] == pr["head"]["sha"]:
            self.update(number, phase="draft", event=event)
        elif not entry or entry["phase"] != "draft":
            self.update(number)

    def observe_ready(self, pr, entry, latest):
        number = pr["number"]
        event = latest["id"] if latest else None
        before = label_names(pr) & self.policy.preset_lanes
        lanes = before
        if not entry or entry["head"] != pr["head"]["sha"] or set(entry["lanes"]) != before:
            lanes = self.classify(pr)
        if latest and latest["event"] == "converted_to_draft":
            if not entry or entry["phase"] in {"draft", "ready"}:
                self.begin(pr, "reserved", event, lanes)
            raise ValueError("Waiting for the ready event")
        if entry and entry["phase"] in {"reserved", "draft"} and entry["event"] == event:
            raise ValueError("Ready event has not advanced")
        if (entry and entry["phase"] == "reserved" and entry["head"] == pr["head"]["sha"]
                and set(entry["lanes"]) == lanes):
            self.update(number, phase="ready", event=event)
        elif (not entry or entry["phase"] != "ready" or entry["head"] != pr["head"]["sha"]
              or entry["event"] != event or set(entry["lanes"]) != lanes or before != lanes):
            self.begin(pr, "ready", event, lanes)
        if lanes != before:
            pr["labels"] = self.apply_lanes(pr, lanes)["labels"]

    def classify(self, pr):
        lanes = self.policy.lanes_for_files(self.github.changed_files(pr["number"]))
        if self.github.pull(pr["number"])["head"]["sha"] != pr["head"]["sha"]:
            raise ValueError("Head changed during lane classification")
        return lanes

    def apply_lanes(self, pr, lanes):
        number = pr["number"]
        before = label_names(pr) & self.policy.preset_lanes
        for lane in sorted(lanes - before):
            self.github.add_label(number, lane)
        for lane in sorted(before - lanes):
            self.github.remove_label(number, lane)
        return self.confirm_labels(pr, lanes)

    def confirm_labels(self, pr, lanes):
        current = self.github.pull(pr["number"])
        if (current["state"] != "open" or current["head"]["sha"] != pr["head"]["sha"]
                or self.policy.pr_lanes(current) != lanes or current["draft"] != pr["draft"]):
            raise ValueError("Lane repair has not been confirmed")
        return current

    def census(self, target=None, *, only_target=False):
        listed = {pr["number"]: pr for pr in self.github.pulls()}
        numbers = {target} if only_target else set(listed) | set(map(int, self.entries))
        if target:
            numbers.add(target)
        live = {}
        for number in sorted(numbers):
            if number in self.failed:
                continue
            try:
                pr = self.observe(number, listed.get(number))
                if pr:
                    live[number] = pr
            except ERRORS as error:
                self.failed.add(number)
                row = self.entries.get(str(number))
                current = listed.get(number)
                affected = set(row["lanes"]) if row else set()
                if current:
                    affected.update(label_names(current) & self.policy.lanes)
                    if not current["draft"] and (not row or row["head"] != current["head"]["sha"]):
                        affected = self.policy.lanes
                self.blocked_lanes.update(affected or self.policy.lanes)
                print(f"::error::PR #{number} census failed: {error}")
        return live

    def repair(self, number, pr, root, refresh):
        lanes = self.classify(pr)
        if not pr["draft"] and (lanes != label_names(pr) & self.policy.preset_lanes or refresh):
            self.begin(pr, "ready", self.entries[str(number)]["event"], lanes)
        if root is not None:
            update_process_labels(self.github, self.policy, pr, root)
            self.confirm_labels(pr, lanes)
        else:
            self.apply_lanes(pr, lanes)

    def ensure_run(self, number, *, after_write=False):
        entry = self.entries[str(number)]
        if (entry["id"] in self.checked or (not after_write and entry["phase"] in {"parking", "reserved"})
                or (entry["phase"] == "draft" and (entry["run_id"] or not self.policy.dispatch_pr_workflow))):
            return
        pr = self.github.pull(number)
        if (pr["state"] != "open" or pr["head"]["sha"] != entry["head"] or
                pr["draft"] != (entry["phase"] in {"draft", "parking"})):
            raise ValueError("Head or readiness changed before dispatch")
        if not self.policy.dispatch_pr_workflow:
            self.checked.add(entry["id"])
            if not pr["draft"] and WAITING in label_names(pr):
                self.github.remove_label(number, WAITING)
            return
        run = observed_run(self.github, self.policy, pr, entry)
        if run and entry["run_id"] and run["id"] < entry["run_id"]:
            raise ValueError("Actions read regressed")
        if not run or (not pr["draft"] and run["status"] == "completed" and run["conclusion"] != "success"):
            if entry["run_id"]:
                self.update(number, run_id=None)
            dispatch(self.github, self.policy, pr)
            previous = run
            for delay in (0, 1, 2):
                time.sleep(delay)
                run = observed_run(self.github, self.policy, pr, entry)
                if run and (not previous or run["id"] > previous["id"]):
                    break
            else:
                raise ValueError("Awaiting Actions run readback")
        self.update(number, run_id=run["id"])
        self.checked.add(entry["id"])
        if not pr["draft"] and WAITING in label_names(pr):
            self.github.remove_label(number, WAITING)

    def confirm(self, number, draft):
        # Dispatch even when the timeline trails a successful PR write.
        # The gate cannot pass until the matching event is recorded.
        self.ensure_run(number, after_write=True)
        pr = self.observe(number, None, confirming=True)
        if not pr or pr["draft"] != draft:
            raise ValueError("Transition has not yet appeared in PR readback")

    def full(self, pr):
        ready = self.policy.ready_by_lane([])
        lanes = self.policy.pr_lanes(pr)
        return any(lane in self.blocked_lanes or
                   sum(other["number"] != pr["number"] for other in ready[lane]) >= self.policy.cap
                   for lane in lanes)

    def park(self, number, lane):
        current = self.github.pull(number)
        if (self.policy.dispatch_pr_workflow and
                (current["head"].get("repo") or {}).get("full_name") != self.github.repo):
            raise ValueError("Cannot park a fork without a dispatchable head")
        if WAITING not in label_names(current):
            self.github.add_label(number, WAITING)
        # Refresh after marker placement. A sibling may just have closed.
        live = self.census()
        occupants = self.policy.ready_by_lane([])[lane]
        if (self.closure_conflict or lane in self.blocked_lanes or number not in live or live[number]["draft"] or
                WAITING not in label_names(live[number]) or
                not any(p["number"] == number for p in overflow(self.github, self.policy, occupants, lane))):
            if number in live and not live[number]["draft"] and WAITING in label_names(live[number]):
                self.github.remove_label(number, WAITING)
            return
        self.convert(live[number], rollback=False)

    def convert(self, pr, *, rollback):
        number = pr["number"]
        self.begin(pr, "parking", self.entries[str(number)]["event"], self.policy.pr_lanes(pr))
        if WAITING not in label_names(pr):
            self.github.add_label(number, WAITING)
        if rollback:
            run_gh(self.github, "pr", "ready", str(number), "--undo")
        else:
            self.github.convert_to_draft(pr)
        self.confirm(number, True)

    def promote(self, number):
        current = self.github.pull(number)
        if (self.policy.dispatch_pr_workflow and
                (current["head"].get("repo") or {}).get("full_name") != self.github.repo):
            print(f"PR #{number} needs a same-repository branch for workflow dispatch")
            return
        lanes = self.policy.lanes_for_files(self.github.changed_files(number))
        latest = lifecycle(self.github.timeline(number))
        self.census()
        if self.closure_conflict or self.full(current):
            return
        candidate = self.github.pull(number)
        if (candidate["state"] != "open" or not candidate["draft"] or WAITING not in label_names(candidate)
                or candidate["head"]["sha"] != current["head"]["sha"]
                or self.policy.pr_lanes(candidate) != lanes):
            return
        self.begin(candidate, "reserved", latest["id"] if latest else None, lanes)
        run_gh(self.github, "pr", "ready", str(number))
        time.sleep(1)
        try:
            self.confirm(number, False)
        except (OSError, subprocess.SubprocessError):
            self.convert(self.github.pull(number), rollback=True)
            raise
        live = self.census()
        if number in live and not live[number]["draft"] and self.full(live[number]):
            self.convert(live[number], rollback=True)
        return True

    def reconcile(self, *, target=None, root=None):
        if not self.policy.active:
            return
        previous = self.entries.get(str(target))
        # A push during a reservation is a targeted repair. Only the
        # scheduled census may redistribute the released capacity.
        isolated = bool(previous and previous["phase"] == "reserved")
        live = self.census(target, only_target=isolated)
        # A native event may invalidate a same-head check (for example a
        # body edit). Give it a new binding even if the timeline still lags.
        refresh = (previous and previous["phase"] == "ready" and
                   previous["id"] == self.entries.get(str(target), {}).get("id"))
        for number, pr in live.items():
            if (number == target or (root and not target) or WAITING in label_names(pr)
                    or not label_names(pr) & self.policy.lanes):
                self.guard(number, self.repair, pr, root, number == target and refresh)
        if isolated and str(target) in self.entries:
            self.guard(target, self.ensure_run)
        while not isolated and not self.closure_conflict:
            live = self.census()
            if self.closure_conflict:
                break
            if self.park_overflow():
                continue
            if self.closure_conflict:
                break
            # Recover dispatches before reusing any confirmed free slot.
            for key in list(self.entries):
                self.guard(int(key), self.ensure_run)
            for pr in sorted(live.values(), key=lambda item: (item["created_at"], item["number"])):
                number = pr["number"]
                if (pr["draft"] and WAITING in label_names(pr) and number not in self.attempted
                        and number not in self.failed and not self.full(pr)):
                    self.attempted.add(number)
                    if self.guard(number, self.promote):
                        break
            else:
                break
        if not isolated:
            for key in list(self.entries):
                self.guard(int(key), self.ensure_run)
        if self.failed:
            raise ValueError(f"Lane reconciliation failed for PRs {sorted(self.failed)}")

    def park_overflow(self):
        for lane, occupants in self.policy.ready_by_lane([]).items():
            if lane in self.blocked_lanes:
                continue
            try:
                excess = overflow(self.github, self.policy, occupants, lane)
            except RankingError as error:
                self.failed.add(error.number)
                self.blocked_lanes.add(lane)
                print(f"::error::{error}")
                return False
            for pr in excess:
                number = pr["number"]
                if number not in self.failed and number not in self.parked:
                    self.parked.add(number)
                    self.guard(number, self.park, lane)
                    return True
        return False


def promote(github, policy):
    Writer(github, policy).reconcile()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--target", type=int)
    args = parser.parse_args()
    github = GitHub(os.environ["GITHUB_REPOSITORY"])
    policy = load_policy(github, args.repo_root or Path.cwd())
    Writer(github, policy).reconcile(target=args.target, root=args.repo_root)
