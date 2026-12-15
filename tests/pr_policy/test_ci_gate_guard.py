"""Passing and deliberately failing fixtures for the ci-gate verifier and the PR format check."""

import io
import json
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import date
from unittest import mock
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import pr_format_check  # noqa: E402
import verify_ci_gate as gate  # noqa: E402


PASSING = """
import unittest

class Alpha(unittest.TestCase):
    def test_one(self):
        self.assertEqual(1 + 1, 2)

    def test_two(self):
        self.assertTrue(True)
"""


class FixtureRepo:
    """A throwaway git repository holding fixture test files."""

    def __init__(self, testcase):
        directory = tempfile.TemporaryDirectory()
        testcase.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True)

    def add(self, path, source, track=True):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(source), encoding="utf-8")
        if track:
            subprocess.run(["git", "-C", str(self.root), "add", "--", path], check=True)
        return self

    def verify(self, **kwargs):
        kwargs.setdefault("check_limits", False)
        stream = io.StringIO()
        errors, summary = gate.verify(self.root, stream=stream, **kwargs)
        return errors, summary, stream.getvalue()


def has(errors, *parts):
    return any(all(part in error for part in parts) for error in errors)


class DiscoveryTests(unittest.TestCase):
    def test_clean_fixture_runs_every_test_exactly_once(self):
        repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
        repo.add("tests/unit/test_fx_beta.py", PASSING.replace("Alpha", "Beta"))
        errors, summary, _ = repo.verify()
        self.assertEqual(errors, [])
        self.assertEqual((summary["files"], summary["collected"], summary["executed"]), (2, 4, 4))
        self.assertEqual(set(summary["seconds"]), {"tests/unit/test_fx_alpha.py", "tests/unit/test_fx_beta.py"})

    def test_untracked_test_file_is_an_orphan(self):
        repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
        repo.add("tests/unit/test_fx_stray.py", PASSING, track=False)
        errors, summary, _ = repo.verify()
        self.assertTrue(has(errors, "orphan", "tests/unit/test_fx_stray.py", "untracked"), errors)
        self.assertEqual(summary["files"], 1)

    def test_test_files_the_pattern_misses_are_orphans(self):
        repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
        repo.add("tests/unit/checks.py", PASSING.replace("Alpha", "Hidden"))
        repo.add("tools/test_fx_elsewhere.py", PASSING)
        errors, _, _ = repo.verify()
        self.assertTrue(has(errors, "orphan", "tests/unit/checks.py", "TestCase"), errors)
        self.assertTrue(has(errors, "orphan", "tools/test_fx_elsewhere.py", "outside tests/"), errors)

    def test_no_test_files_fails(self):
        errors, _, _ = FixtureRepo(self).add("README.md", "empty\n").verify()
        self.assertTrue(has(errors, "no tracked tests"), errors)

    def test_empty_collection_fails(self):
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_empty.py", "X = 1\n").verify()
        self.assertTrue(has(errors, "test_fx_empty.py", "collected zero tests"), errors)

    def test_import_error_fails_before_anything_runs(self):
        repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
        repo.add("tests/unit/test_fx_broken.py", "import missing_module_for_fixture\n")
        errors, summary, _ = repo.verify()
        self.assertTrue(has(errors, "test_fx_broken.py", "import failed", "ModuleNotFoundError"), errors)
        self.assertEqual(summary["executed"], 0)

    def test_same_module_name_in_two_directories_fails(self):
        repo = FixtureRepo(self).add("tests/a/test_fx_twin.py", PASSING)
        repo.add("tests/b/test_fx_twin.py", PASSING)
        errors, _, _ = repo.verify()
        self.assertTrue(has(errors, "duplicate module name", "test_fx_twin"), errors)

    def test_class_fixture_error_leaves_collected_tests_missing(self):
        source = PASSING.replace(
            "class Alpha(unittest.TestCase):",
            "class Alpha(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n        raise RuntimeError('boom')\n",
        )
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_setup.py", source).verify()
        self.assertTrue(has(errors, "missing: test_fx_setup.Alpha.test_one"), errors)
        self.assertTrue(has(errors, "unexpected:", "setUpClass"), errors)

    def test_load_tests_hook_is_rejected(self):
        source = PASSING + "\ndef load_tests(loader, tests, pattern):\n    return tests\n"
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_hook.py", source).verify()
        self.assertTrue(has(errors, "load_tests hook"), errors)


