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

    def test_every_kind_of_load_tests_hook_is_rejected_before_collection(self):
        hooks = {
            "def": "def load_tests(loader, tests, pattern):\n    return loader.suiteClass()\n",
            "assign": "load_tests = lambda loader, tests, pattern: loader.suiteClass()\n",
            "import": "from unittest.loader import TestLoader as load_tests\n",
        }
        for kind, hook in hooks.items():
            with self.subTest(kind=kind):
                repo = FixtureRepo(self).add("tests/unit/test_fx_hook.py", PASSING + "\n" + hook)
                errors, summary, _ = repo.verify()
                self.assertTrue(has(errors, "module-level load_tests"), errors)
                self.assertTrue(has(errors, "import failed", "load_tests after import"), errors)
                self.assertEqual(summary["executed"], 0)

    def test_load_tests_bound_only_at_runtime_is_rejected(self):
        source = PASSING + "\nglobals()['load_' + 'tests'] = lambda loader, tests, pattern: loader.suiteClass()\n"
        errors, summary, _ = FixtureRepo(self).add("tests/unit/test_fx_dynhook.py", source).verify()
        self.assertEqual(errors, ["tests/unit/test_fx_dynhook.py: import failed: GateError: "
                                  "module has load_tests after import; it can filter tests"])
        self.assertEqual(summary["executed"], 0)

    def test_star_import_is_rejected(self):
        source = "from unittest import *\n" + PASSING
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_star.py", source).verify()
        self.assertTrue(has(errors, "star import"), errors)

    def test_aliased_test_cases_outside_the_pattern_are_orphans(self):
        variants = {
            "from_alias": "from unittest import TestCase as TC\n\nclass A(TC):\n    def check(self):\n        pass\n",
            "module_alias": "import unittest as u\n\nclass A(u.TestCase):\n    def check(self):\n        pass\n",
            "test_methods": "from fixtures import Base\n\nclass A(Base):\n    def test_x(self):\n        pass\n",
        }
        for kind, source in variants.items():
            with self.subTest(kind=kind):
                repo = FixtureRepo(self).add("tests/unit/test_fx_alpha.py", PASSING)
                repo.add("tests/unit/helpers.py", source)
                errors, _, _ = repo.verify()
                self.assertTrue(has(errors, "orphan", "tests/unit/helpers.py"), errors)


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

    def test_asyncio_sleep_fails_statically_and_at_runtime(self):
        source = PASSING.replace("import unittest", "import asyncio as aio\nimport unittest").replace(
            "self.assertTrue(True)", "aio.run(aio.sleep(0))")
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_async.py", source).verify()
        self.assertTrue(has(errors, "aio.sleep() in a unit test"), errors)
        self.assertTrue(has(errors, "guard: test_fx_async.Alpha.test_two: asyncio.sleep(0) called"), errors)

    def test_sleeps_hidden_from_the_static_scan_fail_at_runtime(self):
        for module in ("time", "asyncio"):
            with self.subTest(module=module):
                call = f"getattr({module}, 'sl' + 'eep')(0)"
                source = PASSING.replace("import unittest", f"import {module}\nimport unittest").replace(
                    "self.assertTrue(True)", call)
                errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_hidden.py", source).verify()
                self.assertEqual(errors, [f"failed: test_fx_hidden.Alpha.test_two ended with error",
                                          f"guard: test_fx_hidden.Alpha.test_two: {module}.sleep(0) called "
                                          "from test_fx_hidden.py"])

    def test_sleep_at_import_time_fails(self):
        source = "import time\ngetattr(time, 'sl' + 'eep')(0)\n" + PASSING
        errors, _, _ = FixtureRepo(self).add("tests/unit/test_fx_impsleep.py", source).verify()
        self.assertTrue(has(errors, "import failed", "time.sleep(0)"), errors)
        self.assertTrue(has(errors, "guard: <import tests/unit/test_fx_impsleep.py>"), errors)

    def test_from_import_sleep_is_caught_statically(self):
        findings = gate.static_findings("t.py", "from time import sleep as nap\nnap(1)\n", "t", {})
        self.assertTrue(has(findings, "nap() in a unit test"), findings)

    def test_outbound_socket_attempts_fail(self):
        for call in ("socket.create_connection(('example.invalid', 9))",
                     "with socket.socket() as s: s.connect(('example.invalid', 9))",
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

    def test_hang_guard_covers_import(self):
        source = ("import time\ndeadline = time.monotonic() + 10\nwhile time.monotonic() < deadline:\n"
                  "    pass\n" + PASSING)
        errors, summary, _ = FixtureRepo(self).add("tests/unit/test_fx_imphang.py", source).verify(hang_seconds=0.2)
        self.assertTrue(has(errors, "import failed", "test_fx_imphang.py (import): exceeded the 0.2 s hang guard"),
                        errors)
        self.assertEqual(summary["executed"], 0)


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

    def test_import_time_is_inside_the_file_timer(self):
        # The clock advances only when fixture code runs: once at import, once in the test.
        trace = []
        sys.modules["gate_fixture_trace"] = trace
        self.addCleanup(sys.modules.pop, "gate_fixture_trace", None)
        source = PASSING.replace("import unittest", "import sys\nimport unittest\nsys.modules['gate_fixture_trace']"
                                 ".append('import')").replace("self.assertTrue(True)",
                                                              "sys.modules['gate_fixture_trace'].append('run')")
        repo = FixtureRepo(self).add("tests/unit/test_fx_trace.py", source)
        errors, summary, _ = repo.verify(clock=lambda: 10.0 * len(trace))
        self.assertEqual(errors, [])
        self.assertEqual(trace, ["import", "run"])
        self.assertEqual(summary["seconds"]["tests/unit/test_fx_trace.py"], 20.0)

    def test_a_helper_imported_earlier_is_imported_and_timed_again(self):
        # test_fx_b runs first and imports test_fx_c; test_fx_c's own import must still be timed.
        trace = []
        sys.modules["gate_fixture_trace"] = trace
        self.addCleanup(sys.modules.pop, "gate_fixture_trace", None)
        helper = PASSING.replace("import unittest", "import sys\nimport unittest\n"
                                 "sys.modules['gate_fixture_trace'].append('import')\nHELPER = 1")
        repo = FixtureRepo(self).add("tests/unit/test_fx_c.py", helper)
        repo.add("tests/unit/test_fx_b.py", "from test_fx_c import HELPER\n" + PASSING.replace("Alpha", "Beta"))
        errors, summary, _ = repo.verify(clock=lambda: 10.0 * len(trace))
        self.assertEqual(errors, [])
        self.assertEqual(trace, ["import", "import"])
        self.assertEqual(summary["seconds"]["tests/unit/test_fx_c.py"], 10.0)


class JobLimitTests(unittest.TestCase):
    WORKFLOW = "name: CI\non: push\njobs:\n  ci-gate:\n    runs-on: x\n    timeout-minutes: 3\n    steps: []\n"
    TODAY = date(2026, 12, 15)

    def limits(self, timings, workflow=WORKFLOW, today=TODAY, base=None):
        repo = FixtureRepo(self).add(".github/workflows/ci.yml", workflow)
        repo.add(".github/ci-timings.json", json.dumps(timings))
        base_path = None
        if base is not None:
            base_path = repo.root / "base-timings.json"
            if base != "missing":
                base_path.write_text(base if isinstance(base, str) else json.dumps(base), encoding="utf-8")
        return gate.job_limit_errors(repo.root, today, base_path)

    @staticmethod
    def timings(**changes):
        data = {"measured_at": "2026-12-15", "workflow": ".github/workflows/ci.yml", "runs": 6,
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
        expression = self.WORKFLOW.replace("timeout-minutes: 3", "timeout-minutes: ${{ inputs.t }}")
        self.assertTrue(has(self.limits(self.timings(), expression), "positive integer", "inputs.t"))
        self.assertTrue(has(self.limits(self.timings(jobs={})), "jobs a non-empty object"))
        other = self.timings(jobs={"build": {"p95_minutes": 1}})
        self.assertTrue(has(self.limits(other), "ci-gate: no entry"))
        self.assertTrue(has(self.limits(self.timings(), today=date(2027, 1, 20)), "36 days old"))
        self.assertTrue(has(self.limits(self.timings(runs=0)), "runs must be a positive integer"))
        self.assertTrue(has(self.limits(self.timings(first_run=3)), "first_run is after last_run"))

    def test_p95_sets_the_limit_above_the_floor(self):
        bigger = self.WORKFLOW.replace("timeout-minutes: 3", "timeout-minutes: 6")
        self.assertEqual(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 4}}), bigger), [])
        self.assertEqual(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 3.9}}), bigger), [])
        self.assertTrue(has(self.limits(self.timings(jobs={"ci-gate": {"p95_minutes": 3.3}}), bigger), "= 5"))

    def test_commented_job_declaration_is_still_checked(self):
        workflow = self.WORKFLOW.replace("  ci-gate:\n", "  ci-gate:  # required check\n") + \
            "  extra: # no limit, no timings\n    runs-on: x\n"
        errors = self.limits(self.timings(), workflow)
        self.assertEqual(errors, ["extra: no entry in .github/ci-timings.json"])

    def test_unsupported_yaml_under_jobs_fails_closed(self):
        cases = {
            "flow job": self.WORKFLOW + "  build: {runs-on: x, timeout-minutes: 90}\n",
            "quoted job": self.WORKFLOW + '  "build":\n    timeout-minutes: 90\n',
            "odd indent": self.WORKFLOW + "   build:\n",
            "tab": self.WORKFLOW + "\t  build:\n",
            "flow jobs": "name: CI\njobs: {ci-gate: {timeout-minutes: 90}}\n",
        }
        for name, workflow in cases.items():
            with self.subTest(case=name):
                self.assertTrue(has(self.limits(self.timings(), workflow), ".github/workflows/ci.yml: line"),
                                self.limits(self.timings(), workflow))

    def test_duplicate_and_non_simple_job_keys_fail_closed(self):
        duplicate = self.WORKFLOW.replace("    timeout-minutes: 3\n", "    timeout-minutes: 90\n    timeout-minutes: 3\n")
        self.assertIn(".github/workflows/ci.yml: line 7: job ci-gate declares timeout-minutes twice",
                      self.limits(self.timings(), duplicate))
        twice = self.WORKFLOW.replace("    steps: []\n", "    steps: []\n    runs-on: y\n")
        self.assertTrue(has(self.limits(self.timings(), twice), "declares runs-on twice"))
        cases = {
            "explicit": "    ? timeout-minutes\n    : 90\n",
            "quoted": '    "timeout-minutes": 90\n',
            "flow": "    {timeout-minutes: 90}\n",
            "sequence": "    - timeout-minutes: 90\n",
        }
        for name, extra in cases.items():
            with self.subTest(case=name):
                errors = self.limits(self.timings(), self.WORKFLOW + extra)
                self.assertTrue(has(errors, "unsupported job key syntax", "in job ci-gate"), errors)

    def test_renamed_or_new_job_cannot_take_a_pr_supplied_limit(self):
        renamed = self.timings(jobs={"gate": {"p95_minutes": 60}}, last_run=5)
        workflow = self.WORKFLOW.replace("  ci-gate:", "  gate:").replace("timeout-minutes: 3", "timeout-minutes: 90")
        self.assertEqual(self.limits(renamed, workflow, base=self.timings()), [
            "gate: timeout-minutes 90 exceeds 3 (the floor for a job the base never measured); "
            "a limit is raised only after a reviewed re-measurement is on the base branch"])
        added = self.timings(jobs={"ci-gate": {"p95_minutes": 0.12}, "lint": {"p95_minutes": 0.1}})
        fast = self.WORKFLOW + "  lint:\n    runs-on: x\n    timeout-minutes: 3\n"
        self.assertEqual(self.limits(added, fast, base=self.timings()), [])
        self.assertEqual(self.limits(renamed, workflow, base="missing"), [])  # first measurement: no base cap

    def test_parser_reads_commented_and_nested_timeouts(self):
        text = ("jobs:\n  a: # first\n    timeout-minutes: 3 # floor\n    steps:\n      - run: x\n"
                "        timeout-minutes: 99\n  b:\n    runs-on: x\n")
        self.assertEqual(gate.workflow_timeouts(text), ({"a": 3, "b": None}, []))

    def test_pr_cannot_raise_a_limit_above_the_base_measurement(self):
        raised = self.timings(jobs={"ci-gate": {"p95_minutes": 3}}, last_run=5)
        workflow = self.WORKFLOW.replace("timeout-minutes: 3", "timeout-minutes: 5")
        errors = self.limits(raised, workflow, base=self.timings())
        self.assertEqual(errors, ["ci-gate: timeout-minutes 5 exceeds 3 (the base measurement's limit); "
                                  "a limit is raised only after a reviewed re-measurement is on the base branch"])
        self.assertEqual(self.limits(raised, workflow), [])  # head-only (push) run uses the merged file

    def test_base_without_a_measurement_uses_the_pr_file(self):
        self.assertEqual(self.limits(self.timings(), base="missing"), [])

    def test_stale_base_needs_newer_runs_in_the_pr(self):
        stale = self.timings(measured_at="2026-10-01")
        self.assertEqual(self.limits(self.timings(), base=self.timings()), [])
        self.assertTrue(has(self.limits(self.timings(), base=stale), "is stale and the PR adds no newer runs"))
        self.assertEqual(self.limits(self.timings(last_run=3), base=stale), [])
        self.assertTrue(has(self.limits(self.timings(last_run=3), base="{"), "base measurement:"))

    def test_repository_timings_match_its_workflow(self):
        root = Path(__file__).resolve().parents[2]
        measured = date.fromisoformat(json.loads((root / gate.TIMINGS_PATH).read_text())["measured_at"])
        self.assertEqual(gate.job_limit_errors(root, measured, root / gate.TIMINGS_PATH), [])


