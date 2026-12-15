"""Exercise the verdict and policy refresh with offline GitHub responses."""

import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
REPO = "org/repo"
HEAD, BASE, OLD, LIVE, BLOB = (c * 40 for c in "abcde")
PATH = "lane_admission.py"
POLICY = json.loads((ROOT / ".github/critical-paths.json").read_text())
REVIEWER = POLICY["reviewerAccountIds"][0]


def script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / ".github" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = script("critical-review")
refresh = script("policy-reeval")


def pr(number=7):
    return {
        "number": number, "state": "open", "draft": False, "changed_files": 1,
        "base": {"ref": "main", "sha": BASE},
        "head": {"sha": HEAD, "ref": "topic", "repo": {"full_name": REPO}},
    }


def verdict(value="GO", sha=HEAD, author=REVIEWER):
    return {"id": 1, "body": f"VERDICT: {value} {sha}", "user": {"id": author}}


class CriticalReview(unittest.TestCase):
    def setUp(self):
        self.files = [[{"filename": PATH, "status": "modified"}]]
        self.comments = [[]]
        self.blobs = {HEAD: BLOB, OLD: BLOB}
        self.policy = BASE
        self.tip = BASE
        self.policy_files = {review.POLICY_PATH: BLOB, ".github/critical-review.py": BLOB}
        self.live_files = self.policy_files.copy()

    def github(self, *args):
        endpoint = args[-1].removeprefix(f"repos/{REPO}/")
        if endpoint == f"contents/{review.POLICY_PATH}?ref={self.policy}":
            return POLICY
        if endpoint == "pulls/7":
            return pr()
        if endpoint == "pulls/7/files?per_page=100":
            return self.files
        if endpoint == "issues/7/comments?per_page=100":
            return self.comments
        if endpoint.startswith("git/commits/"):
            sha = endpoint.split("/")[-1]
            return {"sha": sha, "tree": {"sha": sha}}
        if endpoint.startswith("git/trees/"):
            sha = endpoint.split("/")[-1].split("?")[0]
            blob = self.blobs[sha]
            entry = {"path": PATH, "mode": "100644", "type": "blob", "sha": blob}
            return {"sha": sha, "truncated": False, "tree": [entry] if blob else []}
        if endpoint.startswith("contents/.github?ref="):
            files = {BASE: self.policy_files, LIVE: self.live_files}[endpoint.split("=")[1]]
            return [{"path": path, "type": "file", "sha": sha} for path, sha in files.items()]
        if endpoint == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.tip}}
        self.fail(f"Unexpected API call {endpoint}")

    def check(self):
        with patch.object(review, "github", side_effect=self.github) as api:
            review.check("pull_request", {"pull_request": pr()}, REPO, "refs/pull/7/merge",
                         BASE, self.policy)
        return [call.args[-1] for call in api.call_args_list]

    def test_docs_need_no_comments(self):
        self.files[0][0]["filename"] = "DELIVERY.md"
        self.assertFalse(any("/comments" in url for url in self.check()))

    def test_release_gates_require_go(self):
        for path in (PATH, "promote_waiting.py", ".github/workflows/ci.yml",
                     ".github/scripts/verify_ci_gate.py", ".github/critical-review.py",
                     review.POLICY_PATH, "labels.json", "tests/pr_policy/test_pr_policy.py"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "needs a VERDICT"):
                self.files[0][0]["filename"] = path
                self.check()

    def test_rename_checks_old_path(self):
        self.files = [[{"filename": "notes", "previous_filename": PATH, "status": "renamed"}]]
        with self.assertRaisesRegex(ValueError, "needs a VERDICT"):
            self.check()

    def test_head_go_and_unlisted_newer_comment(self):
        self.comments = [[verdict()], [verdict("NO_GO", author=0)]]
        self.check()

    def test_unlisted_go_ignored(self):
        self.comments = [[verdict(author=0)]]
        with self.assertRaisesRegex(ValueError, "needs a VERDICT"):
            self.check()

    def test_newest_no_go_or_malformed_decides(self):
        for comment in (verdict("NO_GO"), verdict(sha="short")):
            self.comments = [[verdict()], [comment]]
            with self.assertRaisesRegex(ValueError, "NO_GO|malformed"):
                self.check()

    def test_older_go_identical_or_both_deleted(self):
        self.comments = [[verdict(sha=OLD)]]
        self.check()
        self.blobs = {HEAD: None, OLD: None}
        self.check()

    def test_older_go_changed_added_or_removed(self):
        self.comments = [[verdict(sha=OLD)]]
        for before, after in ((BLOB, BASE), (None, BLOB), (BLOB, None)):
            self.blobs = {HEAD: after, OLD: before}
            with self.assertRaisesRegex(ValueError, "changed critical paths"):
                self.check()

    def test_api_error_propagates(self):
        with patch.object(review.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "gh")):
            with self.assertRaises(subprocess.CalledProcessError):
                review.check("pull_request", {"pull_request": pr()}, REPO, "refs/pull/7/merge",
                             BASE, BASE)

    def test_incomplete_file_snapshot(self):
        self.files = [[]]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.check()

    def test_closed_pr_is_not_a_valid_snapshot(self):
        with patch.object(review, "github", return_value={**pr(), "state": "closed"}), \
                self.assertRaisesRegex(ValueError, "no complete changed-file snapshot"):
            review.pr_snapshot("pulls/7", 7)

    def test_missing_policy_on_tested_base_rejects_current_go(self):
        self.policy = self.tip = LIVE
        self.comments = [[verdict()]]
        for path in self.live_files:
            self.policy_files = self.live_files.copy()
            del self.policy_files[path]
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Incomplete critical review"):
                self.check()

    def test_stale_policy_or_checker_rejects_even_current_go(self):
        self.policy = self.tip = LIVE
        self.comments = [[verdict()]]
        self.check()
        for path in self.policy_files:
            self.live_files = {**self.policy_files, path: OLD}
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "policy changed"):
                self.check()

    def test_moving_tip_rejected_even_for_docs(self):
        self.files[0][0]["filename"] = "README.md"
        self.tip = LIVE
        with self.assertRaisesRegex(ValueError, "ref moved"):
            self.check()