class ReconcileTests(unittest.TestCase):
    EXPECTED = ["m.T.test_a", "m.T.test_b", "m.T.test_c"]

    @staticmethod
    def ran(*ids, outcome="success"):
        events = []
        for test_id in ids:
            events += [(test_id, "start"), (test_id, outcome)]
        return events

    def test_exact_identity_passes(self):
        self.assertEqual(gate.reconcile(self.EXPECTED, self.ran(*self.EXPECTED), {}), [])

    def test_missing_test_id_fails(self):
        errors = gate.reconcile(self.EXPECTED, self.ran("m.T.test_a", "m.T.test_c"), {})
        self.assertEqual(errors, ["missing: m.T.test_b was collected but never ran"])

    def test_duplicate_for_missing_substitution_fails_despite_equal_counts(self):
        events = self.ran("m.T.test_a", "m.T.test_a", "m.T.test_c")
        self.assertEqual(len([e for e in events if e[1] == "start"]), len(self.EXPECTED))
        errors = gate.reconcile(self.EXPECTED, events, {})
        self.assertIn("missing: m.T.test_b was collected but never ran", errors)
        self.assertIn("duplicate: m.T.test_a ran 2 times", errors)

    def test_extra_uncollected_result_fails(self):
        errors = gate.reconcile(self.EXPECTED, self.ran(*self.EXPECTED, "m.T.test_x"), {})
        self.assertEqual(errors, ["unexpected: m.T.test_x ran or reported but was never collected"])

    def test_started_without_outcome_or_with_two_outcomes_fails(self):
        events = self.ran("m.T.test_a", "m.T.test_c") + [("m.T.test_b", "start")]
        self.assertIn("missing: m.T.test_b started but reported no outcome", gate.reconcile(self.EXPECTED, events, {}))
        events = self.ran(*self.EXPECTED) + [("m.T.test_c", "success")]
        self.assertTrue(has(gate.reconcile(self.EXPECTED, events, {}), "m.T.test_c reported 2 outcomes"))

    def test_failures_and_unallowed_skips_fail(self):
        for outcome in ("failure", "error", "unexpected_success", "skip", "expected_failure"):
            with self.subTest(outcome=outcome):
                errors = gate.reconcile(["m.T.test_a"], self.ran("m.T.test_a", outcome=outcome), {})
                self.assertEqual(len(errors), 1, errors)
        allowed = {"m.T.test_a": "needs a later tier"}
        self.assertEqual(gate.reconcile(["m.T.test_a"], self.ran("m.T.test_a", outcome="skip"), allowed), [])

    def test_failing_subtest_fails(self):
        events = [("m.T.test_a", "start"), ("m.T.test_a", "subtest_failure")]
        self.assertEqual(gate.reconcile(["m.T.test_a"], events, {}), ["failed: m.T.test_a has failing subtests"])


class SkipTests(unittest.TestCase):
    SKIPPED = """
    import unittest

    class Alpha(unittest.TestCase):
        @unittest.skip("not now")
        def test_one(self):
            pass

        def test_two(self):
            pass
    """

    def test_unauthorized_skip_decorator_fails_statically_and_at_runtime(self):
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_skip.py", self.SKIPPED).verify()
        self.assertTrue(has(errors, "@unittest.skip on test_fx_skip.Alpha.test_one has no allowance"), errors)
        self.assertIn("unauthorized skip: test_fx_skip.Alpha.test_one", errors)

    def test_runtime_skip_hidden_from_static_scan_still_fails(self):
        source = PASSING.replace("self.assertTrue(True)", "getattr(self, 'skip' + 'Test')('hidden')")
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_dynskip.py", source).verify()
        self.assertEqual(errors, ["unauthorized skip: test_fx_dynskip.Alpha.test_two"])

    def test_skip_test_call_and_expected_failure_are_flagged(self):
        source = """
        import unittest

        class Alpha(unittest.TestCase):
            def test_one(self):
                self.skipTest("later")

            @unittest.expectedFailure
            def test_two(self):
                self.fail()
        """
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_marks.py", source).verify()
        self.assertTrue(has(errors, "skipTest in test_fx_marks.Alpha.test_one has no allowance"), errors)
        self.assertTrue(has(errors, "@unittest.expectedFailure on test_fx_marks.Alpha.test_two"), errors)
        self.assertIn("unauthorized expected_failure: test_fx_marks.Alpha.test_two", errors)

    def test_allowed_skip_passes(self):
        repo = FixtureRepo(self).add("tests/unit/test_fx_skip.py", self.SKIPPED)
        errors, _, _ = repo.verify(allowed={"test_fx_skip.Alpha.test_one": "runs in a later tier"})
        self.assertEqual(errors, [])