class WorkflowTests(unittest.TestCase):
    def test_pr_and_dispatch_share_the_required_gate(self):
        ci = (SCRIPTS.parent / "workflows/ci.yml").read_text()
        self.assertNotIn("  push:", ci)
        self.assertIn("  workflow_dispatch:", ci)
        self.assertIn("group: ci-pr-${{ inputs.pr || github.event.pull_request.number }}", ci)
        self.assertIn("cancel-in-progress: true", ci)
        self.assertIn("  ci-gate:\n    if: ${{ always() }}", ci)
        self.assertNotIn("continue-on-error", ci)
        self.assertNotIn("exit 0", ci)
        self.assertIn("critical-review.py?ref=$POLICY_BASE", ci)
        self.assertIn('verify_ci_gate.py" --root . --base-timings .base-gate/.github/ci-timings.json', ci)

    def test_label_changes_start_a_fresh_pr_run(self):
        # A review label toggle must start a new PR run that re-reads the verdict. A ready or draft
        # transition changes no tested input, so it must not start a duplicate run.
        ci = (SCRIPTS.parent / "workflows/ci.yml").read_text()
        self.assertIn("  pull_request:\n    types: [opened, synchronize, reopened, edited, labeled, unlabeled]\n", ci)
        self.assertNotIn("ready_for_review", ci)
        self.assertNotIn("converted_to_draft", ci)

    def test_main_guard_coalesces_and_runs_only_smoke_checks(self):
        guard = (SCRIPTS.parent / "workflows/main-fast.yml").read_text()
        self.assertIn("on:\n  push:\n    branches: [main]\n\npermissions:", guard)
        self.assertIn("group: main-fast\n  cancel-in-progress: true", guard)
        self.assertEqual(gate.workflow_timeouts(guard), ({"main-fast": 3}, []))
        self.assertIn("check_syntax.py", guard)
        self.assertIn("-p test_critical_review.py", guard)
        self.assertNotIn("verify_ci_gate.py", guard)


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
        for title in ("", "[WIP] Add a check", "DRAFT: Add a check", "Add a check 2026-12-15", "x" * 71, "a\nb",
                      "Add a [WIP] check", "Add a check WIP", "Add (wip) check", "feat: Add a check",
                      "ci(gate): Add a check", "[ci] Add a check", "fix!: Add a check"):
            with self.subTest(title=title):
                self.assertTrue(self.errors(title=title)[1])
        for title in ("Add a check", "Swipe left: rename wipe helper", "Use DRAFTING rules for reviews"):
            with self.subTest(title=title):
                self.assertEqual(self.errors(title=title), (False, []))

    def test_declared_prefix_is_allowed(self):
        with mock.patch.object(pr_format_check, "ALLOWED_TITLE_PREFIXES", frozenset({"docs:"})):
            self.assertEqual(self.errors(title="docs: Fix a link"), (False, []))
            self.assertTrue(self.errors(title="feat: Add a check")[1])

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
