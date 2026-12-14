import copy
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit


TOOLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOLS))

from github_policy import GitHub, label_names, load_labels
from label_sync import sync_labels
from pr_hygiene import Policy, label_changes, mark_conflicts, report, settings


LANE = "lane:ci"
WAIT = "lane-full"
REBASE = "needs-rebase"


def pull(number, *labels, draft=False, mergeable=True):
    return {
        "number": number, "node_id": str(number), "draft": draft,
        "head": {"repo": {"full_name": "example/project"}, "sha": str(number) * 40, "ref": f"work/{number}"},
        "state": "open", "created_at": f"2026-01-{number:02d}T00:00:00Z",
        "labels": [{"name": label} for label in labels], "mergeable": mergeable,
    }


class HygieneGitHub(GitHub):
    def __init__(self, *pulls):
        super().__init__("example/project")
        self.open_pulls = {pr["number"]: pr for pr in pulls}
        self.files = {}
        self.repo_labels = []
        self.open_items = []
        self.writes = []

    def api(self, path, *, method="GET", data=None, paginate=False):
        if path == "graphql" and data["query"].lstrip().startswith("query"):
            states = {False: "CONFLICTING", True: "MERGEABLE", None: "UNKNOWN"}
            nodes = [{"number": pr["number"], "mergeable": states[pr["mergeable"]],
                      "labels": {"nodes": copy.deepcopy(pr["labels"])}}
                     for pr in self.open_pulls.values() if pr["state"] == "open"]
            return {"data": {"repository": {"pullRequests": {
                "nodes": nodes, "pageInfo": {"hasNextPage": False},
            }}}}
        if method != "GET":
            self.writes.append((method, path, data))
        parsed = urlsplit(path)
        route = parsed.path.removeprefix(self.root + "/")
        parts = route.split("/")
        if method == "GET":
            if route == "pulls":
                return copy.deepcopy(list(self.open_pulls.values()))
            if route == "labels":
                return copy.deepcopy(self.repo_labels)
            if route == "issues":
                query = parse_qs(parsed.query)
                filter_names = query.get("labels", [""])[0].casefold().split(",")
                items = [*self.open_items, *self.open_pulls.values()]
                return [item for item in items if item["state"] == "open" and (
                    filter_names == [""] or set(filter_names) <= {
                        label.casefold() for label in label_names(item)})]
            if len(parts) == 2 and parts[0] == "pulls":
                number = int(parts[1])
                return copy.deepcopy(self.open_pulls.get(number, {**pull(number), "state": "closed"}))
            if parts[-1] == "files":
                return [{"filename": filename, "changes": 1} for filename in self.files.get(int(parts[1]), ["code.py"])]
        if parts[0] == "issues" and parts[2] == "labels":
            labels = self.open_pulls[int(parts[1])]["labels"]
            if method == "POST":
                labels.extend({"name": label} for label in data["labels"] if {"name": label} not in labels)
            elif method == "DELETE":
                labels.remove({"name": unquote(parts[3])})
            else:
                raise AssertionError((path, method))
            return None
        if parts[0] == "labels" and method in {"POST", "PATCH", "DELETE"}:
            return None
        raise AssertionError((path, method))


def policy_for_test(**overrides):
    return Policy(load_labels(), {"lanes": [LANE], "lane_paths": {LANE: ["*"]}, **overrides})


class HygieneTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy_for_test()

    def test_report_does_not_change_readiness_or_labels(self):
        github = HygieneGitHub(pull(1, "legacy", "lane:docs", "size:xl", "preview", draft=True))
        original = github.pulls()
        with patch("pr_hygiene.count_changed_lines", return_value=10), redirect_stdout(io.StringIO()) as output:
            report(github, self.policy, 1, TOOLS)
        self.assertEqual(output.getvalue().splitlines(), [
            "PR #1 missing label 'lane:ci'", "PR #1 missing label 'size:xs'",
            "PR #1 stale label 'lane:docs'", "PR #1 stale label 'size:xl'",
            "PR #1 outside catalog label 'legacy'",
        ])
        self.assertEqual(github.writes, [])
        self.assertEqual(github.pulls(), original)

    def test_overlapping_lanes_size_and_author_declarations(self):
        policy = Policy(load_labels(), {
            "lanes": [LANE, "lane:qa", "lane:backend"],
            "lane_paths": {
                LANE: [".github/workflows/*", ".github/tests/*"],
                "lane:qa": [".github/tests/*", "*/tests/*"],
                "lane:backend": ["*"],
            },
        })
        github = HygieneGitHub(pull(1, "preview", "context-increase", "ci-budget-increase", mergeable=False))
        github.files[1] = [".github/tests/example.py"]
        for changed, size in ((10, "size:xs"), (11, "size:s")):
            with patch("pr_hygiene.count_changed_lines", return_value=changed):
                self.assertEqual(label_changes(github, policy, github.pull(1), TOOLS),
                                 ({LANE, "lane:qa", size, REBASE}, set()))

    def test_hygiene_workflow_separates_report_from_writes(self):
        workflow = (TOOLS / ".github/workflows/pr-hygiene.yml").read_text()
        report_job, scan = workflow.split("  conflicts:\n")
        self.assertIn("github.event_name == 'pull_request'", report_job)
        self.assertIn("github.event_name == 'pull_request_target'", report_job)
        self.assertIn("pull-requests: read", report_job)
        self.assertNotIn(": write", report_job)
        self.assertIn("pr_hygiene.py report", report_job)
        self.assertIn("pull-requests: write", scan)
        self.assertIn("pr_hygiene.py conflicts", scan)
        self.assertNotIn("pull_request.head", workflow)
        self.assertIn("workflow_call:", workflow)
        self.assertIn("github.event_name == 'schedule' || github.event_name == 'push'", scan)

    def test_hygiene_report_workflow_is_pure_read_only_for_public_repos(self):
        workflow = (TOOLS / ".github/workflows/pr-hygiene-report.yml").read_text()
        self.assertIn("workflow_call:", workflow)
        self.assertIn("github.event_name == 'pull_request'", workflow)
        self.assertIn("github.event_name == 'pull_request_target'", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("pull-requests: read", workflow)
        self.assertNotIn(": write", workflow)
        self.assertNotIn("pull_request.head", workflow)
        self.assertIn("pr_hygiene.py report", workflow)

    def test_unknown_label_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown labels"):
            self.policy.pr_lanes(pull(1, LANE, "unknown"))

    def test_missing_lane_is_refused(self):
        with self.assertRaisesRegex(ValueError, "needs a preset lane"):
            self.policy.pr_lanes(pull(1, "preview"))

    def test_disabled_lane_is_refused(self):
        with self.assertRaisesRegex(ValueError, "lane disabled"):
            self.policy.pr_lanes(pull(1, "lane:qa"))

    def test_invalid_settings_are_rejected(self):
        for config in ({"lanes": ["other"]}, {"lanes": [LANE, LANE]},
                       {"lanes": [LANE], "lane_paths": {}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                policy_for_test(**config)

    def test_hourly_scan_labels_idle_conflicts_including_drafts(self):
        github = HygieneGitHub(pull(1, draft=True, mergeable=False), pull(2, REBASE),
                               pull(3, REBASE, mergeable=None))
        mark_conflicts(github)
        self.assertEqual(label_names(github.pull(1)), {REBASE})
        self.assertEqual(label_names(github.pull(2)), set())
        self.assertEqual(label_names(github.pull(3)), {REBASE})
        self.assertTrue(all(pr["state"] == "open" for pr in github.pulls()))


class LabelTests(unittest.TestCase):
    def test_descriptions_fit_github_limit(self):
        labels = json.loads((TOOLS / "labels.json").read_text(encoding="utf-8"))
        for row in labels:
            with self.subTest(label=row["name"]):
                self.assertLessEqual(len(row["description"]), 100)

    def test_catalog_uses_the_approved_descriptions(self):
        labels = load_labels()
        self.assertEqual(labels["lane:qa"]["description"], "New or changed tests, fixtures and test data")
        self.assertEqual(labels[REBASE]["description"], "Bot marks conflicts with main. The author updates the branch.")
        self.assertEqual(labels[WAIT]["description"],
                         "Lane is at its ready-PR cap; waits as a draft and is marked ready when a slot frees")
        self.assertEqual(labels["lane:security"]["description"],
                         "Hardening: permissions, secret handling, privacy checks. Undisclosed holes: private report only")

    def test_sync_updates_preset_and_only_reports_other_labels(self):
        github = HygieneGitHub(pull(1, "old-pr"))
        github.open_items = [pull(2, "old-issue"), pull(3, "legacy, test")]
        github.repo_labels = [
            {"name": name, "color": "ffffff", "description": ""}
            for name in ("old-pr", "old-issue", "legacy, test", "obsolete", "Lane:CI")
        ]
        preset = {row["name"]: row for row in (
            {"name": LANE, "color": "123456", "description": "CI tooling"},
            {"name": WAIT, "color": "abcdef", "description": "Waiting draft"},
        )}
        with redirect_stdout(io.StringIO()) as output:
            sync_labels(github, preset)
        self.assertEqual(github.writes, [
            ("PATCH", f"{github.root}/labels/Lane%3ACI",
             {"new_name": LANE, "color": "123456", "description": "CI tooling"}),
            ("POST", f"{github.root}/labels", preset[WAIT]),
        ])
        self.assertEqual(output.getvalue().splitlines(), [
            f"Outside preset catalog: {name!r}"
            for name in ("legacy, test", "obsolete", "old-issue", "old-pr")
        ])
