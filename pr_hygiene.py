"""Report preset label differences and keep conflict labels current."""

import argparse
import json
import os
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

from github_policy import GitHub, SETTINGS, label_names, load_labels


REBASE = "needs-rebase"


class Policy:
    def __init__(self, labels, settings):
        self.labels = labels
        self.preset_lanes = {name for name in labels if name.startswith("lane:")}
        lanes = settings.get("lanes")
        if (not isinstance(lanes, list) or not lanes or any(
                not isinstance(lane, str) or lane not in self.preset_lanes for lane in lanes)
                or len(set(lanes)) != len(lanes)):
            raise ValueError("ci-settings.json lanes must select distinct preset lane labels")
        self.lanes = set(lanes)
        self.settings = settings
        self.paths = settings.get("lane_paths")
        if not isinstance(self.paths, dict) or self.paths.keys() != self.lanes:
            raise ValueError("lane_paths must map every enabled lane and only those lanes")
        for lane, patterns in self.paths.items():
            if (not isinstance(patterns, list) or not patterns
                    or any(not isinstance(pattern, str) or not pattern for pattern in patterns)):
                raise ValueError(f"Invalid lane_paths globs for {lane}")

    def lanes_for_files(self, files):
        lanes = set()
        fallback = {lane for lane, patterns in self.paths.items() if "*" in patterns}
        for file in files:
            for path in {file["filename"], file.get("previous_filename", file["filename"])}:
                matches = {lane for lane, patterns in self.paths.items()
                           if any(pattern != "*" and fnmatchcase(path, pattern) for pattern in patterns)}
                if not matches and not fallback:
                    raise ValueError("A changed path has no lane mapping")
                lanes.update(matches or fallback)
        if not lanes:
            raise ValueError("No changed paths to classify")
        return lanes

    def pr_lanes(self, pr):
        labels = label_names(pr)
        unknown = labels - self.labels.keys()
        if unknown:
            raise ValueError(f"PR #{pr['number']} has unknown labels: {', '.join(sorted(unknown))}")
        lanes = labels & self.preset_lanes
        if not lanes:
            raise ValueError(f"PR #{pr['number']} needs a preset lane label")
        if not lanes <= self.lanes:
            raise ValueError(f"PR #{pr['number']} uses a lane disabled in ci-settings.json")
        return lanes


def settings(root):
    config = json.loads((root / SETTINGS).read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("ci-settings.json must contain an object")
    return config


def count_changed_lines(files, repo_root):
    names = b"".join(os.fsencode(file["filename"]) + b"\0" for file in files)
    data = subprocess.run(
        ["git", "check-attr", "-z", "--stdin", "linguist-generated"],
        cwd=repo_root, input=names, capture_output=True, check=True, timeout=10,
    ).stdout.split(b"\0")
    generated = {os.fsdecode(name) for name, value in zip(data[0::3], data[2::3])
                 if value == b"set" or value == b"true"}
    return sum(file["changes"] for file in files if file["filename"] not in generated)


def label_changes(github, policy, pr, repo_root):
    number = pr["number"]
    present = label_names(pr)
    files = github.changed_files(number)
    desired = policy.lanes_for_files(files)
    managed = {name for name in present if name.casefold().startswith("lane:")}
    if pr["mergeable"] is False:
        desired.add(REBASE)
    if pr["mergeable"] is not None:
        managed.add(REBASE)

    size_labels = {name: row["max_changed_lines"] for name, row in policy.labels.items()
                   if "max_changed_lines" in row}
    if size_labels:
        managed.update(size_labels)
        changed = count_changed_lines(files, repo_root)
        limits = sorted((limit, name) for name, limit in size_labels.items() if limit is not None)
        largest, = (name for name, limit in size_labels.items() if limit is None)
        desired.add(next((name for limit, name in limits if changed <= limit), largest))

    return desired - present, (present & managed) - desired


def report(github, policy, number, repo_root):
    pr = github.pull(number)
    additions, removals = label_changes(github, policy, pr, repo_root)
    for kind, labels in (("missing", additions), ("stale", removals),
                         ("outside catalog", label_names(pr) - policy.labels.keys())):
        for name in sorted(labels):
            print(f"PR #{number} {kind} label {name!r}")


def mark_conflicts(github):
    for pr in github.open_mergeability():
        if pr["mergeable"] == "CONFLICTING" and REBASE not in label_names(pr):
            github.add_label(pr["number"], REBASE)
        elif pr["mergeable"] == "MERGEABLE" and REBASE in label_names(pr):
            github.remove_label(pr["number"], REBASE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("report", "conflicts"))
    parser.add_argument("number", type=int, nargs="?")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    github = GitHub(os.environ["GITHUB_REPOSITORY"])
    if args.mode == "conflicts":
        mark_conflicts(github)
    elif args.number:
        report(github, Policy(load_labels(), settings(args.repo_root)), args.number, args.repo_root)
    else:
        parser.error("report requires a PR number")