class IsolationTests(unittest.TestCase):
    def test_time_sleep_fails_statically_and_at_runtime(self):
        source = PASSING.replace("import unittest", "import time\nimport unittest").replace(
            "self.assertTrue(True)", "time.sleep(0)")
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_sleep.py", source).verify()
        self.assertTrue(has(errors, "time.sleep() in a unit test"), errors)
        self.assertTrue(has(errors, "guard: test_fx_sleep.Alpha.test_two: time.sleep(0) called"), errors)
        self.assertIn("failed: test_fx_sleep.Alpha.test_two ended with error", errors)

    def test_aliased_sleep_is_caught_at_runtime(self):
        source = PASSING.replace("import unittest", "import time as clock\nimport unittest").replace(
            "self.assertTrue(True)", "clock.sleep(0)")
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_alias.py", source).verify()
        self.assertTrue(has(errors, "guard: test_fx_alias.Alpha.test_two: time.sleep"), errors)

    def test_from_import_sleep_is_caught_statically(self):
        findings = gate.static_findings("t.py", "from time import sleep as nap\nnap(1)\n", "t", {})
        self.assertTrue(has(findings, "nap() in a unit test"), findings)

    def test_outbound_socket_attempts_fail(self):
        for call in ("socket.create_connection(('example.invalid', 9))",
                     "socket.socket().connect(('example.invalid', 9))",
                     "socket.getaddrinfo('example.invalid', 9)"):
            with self.subTest(call=call):
                source = PASSING.replace("import unittest", "import socket\nimport unittest").replace(
                    "self.assertTrue(True)", call)
                errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_net.py", source).verify()
                self.assertTrue(has(errors, "guard: test_fx_net.Alpha.test_two:", "example.invalid"), errors)
                self.assertIn("failed: test_fx_net.Alpha.test_two ended with error", errors)

    def test_guard_failure_is_kept_even_when_the_test_swallows_it(self):
        source = PASSING.replace("import unittest", "import socket\nimport unittest").replace(
            "self.assertTrue(True)",
            "try:\n            socket.create_connection(('example.invalid', 9))\n        except Exception:\n            pass")
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_swallow.py", source).verify()
        self.assertEqual(errors, ["guard: test_fx_swallow.Alpha.test_two: socket.create_connection to "
                                  "('example.invalid', 9)"])

    def test_guards_restore_the_originals(self):
        before = (time.sleep, socket.socket.connect, socket.create_connection, socket.getaddrinfo)
        with gate.Guards(Path.cwd()):
            self.assertIsNot(socket.create_connection, before[2])
        self.assertEqual((time.sleep, socket.socket.connect, socket.create_connection, socket.getaddrinfo), before)

    def test_hang_guard_stops_a_hanging_test(self):
        source = PASSING.replace("import unittest", "import time\nimport unittest").replace(
            "self.assertTrue(True)",
            "deadline = time.monotonic() + 10\n        while time.monotonic() < deadline:\n            pass")
        errors, _, output = FixtureRepo(self).add("tests/unit/test_fx_hang.py", source).verify(hang_seconds=0.2)
        self.assertIn("failed: test_fx_hang.Alpha.test_two ended with error", errors)
        self.assertIn("tests/unit/test_fx_hang.py: exceeded the 0.2 s hang guard", output)


class FileCeilingTests(unittest.TestCase):
    def test_exact_thirty_second_boundary(self):
        self.assertEqual(gate.file_time_errors({"tests/test_a.py": 30.0}), [])
        self.assertEqual(gate.file_time_errors({"tests/test_a.py": 30.000001}),
                         ["tests/test_a.py: 30.000 s exceeds the 30 s per-file ceiling"])

    def test_file_time_covers_import_and_run(self):
        for step, expect_breach in ((15.0, False), (15.5, True)):
            with self.subTest(step=step):
                readings = iter(range(100))
                clock = lambda: next(readings) * step  # noqa: E731 - each read advances one fixed step
                repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
                errors, summary, _ = repo.verify(clock=clock)
                self.assertEqual(summary["seconds"]["tests/unit/test_fx_alpha.py"], step * 2)
                self.assertEqual(has(errors, "per-file ceiling"), expect_breach, errors)


