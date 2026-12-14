"""Replay inconsistent snapshots and interrupted writes for lane reconciliation."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_pr_policy import (
        FakeGitHub, LANE, WAIT, TOOLS, commands_for, decode, encode, label_names, policy_for_test,
        promote_with_mock_gh, pull, read_state, require_admitted,
    )
else:
    from test_pr_policy import (
        FakeGitHub, LANE, WAIT, TOOLS, commands_for, decode, encode, label_names, policy_for_test,
        promote_with_mock_gh, pull, read_state, require_admitted,
    )

DOCS = "lane:docs"


def waiting(number, lane=LANE):
    return pull(number, lane, WAIT, draft=True)


def ready(github):
    return sorted(n for n, pr in github.open_pulls.items() if pr["state"] == "open" and not pr["draft"])


def two_lanes():
    return policy_for_test(lane_cap=1, lanes=[LANE, DOCS], lane_paths={LANE: ["*"], DOCS: ["*.md"]})


def interrupted():
    github = FakeGitHub(waiting(1), waiting(2), waiting(3, DOCS))
    github.files[3] = ["guide.md"]
    policy = two_lanes()
    with patch.object(github, "gh", side_effect=KeyboardInterrupt):
        try:
            promote_with_mock_gh(github, policy)
        except KeyboardInterrupt:
            pass
    policy.state = decode(github.comment)
    return github, policy


class ClosureTests(unittest.TestCase):
    def test_stale_close_after_reopen_preserves_capacity_and_exemption(self):
        for omit, repeat in ((False, True), (False, False), (True, True)):
            with self.subTest(omit=omit, repeat=repeat):
                github = FakeGitHub(*(pull(n, LANE) for n in range(1, 4)), waiting(4))
                github.events[1] = [{"event": "reopened", "created_at": "2026-02-01T00:00:00Z", "id": 10}]
                policy = policy_for_test()
                policy.state["verified"] = {"1": ["1" * 40, 10]}
                promote_with_mock_gh(github, policy)
                saved = copy.deepcopy(policy.state)
                actual = github.pull
                closed = {**actual(1), "state": "closed"}
                seen = []

                def stale(n):
                    if n == 1 and (repeat or not seen):
                        seen.append(n)
                        return closed
                    return actual(n)

                rows = github.pulls()[int(omit):]
                with patch.object(github, "pull", side_effect=stale), patch.object(github, "pulls", return_value=rows):
                    with self.assertRaisesRegex(ValueError, "PRs .*1"):
                        promote_with_mock_gh(github, policy)
                self.assertEqual(saved, decode(github.comment))
                self.assertEqual(ready(github), [1, 2, 3])
                self.assertFalse(commands_for(github, 4))

    def test_one_stale_read_cannot_park_a_migration_incumbent(self):
        github = FakeGitHub(*(pull(n, LANE) for n in range(1, 5)))
        policy = policy_for_test()
        policy.state["verified"] = {str(n): [str(n) * 40, None] for n in range(1, 5)}
        promote_with_mock_gh(github, policy)
        actual = github.pull
        stale = [{**actual(1), "state": "closed"}]
        with patch.object(github, "pull", side_effect=lambda n: stale.pop() if n == 1 and stale else actual(n)):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, policy)
        self.assertEqual(ready(github), [1, 2, 3, 4])
        self.assertIn("1", decode(github.comment)["verified"])

    def test_closed_read_and_timeline_cannot_overrule_the_open_list(self):
        github = FakeGitHub(pull(1, LANE), waiting(2), waiting(3, DOCS))
        policy = two_lanes()
        github.files[3] = ["a.md"]
        github.open_pulls[3]["labels"] = [{"name": DOCS}]
        promote_with_mock_gh(github, policy)
        github.add_label(3, WAIT)
        original = github.pulls()
        github.events[1] = [{"event": "closed", "id": 30, "created_at": "2026-02-01T00:00:00Z"}]
        del github.open_pulls[1]
        with patch.object(github, "pulls", return_value=original):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, policy)
        self.assertIn("1", policy.state["entries"])
        self.assertFalse(ready(github))

    def test_newer_reopen_vetoes_stale_closed_read_and_omission(self):
        github = FakeGitHub(pull(1, LANE), waiting(2))
        policy = policy_for_test(lane_cap=1)
        promote_with_mock_gh(github, policy)
        policy.state["verified"] = {"1": ["1" * 40, None]}
        github.events[1] = [{"event": "reopened", "id": 31, "created_at": "2026-02-01T00:00:00Z"}]
        live = github.pull
        stale = {**live(1), "state": "closed"}
        with patch.object(github, "pulls", return_value=[live(2)]), patch.object(
                github, "pull", side_effect=lambda n: stale if n == 1 else live(n)):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, policy)
        self.assertIn("1", policy.state["entries"])
        self.assertIn("1", policy.state["verified"])
        self.assertFalse(commands_for(github, 2))

    def test_open_pr_missing_from_list_preserves_capacity(self):
        github = FakeGitHub(pull(1, LANE), waiting(2))
        policy = policy_for_test(lane_cap=1)
        promote_with_mock_gh(github, policy)
        with patch.object(github, "pulls", return_value=[github.pull(2)]):
            with self.assertRaisesRegex(ValueError, "PRs .*1"):
                promote_with_mock_gh(github, policy)
        self.assertEqual(ready(github), [1])
        self.assertIn("1", policy.state["entries"])
        self.assertFalse(commands_for(github, 2))

    def test_genuine_closure_requires_timeline_confirmation(self):
        github = FakeGitHub(pull(1, LANE), waiting(2))
        policy = policy_for_test(lane_cap=1)
        promote_with_mock_gh(github, policy)
        del github.open_pulls[1]
        with self.assertRaisesRegex(ValueError, "PRs .*1"):
            promote_with_mock_gh(github, policy)
        self.assertFalse(commands_for(github, 2))
        github.events[1] = [{"event": "closed", "created_at": "2026-04-01T00:00:00Z", "id": 11}]
        promote_with_mock_gh(github, policy)
        self.assertEqual(ready(github), [2])
        self.assertNotIn("1", policy.state["entries"])


class RecoveryTests(unittest.TestCase):
    def reconcile_cleanly(self, github, policy, **kwargs):
        try:
            promote_with_mock_gh(github, policy, **kwargs)
        except ValueError as exc:
            self.fail(f"Confirmed draft must recover without blocking the pass: {exc}")

    def test_reopened_draft_releases_reservation_across_four_passes(self):
        github, policy = interrupted()
        initial_id = policy.state["entries"]["1"]["id"]
        draft = github.pull(1)
        github.close(1)
        github.events[1][-1]["created_at"] = "2026-02-01T00:00:00Z"
        github.open_pulls[1] = draft
        github.sequence += 1
        github.events[1].append({
            "event": "reopened", "id": github.sequence, "created_at": "2026-02-01T00:00:01Z",
        })
        outcomes = []
        with patch("pr_hygiene.count_changed_lines", return_value=3):
            for options in ({}, {}, {"root": TOOLS}, {}):
                policy = two_lanes()
                policy.state = decode(github.comment)
                try:
                    promote_with_mock_gh(github, policy, **options)
                except ValueError as error:
                    outcomes.append(str(error))
                else:
                    outcomes.append("success")
        self.assertEqual(outcomes, ["success"] * 4)
        self.assertEqual(ready(github), [1, 3])
        self.assertNotIn("1", github.journal[1]["entries"])
        self.assertGreater(policy.state["entries"]["1"]["id"], initial_id)
        self.assertEqual(policy.state["entries"]["1"]["phase"], "ready")

    def test_a_same_pass_reservation_keeps_its_slot_on_draft_read(self):
        from promote_waiting import Writer

        github = FakeGitHub(waiting(1))
        policy = two_lanes()
        writer = Writer(github, policy)
        pr = github.pull(1)
        writer.begin(pr, "reserved", None, {LANE})
        with self.assertRaisesRegex(ValueError, "Unconfirmed reservation"):
            writer.observe_draft(pr, pr, policy.state["entries"]["1"], None)
        self.assertEqual(policy.state["entries"]["1"]["phase"], "reserved")

    def test_interrupted_push_only_reads_and_reclassifies_its_target(self):
        github, policy = interrupted()
        self.assertEqual(policy.state["entries"]["1"]["phase"], "reserved")
        github.open_pulls[1]["head"]["sha"] = "a" * 40
        github.files[1] = ["changed.md"]
        with patch.object(github, "pull", wraps=github.pull) as reads, patch(
                "pr_hygiene.count_changed_lines", return_value=3):
            self.reconcile_cleanly(github, policy, target=1, root=TOOLS)
        self.assertEqual({call.args[0] for call in reads.call_args_list}, {1})
        self.assertNotIn("1", policy.state["entries"])
        self.assertIn(DOCS, label_names(github.pull(1)))
        promote_with_mock_gh(github, policy)
        self.assertEqual(ready(github), [1, 2])
        self.assertEqual(policy.state["entries"]["1"]["head"], "a" * 40)

    def test_reserved_draft_is_released_before_new_allocation(self):
        for case in ("same", "push", "new-draft", "marker-gone"):
            with self.subTest(case=case):
                github, policy = interrupted()
                if case == "push":
                    github.open_pulls[1]["head"]["sha"] = "b" * 40
                elif case == "new-draft":
                    github.change_draft(1, False)
                    github.change_draft(1, True)
                elif case == "marker-gone":
                    github.remove_label(1, WAIT)
                self.reconcile_cleanly(github, policy)
                self.assertNotIn("1", github.journal[1]["entries"])
                self.assertEqual(ready(github), [2, 3] if case == "marker-gone" else [1, 3])

    def test_one_unreadable_reservation_does_not_block_another_lane(self):
        github, policy = interrupted()
        actual = github.pull

        def fail_one(number):
            if number == 1:
                raise ValueError("unavailable")
            return actual(number)

        with patch.object(github, "pull", side_effect=fail_one), self.assertRaisesRegex(ValueError, "PRs .*1"):
            promote_with_mock_gh(github, policy)
        self.assertEqual(ready(github), [3])
        self.assertEqual(policy.state["entries"]["1"]["phase"], "reserved")

    def test_scheduled_pass_reclassifies_new_head_before_saving_or_allocating(self):
        for files in (["doc.md"], ["code.py", "doc.md"]):
            with self.subTest(files=files):
                github = FakeGitHub(pull(1, LANE))
                policy = two_lanes()
                promote_with_mock_gh(github, policy)
                github.open_pulls[1]["head"]["sha"] = "b" * 40
                github.open_pulls[2] = waiting(2, DOCS)
                github.files = {1: files, 2: ["waiting.md"]}
                promote_with_mock_gh(github, policy)
                self.assertEqual(ready(github), [1])
                self.assertFalse(commands_for(github, 2))
                expected = {DOCS} if len(files) == 1 else {DOCS, LANE}
                self.assertEqual(policy.pr_lanes(github.pull(1)), expected)
                for state in github.journal:
                    row = state["entries"]["1"]
                    if row["head"] == "b" * 40:
                        self.assertEqual(set(row["lanes"]), expected)


class LedgerTests(unittest.TestCase):
    def test_negative_empty_ledger_is_invalid(self):
        policy = policy_for_test()
        policy.state["serial"] = -1
        github = FakeGitHub(waiting(1))
        with self.assertRaisesRegex(ValueError, "Invalid lane"):
            promote_with_mock_gh(github, policy)
        self.assertFalse(github.commands)

    def test_corrupt_ledger_cannot_admit_or_dispatch(self):
        for damage in ("negative", "rewound", "row-id", "duplicate", "invalid-phase"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                github = FakeGitHub(pull(1, LANE), pull(2, LANE))
                policy = policy_for_test()
                promote_with_mock_gh(github, policy)
                github.open_pulls[3] = waiting(3)
                state = decode(github.comment)
                row = state["entries"]["1"]
                if damage == "negative":
                    state["serial"] = -1
                elif damage == "rewound":
                    state["serial"] = 0
                elif damage == "row-id":
                    row["number"] = 9
                elif damage == "duplicate":
                    row["id"] = state["entries"]["2"]["id"]
                else:
                    row["phase"] = "unknown"
                github.comment["body"] = encode(state)
                root = Path(tmp)
                (root / ".github").mkdir()
                (root / ".github/lane-state.json").write_text(json.dumps({"comment_id": 99, "rollout": 401}))
                with self.assertRaisesRegex(ValueError, "Invalid lane"):
                    read_state(github, root)
                policy.state = state
                with self.assertRaisesRegex(ValueError, "Invalid lane"):
                    require_admitted(github, policy, 1)
                with self.assertRaisesRegex(ValueError, "Invalid lane"):
                    promote_with_mock_gh(github, policy)
                self.assertFalse(commands_for(github, 3))
                self.assertEqual(len(github.runs), 2)
