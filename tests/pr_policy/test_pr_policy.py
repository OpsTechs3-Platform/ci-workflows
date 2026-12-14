import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import ANY, patch
from urllib.parse import urlsplit


TOOLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOLS))

from github_policy import label_names, load_labels
if __package__:
    from .test_hygiene import HygieneGitHub, LANE, WAIT, REBASE, pull
else:
    from test_hygiene import HygieneGitHub, LANE, WAIT, REBASE, pull
from lane_migrate import activate, apply, migrate
from lane_state import decode, encode, read_state
from promote_waiting import Writer, promote
from lane_admission import Policy, check_declarations, require_admitted


STATE = "repos/example/project/issues/comments/99"


class FakeGitHub(HygieneGitHub):
    def __init__(self, *pulls):
        super().__init__(*pulls)
        self.events = {}
        self.commands = []
        self.journal = []
        self.comment = None
        self.snapshot = None
        self.merged = True
        self.runs = []
        self.visible = True
        self.sequence = 100
        self.before_promotion = lambda: None

    def change_draft(self, number, draft):
        self.sequence += 1
        self.open_pulls[number]["draft"] = draft
        self.events.setdefault(number, []).append({
            "id": self.sequence, "event": "converted_to_draft" if draft else "ready_for_review",
            "created_at": f"2026-03-01T00:00:{self.sequence - 100:02d}Z",
        })

    def gh(self, command, **kwargs):
        self.commands.append(command)
        if command[:3] == ["gh", "pr", "ready"]:
            number = int(command[3])
            if "--undo" not in command:
                self.before_promotion()
            self.change_draft(number, "--undo" in command)
        elif command[:3] == ["gh", "workflow", "run"]:
            # Retain compatibility with the pre-transition command for regression probes.
            fields = dict(arg.split("=", 1) for arg in command if "=" in arg)
            self.runs.append({"id": len(self.runs) + 1, "head_branch": command[5],
                              "head_sha": fields["head"], "event": "workflow_dispatch",
                              "actor": {"login": "github-actions[bot]"},
                              "display_title": f"Lane PR {fields['pr']} transition {fields.get('transition')}",
                              "status": "completed", "conclusion": "success"})
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0)

    def api(self, path, *, method="GET", data=None, paginate=False):
        if path.startswith(self.root + "/actions/workflows/ci.yml/runs?"):
            return {"workflow_runs": self.runs if self.visible else []}
        if path == self.root + "/issues/comments/98":
            return self.snapshot
        if path == STATE or path == self.root + "/issues/401/comments":
            if method in ("POST", "PATCH"):
                comment = {"body": data["body"], "user": {"login": "github-actions[bot]"},
                           "issue_url": "/" + self.root + "/issues/401"}
                if method == "POST" and '"rollout":' in data["body"]:
                    self.snapshot = {**comment, "id": 98}
                    return self.snapshot
                self.comment = {**comment, "id": 99}
                self.journal.append(decode(self.comment))
            return self.comment
        if path == "graphql" and "mutation" in data["query"]:
            self.writes.append((method, path, data))
            number = int(data["variables"]["id"])
            operation = re.match(r"mutation\(\$id: ID!\) \{ (\w+)", data["query"])[1]
            draft = operation == "convertPullRequestToDraft"
            if not draft:
                self.before_promotion()
            self.change_draft(number, draft)
            return {"data": {operation: {"pullRequest": {"isDraft": draft}}}}

        if path == self.root + "/pulls/401":
            return {"merged": self.merged}
        if urlsplit(path).path.endswith("/timeline"):
            return self.events.get(int(path.split("/")[-2]), [])
        return super().api(path, method=method, data=data, paginate=paginate)

    def close(self, number):
        del self.open_pulls[number]
        self.sequence += 1
        self.events.setdefault(number, []).append({
            "event": "closed", "id": self.sequence, "created_at": "2026-04-01T00:00:00Z",
        })

    def transitions(self):
        return [(int(data["variables"]["id"]), "convertPullRequestToDraft" in data["query"])
                for method, path, data in self.writes if method == "POST" and path == "graphql"]


def policy_for_test(active=True, **overrides):
    settings = {"lanes": [LANE], "lane_paths": {LANE: ["*"]}, "pr_workflow": "ci.yml"}
    policy = Policy(load_labels(), {**settings, **overrides})
    policy.state_path = STATE
    policy.state["active"] = active
    return policy


def dispatch_command(number):
    return ["gh", "workflow", "run", "ci.yml", "--ref", f"work/{number}", "-f", f"pr={number}",
            "-f", f"head={str(number) * 40}", "-f", ANY, "--repo", "example/project"]


def commands_for(github, number):
    return [cmd for cmd in github.commands if cmd[3] == str(number) or f"pr={number}" in cmd]