class JobLimitTests(unittest.TestCase):
    WORKFLOW = "name: CI\non: push\njobs:\n  ci-gate:\n    runs-on: x\n    timeout-minutes: 3\n    steps: []\n"

    def limits(self, timings, workflow=WORKFLOW, today=date(2026, 12, 15)):
        repo = FixtureRepo(self).add(".github/workflows/ci.yml", workflow)
        repo.add(".github/ci-timings.json", json.dumps(timings))
        return gate.job_limit_errors(repo.root, today)

    def timings(self, **changes):
        data = {"measured_at": "2026-12-15", "workflow": ".github/workflows/ci.yml", "runs": 11,
                "first_run": 1, "last_run": 2, "jobs": {"ci-gate": {"p95_minutes": 0.12}}}
        data.update(changes)
        return data

    def test_measured_limit_passes(self):
        self.assertEqual(self.limits(self.timings()), [])
        self.assertEqual(self.limits(self.timings(), today=date(2027, 1, 19)), [])

    def test_inflated_missing_and_stale_limits_fail(self):
        inflated = self.WORKFLOW.replace("timeout-minutes: 3", "timeout-minutes: 4")
        self.assertTrue(has(self.limits(self.timings(), inflated), "exceeds max(3, ceil(0.12 x 1.5)) = 3"))
        missing = self.WORKFLOW.replace("    timeout-minutes: 3\n", "")
        self.assertTrue(has(self.limits(self.timings(), missing), "timeout-minutes must be a positive integer"))
        self.assertTrue(has(self.limits(self.timings(jobs={})), "ci-gate: no positive p95_minutes"))
        self.assertTrue(has(self.limits(self.timings(), today=date(2027, 1, 20)), "36 days old"))
        self.assertTrue(has(self.limits(self.timings(runs=0)), "runs must be a positive integer"))

    def test_p95_sets_the_limit_above_the_floor(self):
        bigger = self.WORKFLOW.replace("timeout-minutes: 3", "timeout-minutes: 6")
        self.assertEqual(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 4}}), bigger), [])
        self.assertEqual(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 3.9}}), bigger), [])
        self.assertTrue(has(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 3.3}}), bigger), "= 5"))

    def test_repository_timings_match_its_workflow(self):
        root = Path(__file__).resolve().parents[2]
        measured = date.fromisoformat(json.loads((root / gate.TIMINGS_PATH).read_text())["measured_at"])
        self.assertEqual(gate.job_limit_errors(root, measured), [])


class PrFormatTests(unittest.TestCase):
    GOOD = "Refs #12\n\nWhat: Adds a check.\n\nWhy: Callers asked.\n\nTest: Ran the suite.\n\nChangelog: none\n"

    def errors(self, title="Add a check", body=GOOD, author="someone"):
        return pr_format_check.check(title, body, author)

    def test_filled_body_passes(self):
        self.assertEqual(self.errors(), (False, []))
        multi = "No issue: docs only\n\nWhat:\nAdds a check.\n\nWhy:\n- Callers asked.\n\nTest: ran\nChangelog: none"
        self.assertEqual(self.errors(body=multi), (False, []))

    def test_unfilled_template_fails(self):
        template = (Path(__file__).resolve().parents[2] / ".github" / "pull_request_template.md").read_text()
        exempt, errors = self.errors(body=template)
        self.assertFalse(exempt)
        self.assertEqual(len(errors), 5, errors)

    def test_missing_link_line_and_empty_fields_fail(self):
        _, errors = self.errors(body=self.GOOD.replace("Refs #12", "See issue 12").replace("Ran the suite.", ""))
        self.assertTrue(has(errors, "first non-empty line"), errors)
        self.assertTrue(has(errors, "'Test:' is missing or empty"), errors)

    def test_fields_inside_comments_or_code_do_not_count(self):
        body = "Fixes #3\nWhat: x\nWhy: y\nTest: z\n```\nChangelog: hidden\n```\n<!-- Changelog: hidden -->\n"
        self.assertTrue(has(self.errors(body=body)[1], "'Changelog:' is missing"))

    def test_bad_titles_fail(self):
        for title in ("", "[WIP] Add a check", "DRAFT: Add a check", "Add a check 2026-12-15", "x" * 71, "a\nb"):
            with self.subTest(title=title):
                self.assertTrue(self.errors(title=title)[1])

    def test_dependency_bots_are_exempt(self):
        self.assertEqual(self.errors(title="", body="", author="dependabot[bot]"), (True, []))

    def test_cli_reads_the_event_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"pull_request": {"title": "Add", "body": self.GOOD, "user": {"login": "a"}}}))
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                self.assertEqual(pr_format_check.main(["--event", str(event)]), 0)
            event.write_text(json.dumps({"pull_request": {"title": "Add", "body": "", "user": {"login": "a"}}}))
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(pr_format_check.main(["--event", str(event)]), 1)
                event.write_text("[]")
                self.assertEqual(pr_format_check.main(["--event", str(event)]), 2)


if __name__ == "__main__":
    unittest.main()