class PolicyRefresh(unittest.TestCase):
    def test_dispatch_stale_draft_without_waiting_for_ready(self):
        draft = {**pr(), "draft": True}
        with patch.object(refresh, "pages", side_effect=[[[draft]], []]), \
                patch("subprocess.run") as dispatch:
            refresh.refresh(REPO, "ci.yml", LIVE)
        dispatch.assert_called_once()
        self.assertIn("pr=7", dispatch.call_args.args[0])
        self.assertIn(f"transition=policy-{LIVE}", dispatch.call_args.args[0])

    def test_dispatch_only_stale_open_heads(self):
        def runs(title):
            return [{"workflow_runs": [{
                "head_sha": HEAD, "head_branch": "topic", "event": "pull_request",
                "id": 1, "conclusion": "success", "display_title": title,
            }]}]

        pages = [[[{**pr(6), "draft": True}], [pr(), pr(8)]],
                 runs(f"PR 6 base {LIVE} | Current draft"),
                 runs(f"PR 7 base {OLD} | Old"), runs(f"PR 8 base {LIVE} | Current")]
        with patch.object(refresh, "pages", side_effect=pages), patch("subprocess.run") as dispatch:
            refresh.refresh(REPO, "ci.yml", LIVE)
        dispatch.assert_called_once_with(
            ["gh", "workflow", "run", "ci.yml", "--repo", REPO, "--ref", "topic",
             "-f", "pr=7", "-f", f"head={HEAD}", "-f", f"transition=policy-{LIVE}"],
            check=True, timeout=30,
        )

    def test_fork_failure_does_not_starve_remaining_heads(self):
        fork = pr()
        fork["head"]["repo"] = None
        with patch.object(refresh, "pages", side_effect=[[[fork, pr(8)]], []]), \
                patch("subprocess.run") as dispatch, self.assertRaisesRegex(SystemExit, r"\[7\]"):
            refresh.refresh(REPO, "ci.yml", LIVE)
        self.assertIn("pr=8", dispatch.call_args.args[0])