def promote_with_mock_gh(github, policy, **kwargs):
    def run(_github, *args):
        return github.gh(["gh", *args, "--repo", github.repo])

    with patch("promote_waiting.run_gh", side_effect=run), patch("promote_waiting.time.sleep"):
        if kwargs:
            Writer(github, policy).reconcile(**kwargs)
        else:
            promote(github, policy)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy_for_test()

    def test_fourth_ready_pr_is_parked_and_oldest_waiting_is_promoted(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)), pull(5, LANE, WAIT, draft=True))
        with self.assertRaisesRegex(ValueError, "waiting for a ready slot"):
            require_admitted(github, self.policy, 4)
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.transitions(), [(4, True)])
        self.assertEqual(github.pull(4)["state"], "open")
        self.assertEqual(label_names(github.pull(4)), {LANE, WAIT})
        self.assertEqual(len(github.writes), 2)
        self.assertEqual(github.writes[0][1], f"{github.root}/issues/4/labels")

        github.close(2)
        promote_with_mock_gh(github, self.policy)
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(commands_for(github, 4), [
            dispatch_command(4),
            ["gh", "pr", "ready", "4", "--repo", github.repo],
            dispatch_command(4),
        ])
        self.assertFalse(github.pull(4)["draft"])
        self.assertEqual(label_names(github.pull(4)), {LANE})
        self.assertTrue(github.pull(5)["draft"])

    def test_long_lived_draft_goes_to_the_end_of_the_ready_line(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        github.events[1] = [{"event": "ready_for_review", "id": 11, "created_at": "2026-02-01T00:00:00Z"}]
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.transitions(), [(1, True)])

    def test_enforcement_waits_for_migration_readback(self):
        policy = policy_for_test(active=False)
        github = FakeGitHub(pull(1), *(pull(i, LANE) for i in range(2, 6)),
                            pull(6, LANE, WAIT, draft=True))
        require_admitted(github, policy, 1)
        promote_with_mock_gh(github, policy, target=5, root=TOOLS)
        promote_with_mock_gh(github, policy)
        self.assertEqual(github.writes, [])

    def test_ready_prs_at_cutover_keep_their_slots_after_labels_change(self):
        policy = policy_for_test()
        policy.state["verified"] = {str(i): [str(i) * 40, None] for i in range(1, 5)}
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 6)))
        github.events[1] = [{"event": "labeled", "label": {"name": LANE},
                             "created_at": "2026-02-01T00:00:00Z"}]
        require_admitted(github, policy, 4)
        promote_with_mock_gh(github, policy)
        self.assertEqual(github.transitions(), [(5, True)])
        self.assertTrue(all(not github.pull(number)["draft"] for number in range(1, 5)))

    def test_parking_rechecks_capacity_if_a_pr_closes(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        first_census = github.pulls()
        github.close(1)
        live = github.pulls()
        with patch.object(github, "pulls", side_effect=[first_census, first_census, live, live, live]):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.writes, [])

    def test_parking_rechecks_capacity_after_adding_the_marker(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        add_label = github.add_label

        def add_and_close(number, label):
            add_label(number, label)
            github.close(1)

        with patch.object(github, "add_label", side_effect=add_and_close):
            promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.transitions(), [])
        self.assertEqual(label_names(github.pull(4)), {LANE})

    def test_drafts_do_not_count(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, draft=True), pull(4, LANE))
        require_admitted(github, self.policy, 4)
        self.assertEqual(len(self.policy.ready_by_lane(github.pulls())[LANE]), 3)
        self.assertEqual(github.writes, [])

    def test_multi_lane_draft_waits_for_capacity_in_every_lane(self):
        policy = policy_for_test(lanes=[LANE, "lane:docs"], lane_cap=1,
                                 lane_paths={LANE: ["ci/*"], "lane:docs": ["*.md"]})
        github = FakeGitHub(pull(1, "lane:docs"), pull(2, LANE, "lane:docs", WAIT, draft=True))
        github.files[1] = ["doc.md"]
        github.files[2] = ["ci/workflow.md"]
        promote_with_mock_gh(github, policy)
        self.assertFalse(commands_for(github, 2))
        github.close(1)
        promote_with_mock_gh(github, policy)
        ready = policy.ready_by_lane(github.pulls())
        self.assertEqual([pr["number"] for pr in ready[LANE]], [2])
        self.assertEqual(ready[LANE], ready["lane:docs"])
        self.assertEqual(len(commands_for(github, 2)), 2)

    def test_gate_rejects_wrong_or_partial_lane_sets(self):
        policy = policy_for_test(lanes=[LANE, "lane:docs"],
                                 lane_paths={LANE: ["ci/*"], "lane:docs": ["*.md"]})
        github = FakeGitHub(pull(1, LANE))
        github.files[1] = ["ci/test.py", "guide.md"]
        with self.assertRaisesRegex(ValueError, "changed paths"):
            require_admitted(github, policy, 1)
        github.add_label(1, "lane:docs")
        require_admitted(github, policy, 1)

    def test_labeler_reconciles_draft_paths_and_size_and_preserves_declarations(self):
        github = FakeGitHub(pull(1, "lane:docs", "size:xl", "preview", "context-increase",
                                 "ci-budget-increase", WAIT, draft=True))
        policy = policy_for_test(lanes=[LANE, "lane:docs", "lane:qa"],
                                 lane_paths={LANE: ["ci/*"], "lane:docs": ["*.md"], "lane:qa": ["*/tests/*"]})
        github.files[1] = ["ci/tests/check.py"]
        github.files.update({i: ["ci/workflow.py"] for i in (2, 3, 4)})
        github.open_pulls.update({i: pull(i, LANE) for i in (2, 3, 4)})
        with patch("pr_hygiene.count_changed_lines", return_value=10):
            promote_with_mock_gh(github, policy, target=1, root=TOOLS)
        self.assertEqual(label_names(github.pull(1)), {LANE, "lane:qa", "size:xs", WAIT,
                                                       "preview", "ci-budget-increase", "context-increase"})
        self.assertTrue(github.pull(1)["draft"])
        self.assertEqual([data["labels"][0] for method, _, data in github.writes if method == "POST"],
                         [LANE, "lane:qa", "size:xs"])

    def test_declarations_require_evidence(self):
        settings = {"context_budget": "context.json", "ci_budget": "budget.json"}
        with self.assertRaisesRegex(ValueError, "preview host"):
            check_declarations(pull(1, "preview"), settings)
        check_declarations(pull(1, "preview"), {"preview_host": "configured"})
        budget = pull(1, "ci-budget-increase")
        today = datetime.now(timezone.utc).date()
        budget["body"] = f"Reason: tests\nCost: one extra job\nExpires: {today}"
        for label, pr, row in (("context-increase", pull(1, "context-increase"), {"AGENTS.md": 10}),
                               ("ci-budget-increase", budget, {"jobs_cap": 10, "exception": {"max_days": 30}})):
            with self.subTest(label=label), patch("lane_admission.read_budget", return_value=row):
                with self.assertRaisesRegex(ValueError, "matching budget increase"):
                    check_declarations(pr, settings)
            with patch("lane_admission.read_budget", side_effect=[row, {**row, next(iter(row)): 11}]):
                check_declarations(pr, settings)

    def test_conflicting_pr_gets_rebase_label_and_stays_open(self):
        github = FakeGitHub(pull(1, LANE, mergeable=False))
        with patch("pr_hygiene.count_changed_lines", return_value=11):
            promote_with_mock_gh(github, self.policy, target=1, root=TOOLS)
            self.assertEqual(label_names(github.pull(1)), {LANE, REBASE, "size:s"})
            self.assertEqual(github.pull(1)["state"], "open")
            self.assertFalse(github.pull(1)["draft"])
            self.assertEqual(github.transitions(), [])

    def test_promotion_finishes_interrupted_marker_removal(self):
        github = FakeGitHub(pull(1, LANE, WAIT), pull(2, LANE, WAIT))
        waiting = {"event": "labeled", "label": {"name": WAIT}}
        ready = {"event": "ready_for_review", "id": 12, "created_at": "2026-02-01T00:00:00Z"}
        github.events = {1: [waiting, ready], 2: [ready, waiting]}
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(label_names(github.pull(1)), {LANE})
        self.assertEqual(label_names(github.pull(2)), {LANE})
        self.assertEqual(github.commands, [dispatch_command(1), dispatch_command(2)])
        self.assertEqual(github.transitions(), [])

    def test_promotion_rechecks_capacity_after_reading_oldest(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, WAIT, draft=True))
        original = github.pulls
        first = original()
        github.open_pulls[4] = pull(4, LANE)
        with patch.object(github, "pulls", side_effect=[first] + [original()] * 6):
            promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.writes, [])

    def test_promotion_rechecks_that_the_candidate_is_still_waiting(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, WAIT, draft=True))
        fetch = github.pull

        def files_after_marker_removal(number):
            github.open_pulls[number]["labels"] = [{"name": LANE}]
            return [{"filename": "code.py", "changes": 1}]

        with patch.object(github, "changed_files") as files:
            def classify(number):
                if number != 3 or sum(call.args == (3,) for call in files.call_args_list) == 1:
                    return [{"filename": "code.py"}]
                return files_after_marker_removal(number)
            files.side_effect = classify
            promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.writes, [])
        self.assertEqual(commands_for(github, 3), [])
        self.assertTrue(fetch(3)["draft"])

    def test_promotion_undoes_overshoot_and_dispatches_both_transitions(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, WAIT, draft=True))
        github.before_promotion = lambda: github.open_pulls.update({4: pull(4, LANE)})
        promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(3)["draft"])
        self.assertIn(WAIT, label_names(github.pull(3)))
        self.assertEqual(commands_for(github, 3), [
            ["gh", "pr", "ready", "3", "--repo", github.repo],
            dispatch_command(3),
            ["gh", "pr", "ready", "3", "--undo", "--repo", github.repo],
            dispatch_command(3),
        ])

    def test_dispatch_failure_restores_waiting_draft(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True))
        command = github.gh

        def fail_dispatch(args, **kwargs):
            if args[1] == "workflow":
                raise subprocess.CalledProcessError(1, args)
            return command(args, **kwargs)

        github.gh = fail_dispatch
        with self.assertRaisesRegex(ValueError, "PRs .*1"):
            promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(1)["draft"])
        self.assertIn(WAIT, label_names(github.pull(1)))

    def test_promotion_workflow_serializes_runs_and_limits_write_token(self):
        workflow = (TOOLS / ".github/workflows/promote.yml").read_text()
        self.assertIn("workflow_call:", workflow)
        self.assertIn("github.event.action == 'closed'", workflow)
        self.assertIn("github.event.action == 'converted_to_draft'", workflow)
        self.assertIn("github.event_name == 'schedule'", workflow)
        self.assertIn("group: pr-lane-writer-${{ github.repository }}", workflow.split("jobs:")[0])
        self.assertIn("cancel-in-progress: false", workflow)
        write_job = workflow.split("  promote:\n", 1)[1]
        self.assertIn("pull-requests: write\n      actions: write", write_job)
        self.assertNotIn("contents:", write_job)
        self.assertNotIn("secrets.", workflow)
        self.assertIn("python3 -B promote_waiting.py", write_job)


    def test_admission_recovers_after_bot_labeling(self):
        github = FakeGitHub(pull(1))
        with self.assertRaisesRegex(ValueError, "preset lane"):
            require_admitted(github, self.policy, 1)
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.commands, [dispatch_command(1)])
        require_admitted(github, self.policy, 1)

    def test_failed_reservation_write_cannot_mark_ready(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True))
        with patch("promote_waiting.save_state", side_effect=ValueError("not confirmed")):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        self.assertEqual(github.commands, [])
        self.assertTrue(github.pull(1)["draft"])

    def test_parking_rollback_and_repromotion_each_start_ci_at_the_same_head(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(4)["draft"])
        github.close(1)
        github.before_promotion = lambda: github.open_pulls.update({5: pull(5, LANE)})
        promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(4)["draft"])
        github.close(5)
        github.before_promotion = lambda: None
        promote_with_mock_gh(github, self.policy)
        self.assertFalse(github.pull(4)["draft"])
        self.assertEqual(commands_for(github, 4), [
            dispatch_command(4),
            ["gh", "pr", "ready", "4", "--repo", github.repo], dispatch_command(4),
            ["gh", "pr", "ready", "4", "--undo", "--repo", github.repo], dispatch_command(4),
            ["gh", "pr", "ready", "4", "--repo", github.repo], dispatch_command(4),
        ])

    def test_stale_lists_cannot_consume_the_same_slot_twice(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE),
                            pull(3, LANE, WAIT, draft=True), pull(4, LANE, WAIT, draft=True))
        stale = github.pulls()
        with patch.object(github, "pulls", return_value=stale):
            promote_with_mock_gh(github, self.policy)
            self.assertEqual([p["number"] for p in github.open_pulls.values() if not p["draft"]], [1, 2, 3])
            self.assertTrue(github.journal[-1]["entries"]["3"]["run_id"])
            # A new runner sees the same lagging list and reloads the durable reservation.
            fresh = policy_for_test()
            fresh.state = decode(github.comment)
            # Read-only admission has no writer-local memory of the first promotion.
            self.assertEqual([pr["number"] for pr in fresh.ready_by_lane(stale)[LANE]], [1, 2, 3])
            self.assertEqual([pr["number"] for pr in fresh.ready_by_lane(stale[:2])[LANE]], [1, 2, 3])
            promote_with_mock_gh(github, fresh)
            self.assertTrue(github.pull(4)["draft"])
        promote_with_mock_gh(github, fresh)
        self.assertEqual(fresh.state["entries"]["3"]["phase"], "ready")
        self.assertEqual(github.commands.count(dispatch_command(3)), 1)
        self.assertTrue(github.pull(4)["draft"])

    def test_census_that_regresses_after_acknowledgement_still_counts_the_first_write(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE),
                            pull(3, LANE, WAIT, draft=True), pull(4, LANE, WAIT, draft=True))
        stale = github.pulls()
        live = github.pulls

        def regressed():
            if github.journal and github.journal[-1]["entries"].get("3", {}).get("run_id"):
                return stale
            return live()

        with patch.object(github, "pulls", side_effect=regressed):
            promote_with_mock_gh(github, self.policy)
        self.assertFalse(github.pull(3)["draft"])
        self.assertTrue(github.pull(4)["draft"])
        self.assertNotIn(dispatch_command(4), github.commands)

    def test_reservation_precedes_ready_and_survives_interrupted_dispatch(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True))

        def check_marker():
            self.assertEqual(decode(github.comment)["entries"]["1"]["phase"], "reserved")

        github.before_promotion = check_marker
        with patch("promote_waiting.dispatch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            promote_with_mock_gh(github, self.policy)
        self.assertIn(WAIT, label_names(github.pull(1)))
        self.assertFalse(decode(github.comment)["entries"]["1"]["run_id"])
        github.remove_label(1, WAIT)
        policy = policy_for_test()
        policy.state = decode(github.comment)
        promote_with_mock_gh(github, policy)
        self.assertEqual(github.commands[-1], dispatch_command(1))
        self.assertEqual(policy.state["entries"]["1"]["run_id"], 1)

    def test_scheduled_pass_recovers_failed_parking_and_unmarked_overflow(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        with patch.object(github, "convert_to_draft", side_effect=ValueError("interrupted")):
            with self.assertRaisesRegex(ValueError, "PRs .*4"):
                promote_with_mock_gh(github, self.policy)
        self.assertIn(WAIT, label_names(github.pull(4)))
        self.assertFalse(github.pull(4)["draft"])
        promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(4)["draft"])
        self.assertEqual(commands_for(github, 4), [dispatch_command(4)])

    def test_waiting_without_lane_is_repaired_and_promoted(self):
        github = FakeGitHub(pull(1, WAIT, draft=True))
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(label_names(github.pull(1)), {LANE})
        self.assertFalse(github.pull(1)["draft"])
        self.assertEqual(github.commands[-1], dispatch_command(1))

    def test_unknown_ready_sibling_reserves_capacity_in_every_lane(self):
        policy = policy_for_test(lanes=[LANE, "lane:docs"], lane_paths={LANE: ["*"], "lane:docs": ["*.md"]})
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3), pull(4, LANE))
        with self.assertRaisesRegex(ValueError, "waiting for a ready slot"):
            require_admitted(github, policy, 4)
        self.assertEqual([p["number"] for p in policy.ready_by_lane(github.pulls())["lane:docs"]], [3])

    def test_dispatch_failure_is_isolated_to_one_pr_and_rollback_is_dispatched(self):
        policy = policy_for_test(lanes=[LANE, "lane:docs"], lane_paths={LANE: ["*"], "lane:docs": ["*.md"]})
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True), pull(2, "lane:docs", WAIT, draft=True))
        github.files[2] = ["README.md"]
        command = github.gh

        def refuse_ready_dispatch(args):
            if args == dispatch_command(1) and not github.pull(1)["draft"]:
                raise subprocess.CalledProcessError(1, args)
            return command(args)

        github.gh = refuse_ready_dispatch
        with self.assertRaisesRegex(ValueError, "PRs .*1"):
            promote_with_mock_gh(github, policy)
        self.assertTrue(github.pull(1)["draft"])
        self.assertIn(WAIT, label_names(github.pull(1)))
        self.assertIn(dispatch_command(1), github.commands)
        self.assertFalse(github.pull(2)["draft"])
        self.assertIn(dispatch_command(2), github.commands)

    def test_write_that_frees_a_slot_triggers_another_census(self):
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        original = github.convert_to_draft

        def close_during_parking(pr):
            original(pr)
            github.close(1)

        with patch.object(github, "convert_to_draft", side_effect=close_during_parking):
            promote_with_mock_gh(github, self.policy)
        self.assertFalse(github.pull(4)["draft"])
        self.assertEqual(github.commands.count(dispatch_command(4)), 2)

    def test_acknowledged_slot_survives_a_regressed_list_in_a_new_writer(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, WAIT, draft=True),
                            pull(4, LANE, WAIT, draft=True))
        stale = github.pulls()
        promote_with_mock_gh(github, self.policy)
        fresh = policy_for_test()
        fresh.state = decode(github.comment)
        with patch.object(github, "pulls", return_value=stale):
            promote_with_mock_gh(github, fresh)
        self.assertEqual([p["number"] for p in github.pulls() if not p["draft"]], [1, 2, 3])

    def test_omitted_promotion_and_stale_draft_cannot_lose_dispatch_or_reuse_slot(self):
        github = FakeGitHub(pull(1, LANE), pull(2, LANE), pull(3, LANE, WAIT, draft=True),
                            pull(4, LANE, WAIT, draft=True))
        stale = github.pulls()
        from promote_waiting import dispatch

        def stop(g, policy, pr):
            if pr["number"] == 3:
                raise KeyboardInterrupt
            dispatch(g, policy, pr)

        with patch("promote_waiting.dispatch", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            promote_with_mock_gh(github, self.policy)
        github.remove_label(3, WAIT)
        live = github.pull
        fresh = policy_for_test()
        fresh.state = decode(github.comment)
        with patch.object(github, "pulls", return_value=stale[:2] + stale[3:]), patch.object(
                github, "pull", side_effect=lambda n: stale[2] if n == 3 else live(n)):
            try:
                promote_with_mock_gh(github, fresh)
            except ValueError as error:
                self.assertIn("3", str(error))
        self.assertTrue(github.pull(4)["draft"])
        fresh.state = decode(github.comment)
        promote_with_mock_gh(github, fresh)
        self.assertTrue(any("pr=3" in command for command in github.commands))
        self.assertEqual([p["number"] for p in github.pulls() if not p["draft"]], [1, 2, 3])

    def test_lane_repair_survives_failure_of_first_save_after_label_write(self):
        github = FakeGitHub(pull(1))
        from promote_waiting import save_state

        def fail_after_repair(*args):
            if LANE in label_names(github.pull(1)):
                raise ValueError("interrupted after label write")
            save_state(*args)

        with patch("promote_waiting.save_state", side_effect=fail_after_repair):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        self.assertIn(LANE, label_names(github.pull(1)))
        fresh = policy_for_test()
        if github.comment:
            fresh.state = decode(github.comment)
        github.runs.clear()
        github.commands.clear()
        promote_with_mock_gh(github, fresh)
        self.assertTrue(any("pr=1" in command for command in github.commands))
        self.assertIsNotNone(fresh.state["entries"]["1"]["run_id"])

    def test_no_lane_write_before_the_obligation_is_saved(self):
        github = FakeGitHub(pull(1))
        with patch("promote_waiting.save_state", side_effect=ValueError("offline")):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        self.assertNotIn(LANE, label_names(github.pull(1)))

    def test_dispatch_requires_observation_and_failed_checks_are_replaced(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True))
        github.visible = False
        with self.assertRaisesRegex(ValueError, "PRs .*1"):
            promote_with_mock_gh(github, self.policy)
        self.assertIsNone(decode(github.comment)["entries"]["1"]["run_id"])
        self.assertIn(WAIT, label_names(github.pull(1)))
        github.visible = True
        promote_with_mock_gh(github, self.policy)
        self.assertNotIn(WAIT, label_names(github.pull(1)))
        self.assertEqual(len(github.runs), 1)
        github.runs[0]["conclusion"] = "failure"
        promote_with_mock_gh(github, self.policy)
        self.assertEqual(self.policy.state["entries"]["1"]["run_id"], 2)
        self.assertEqual(len(github.runs), 2)

    def test_admission_requires_writer_dispatch_after_activation(self):
        github = FakeGitHub(pull(1, LANE))
        with self.assertRaisesRegex(ValueError, "dispatch"):
            require_admitted(github, self.policy, 1, "")
        promote_with_mock_gh(github, self.policy)
        require_admitted(github, self.policy, 1, "1")
        promote_with_mock_gh(github, self.policy, target=1)
        with self.assertRaisesRegex(ValueError, "dispatch"):
            require_admitted(github, self.policy, 1, "1")
        require_admitted(github, self.policy, 1, "2")

    def test_delayed_timeline_retains_automated_transition_until_ready_event(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True))
        with patch.object(github, "timeline", return_value=[]):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        entry = decode(github.comment)["entries"]["1"]
        self.assertEqual(entry["phase"], "reserved")
        self.assertEqual(entry["run_id"], 1)
        fresh = policy_for_test()
        fresh.state = decode(github.comment)
        promote_with_mock_gh(github, fresh)
        current = fresh.state["entries"]["1"]
        self.assertEqual(current["phase"], "ready")
        self.assertEqual(current["event"], github.events[1][-1]["id"])
        self.assertEqual(entry["id"], current["id"])

    def test_conflicting_read_blocks_even_an_apparently_unused_slot(self):
        github = FakeGitHub(pull(1, LANE))
        promote_with_mock_gh(github, self.policy)
        github.open_pulls[2] = pull(2, LANE, WAIT, draft=True)
        actual = github.pull
        with patch.object(github, "pull", side_effect=lambda n: pull(1, LANE, draft=True) if n == 1 else actual(n)):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, self.policy)
        self.assertTrue(github.pull(2)["draft"])
        github.change_draft(1, True)
        promote_with_mock_gh(github, self.policy)
        self.assertNotIn("1", self.policy.state["entries"])
        self.assertFalse(github.pull(2)["draft"])

    def test_pre_write_interruption_releases_then_rechecks_oldest_candidate(self):
        github = FakeGitHub(pull(1, LANE, WAIT, draft=True), pull(2, LANE, WAIT, draft=True))
        policy = policy_for_test(lane_cap=1)
        with patch.object(github, "gh", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            promote_with_mock_gh(github, policy)
        policy.state = decode(github.comment)
        self.assertEqual(policy.state["entries"]["1"]["phase"], "reserved")
        promote_with_mock_gh(github, policy)
        self.assertFalse(github.pull(1)["draft"])
        self.assertTrue(github.pull(2)["draft"])
        self.assertGreater(policy.state["entries"]["1"]["id"], 1)

    def test_invalid_cap(self):
        for cap in (True, 0, -1):
            with self.assertRaisesRegex(ValueError, "positive integer"):
                policy_for_test(lane_cap=cap)

    def test_manual_ready_and_new_head_each_bind_a_fresh_transition(self):
        github = FakeGitHub(pull(1, LANE))
        promote_with_mock_gh(github, self.policy)
        github.change_draft(1, True)
        github.change_draft(1, False)
        promote_with_mock_gh(github, self.policy, target=1)
        github.open_pulls[1]["head"]["sha"] = "b" * 40
        promote_with_mock_gh(github, self.policy)
        self.assertEqual([run["display_title"] for run in github.runs],
                         [f"Lane PR 1 transition {i}" for i in (1, 2, 3)])
        self.assertEqual(decode(github.comment)["entries"]["1"]["run_id"], 3)

    def test_budget_expiry_uses_the_base_exception_limit(self):
        today = datetime.now(timezone.utc).date()
        budget = pull(1, "ci-budget-increase")
        settings = {"ci_budget": "budget.json"}
        for limit, offset, allowed in ((30, -1, False), (30, 0, True), (30, 30, True),
                                       (30, 31, False), (7, 8, False)):
            budget["body"] = f"Reason: tests\nCost: one job\nExpires: {today + timedelta(days=offset)}"
            base = {"jobs_cap": 1, "exception": {"max_days": limit}}
            with self.subTest(limit=limit, offset=offset), patch(
                    "lane_admission.read_budget", side_effect=[base, {"jobs_cap": 2, "exception": {"max_days": 60}}]):
                if allowed:
                    check_declarations(budget, settings)
                else:
                    with self.assertRaisesRegex(ValueError, "Expires"):
                        check_declarations(budget, settings)

    def test_dispatch_pr_workflow_defaults_true_and_validates_boolean(self):
        self.assertTrue(policy_for_test().dispatch_pr_workflow)
        self.assertFalse(policy_for_test(dispatch_pr_workflow=False).dispatch_pr_workflow)
        for bad in (0, 1, "false", None, []):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "dispatch_pr_workflow must be a boolean"):
                policy_for_test(dispatch_pr_workflow=bad)

    def test_dispatch_pr_workflow_false_parks_promotes_and_clears_waiting_without_dispatch(self):
        policy = policy_for_test(dispatch_pr_workflow=False)
        fork_pr = pull(4, LANE)
        fork_pr["head"]["repo"] = {"full_name": "external/fork"}
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 4)), fork_pr, pull(5, LANE, WAIT, draft=True))
        promote_with_mock_gh(github, policy)
        self.assertEqual(github.transitions(), [(4, True)])
        self.assertTrue(github.pull(4)["draft"])
        self.assertEqual(label_names(github.pull(4)), {LANE, WAIT})
        self.assertFalse(any(cmd[:3] == ["gh", "workflow", "run"] for cmd in github.commands))

        github.close(2)
        promote_with_mock_gh(github, policy)
        promote_with_mock_gh(github, policy)
        self.assertFalse(github.pull(4)["draft"])
        self.assertEqual(label_names(github.pull(4)), {LANE})
        self.assertTrue(github.pull(5)["draft"])
        self.assertFalse(any(cmd[:3] == ["gh", "workflow", "run"] for cmd in github.commands))
        self.assertEqual(github.runs, [])

    def test_dispatch_pr_workflow_false_promotes_parked_draft_after_new_push(self):
        policy = policy_for_test(dispatch_pr_workflow=False)
        github = FakeGitHub(*(pull(i, LANE) for i in range(1, 5)))
        promote_with_mock_gh(github, policy)
        self.assertTrue(github.pull(4)["draft"])
        self.assertEqual(policy.state["entries"]["4"]["phase"], "draft")
        self.assertIsNone(policy.state["entries"]["4"]["run_id"])

        new_head = "f" * 40
        github.open_pulls[4]["head"]["sha"] = new_head
        promote_with_mock_gh(github, policy)
        self.assertTrue(github.pull(4)["draft"])
        self.assertEqual(label_names(github.pull(4)), {LANE, WAIT})

        github.close(2)
        promote_with_mock_gh(github, policy)
        self.assertFalse(github.pull(4)["draft"])
        self.assertEqual(policy.state["entries"]["4"]["phase"], "ready")
        self.assertEqual(policy.state["entries"]["4"]["head"], new_head)
        self.assertEqual(label_names(github.pull(4)), {LANE})
        self.assertFalse(any(cmd[:3] == ["gh", "workflow", "run"] for cmd in github.commands))
        self.assertEqual(github.runs, [])

    def test_every_lane_writer_shares_one_repository_group(self):
        directory = TOOLS / ".github/workflows"
        for filename in ("lane-writer.yml", "promote.yml"):
            source = (directory / filename).read_text()
            self.assertIn("group: pr-lane-writer-${{ github.repository }}\n  cancel-in-progress: false",
                          source.split("jobs:")[0])
            self.assertEqual(source.count("concurrency:"), 1)
            self.assertIn("actions: write", source)
            self.assertIn("promote_waiting.py", source)
            self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", source)
            head_refs = re.findall(r"github\.event\.pull_request\.head[A-Za-z0-9_.]*", source)
            self.assertTrue(head_refs)
            self.assertEqual(set(head_refs), {"github.event.pull_request.head.repo.full_name"})
            for block in source.split("steps:\n")[1:]:
                step_body = re.split(r"\n  \S", block, maxsplit=1)[0]
                self.assertTrue(step_body.strip())
                self.assertNotIn("github.event.pull_request.head", step_body)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        subprocess.run(["git", "init", "--quiet", self.repo], check=True)
        settings = {
            "lanes": ["lane:backend", "lane:infra", LANE, "lane:qa", "lane:docs", "lane:security"],
            "lane_cap": 3,
            "lane_paths": {
                "lane:security": [".github/*privacy*"],
                LANE: [".github/workflows/*", ".github/ci-settings.json", ".github/tests/*"],
                "lane:qa": [".github/tests/*", "*/test_*.py", "*/tests/*"],
                "lane:docs": ["*.md", "docs/*"],
                "lane:infra": ["infra/*"],
                "lane:backend": ["*"],
            },
            "pr_workflow": "ci.yml",
        }
        self.policy = Policy(load_labels(), settings)
        self.github = FakeGitHub(pull(1), pull(2, "lane:old", draft=True),
                                 pull(3, "lane:infra"), pull(4))
        self.github.repo_labels = list(self.policy.labels.values())
        self.github.files = {
            1: [".github/workflows/ci.yml", "docs/index.html"],
            2: ["infra/machine.py"],
            3: ["README.md"],
            4: ["tool.py", "read.py", "docs/index.html"],
        }

    def test_dry_run_selects_lanes_and_makes_no_writes(self):
        with redirect_stdout(io.StringIO()) as output:
            migrate(self.github, self.policy, self.repo, dry_run=True)
        self.assertIn("PR #1 would use lane:ci, lane:docs", output.getvalue())
        self.assertIn("PR #4 would use lane:backend, lane:docs", output.getvalue())
        self.assertEqual(self.github.writes, [])

    def test_apply_reads_back_every_open_pr_and_is_idempotent(self):
        self.assertEqual(set(migrate(self.github, self.policy, self.repo, dry_run=False)), {"1", "3", "4"})
        self.assertEqual([label_names(self.github.pull(i)) for i in range(1, 5)],
                         [{LANE, "lane:docs", "size:xs"}, {"lane:infra", "size:xs"},
                          {"lane:docs", "size:xs"}, {"lane:backend", "lane:docs", "size:xs"}])
        self.assertTrue(self.github.pull(2)["draft"])
        self.github.writes.clear()
        self.assertEqual(set(migrate(self.github, self.policy, self.repo, dry_run=False)), {"1", "3", "4"})
        self.assertEqual(self.github.writes, [])

    def test_readback_refuses_activation_if_an_unknown_label_remains(self):
        self.github.open_pulls[1]["labels"] = [{"name": "outside-policy"}]
        with self.assertRaisesRegex(ValueError, "unknown labels"):
            migrate(self.github, self.policy, self.repo, dry_run=False)
        self.assertEqual(label_names(self.github.pull(1)), {LANE, "lane:docs", "size:xs", "outside-policy"})


    def test_activation_reconciles_new_pr_and_limits_exemptions_to_verified_cycles(self):
        binding = apply(self.github, self.policy, self.repo, 401)
        state_file = self.repo / ".github/lane-state.json"
        state_file.parent.mkdir()
        state_file.write_text(json.dumps(binding))
        self.policy.state_path, self.policy.state = read_state(self.github, self.repo)
        self.assertFalse(self.policy.active)
        self.github.open_pulls[5] = pull(5)
        self.github.open_pulls[1]["head"]["sha"] = "a" * 40
        self.github.open_pulls[3]["labels"] = []
        self.github.events[4] = [{"event": "ready_for_review", "id": 7,
                                  "created_at": self.github.pull(4)["created_at"]}]
        activate(self.github, self.policy, self.repo)
        self.assertEqual(self.policy.state["verified"], {"3": ["3" * 40, None]})
        self.assertTrue(decode(self.github.comment)["active"])
        self.assertIn("lane:backend", label_names(self.github.pull(5)))
        self.assertIn("lane:docs", label_names(self.github.pull(3)))

    def test_activation_requires_migration_and_reviewed_state_binding(self):
        source = (TOOLS / ".github/workflows/lane-writer.yml").read_text()
        self.assertIn("activate", source)
        self.assertIn("lane_migrate.py", source)
        self.assertIn("promote_waiting.py", source)
        self.assertLess(source.index("lane_migrate.py"), source.index("promote_waiting.py"))
        with self.assertRaisesRegex(ValueError, "Bind"):
            activate(self.github, self.policy, self.repo)

    def bind(self):
        binding = apply(self.github, self.policy, self.repo, 401)
        state_file = self.repo / ".github/lane-state.json"
        state_file.parent.mkdir()
        state_file.write_text(json.dumps(binding or {"comment_id": 99}))
        self.policy.state_path, self.policy.state = read_state(self.github, self.repo)

    def test_edited_bot_snapshot_cannot_extend_exemptions(self):
        self.bind()
        self.github.open_pulls[5] = pull(5)
        comment = self.github.snapshot or self.github.comment
        data = decode(comment)
        data["verified"]["5"] = ["5" * 40, None]
        comment["body"] = encode(data)
        self.policy.state_path, self.policy.state = read_state(self.github, self.repo)
        with self.assertRaisesRegex(ValueError, "snapshot"):
            activate(self.github, self.policy, self.repo)
        self.assertFalse(self.policy.active)

    def test_snapshot_on_a_different_issue_cannot_activate(self):
        self.bind()
        comment = self.github.snapshot or self.github.comment
        comment["issue_url"] = "/" + self.github.root + "/issues/999"
        with self.assertRaisesRegex(ValueError, "rollout PR"):
            activate(self.github, self.policy, self.repo)

    def test_rollout_must_be_merged_at_apply_and_activation(self):
        self.github.merged = False
        with self.assertRaisesRegex(ValueError, "merged"):
            apply(self.github, self.policy, self.repo, 401)
        self.assertFalse(self.github.writes)
        self.github.merged = True
        self.bind()
        self.github.merged = False
        with self.assertRaisesRegex(ValueError, "merged"):
            activate(self.github, self.policy, self.repo)

    def test_activation_refuses_failed_delta_readback(self):
        self.bind()
        self.github.open_pulls[5] = pull(5, "outside-policy")
        with self.assertRaisesRegex(ValueError, "unknown labels"):
            activate(self.github, self.policy, self.repo)
        self.assertFalse(decode(self.github.comment)["active"])

    def test_same_second_new_ready_cycle_loses_exemption(self):
        policy = policy_for_test(lane_cap=1)
        github = FakeGitHub(pull(1, LANE), pull(2, LANE))
        policy.state["verified"] = {"1": ["1" * 40, None], "2": ["2" * 40, 11]}
        github.events[2] = [{"event": "ready_for_review", "id": 11, "created_at": github.pull(2)["created_at"]}]
        require_admitted(github, policy, 2)
        github.events[2].append({**github.events[2][0], "id": 12})
        with self.assertRaisesRegex(ValueError, "waiting for a ready slot"):
            require_admitted(github, policy, 2)
        github.events[2].pop()
        github.open_pulls[2]["head"]["sha"] = "a" * 40
        with self.assertRaisesRegex(ValueError, "waiting for a ready slot"):
            require_admitted(github, policy, 2)

    def test_lane_state_cli_passes_repo_root_and_defaults_to_cwd(self):
        import lane_state
        env = {
            "GITHUB_REPOSITORY": "acme/demo",
            "PR_NUMBER": "42",
            "PR_HEAD": "a" * 40,
            "TRANSITION": "7",
            "GITHUB_RUN_ID": "99",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        custom = self.repo / "policy-bundle"
        with (patch.dict(os.environ, env, clear=False),
              patch("lane_state.GitHub", return_value="gh-client") as gh_cls,
              patch("lane_state.confirm_run") as confirm):
            lane_state.main(["--repo-root", str(custom)])
            gh_cls.assert_called_once_with("acme/demo")
            confirm.assert_called_once_with("gh-client", custom, 42, "a" * 40, "7", 99, 2)
            confirm.reset_mock()
            lane_state.main([])
            confirm.assert_called_once_with("gh-client", Path.cwd(), 42, "a" * 40, "7", 99, 2)

if __name__ == "__main__":
    unittest.main()
