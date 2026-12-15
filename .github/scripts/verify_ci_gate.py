"""Discover, run and reconcile every unit test file for the required ci-gate job.

Standard library only. The gate:

1. Discovers test files independently: every tracked ``tests/**/test_*.py`` file, from ``git ls-files``.
   Untracked test files, tracked ``test_*.py`` files outside ``tests/`` and tracked test-case modules
   that the pattern would miss are orphans and fail the gate.
2. Statically rejects ``time.sleep``/``asyncio.sleep`` calls (aliases included), skip and
   expected-failure markers without an allowance, and any module-level ``load_tests`` binding
   (a hook can filter what runs). A module that has ``load_tests`` after import also fails.
3. Collects native unittest IDs from every file before anything runs; import or load errors,
   empty files and duplicate IDs fail. Imports run under the runtime guards and the hang guard.
4. Runs each file as its own suite under runtime guards (``time.sleep``, ``asyncio.sleep``,
   outbound sockets, finite hang timeout), recording every test's start and terminal outcome, then
   proves that each collected ID ran exactly once with an allowed outcome. Equal counts are never
   enough: identities must match.
5. Times each file's import and its run (two separate intervals, both measured) and fails any file
   whose total is above the 30 s ceiling.
6. Checks every job in the measured workflow against ``.github/ci-timings.json``. On pull requests
   ``--base-timings`` names the base commit's file: no job limit may exceed the base measurement,
   and a stale base measurement needs a newer measurement in the PR.

Exit codes: 0 pass, 1 gate failure, 2 invalid invocation.
"""

import argparse
import ast
import asyncio
import collections
import contextlib
import datetime
import importlib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

FILE_CEILING_SECONDS = 30.0
# Every file runs in well under a second; the hang guard only has to be finite and above the ceiling.
HANG_SECONDS = 60.0
TIMINGS_PATH = ".github/ci-timings.json"
TIMINGS_MAX_AGE_DAYS = 35
TEST_FILE = re.compile(r"test_[^/]*\.py")

# Native test ID -> reason. A skip or expected failure outside this map fails the gate.
ALLOWED_SKIPS = {}

SKIP_MARKERS = {"skip", "skipIf", "skipUnless", "expectedFailure"}
SLEEP_CALLS = {"time.sleep", "asyncio.sleep", "asyncio.tasks.sleep"}
TERMINAL = {"success", "failure", "error", "skip", "expected_failure", "unexpected_success"}


class GateError(Exception):
    """A hang or a guard violation raised inside a test."""


# ---------------------------------------------------------------- discovery


def git_paths(root, *args):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", *args],
                         check=True, capture_output=True).stdout
    return sorted(os.fsdecode(p) for p in out.split(b"\0") if p)


def is_test_path(path):
    parts = path.split("/")
    return len(parts) >= 2 and parts[0] == "tests" and TEST_FILE.fullmatch(parts[-1]) is not None


def import_aliases(tree):
    """{local name: dotted origin} for every import in a module (``import a as b``, ``from a import b as c``)."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    aliases[head] = head
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def resolve(node, aliases):
    """Dotted origin of a name or attribute chain, with its first part resolved through imports."""
    parts = _dotted(node)
    if not parts:
        return ""
    return ".".join((aliases.get(parts[0], parts[0]),) + parts[1:])


def defines_test_case(source):
    """True when a module defines a unittest test case, however TestCase was imported."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True  # unreadable files under tests/ are not silently ignored
    aliases = import_aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if resolve(base, aliases).rsplit(".", 1)[-1].endswith("TestCase"):
                    return True
            if any(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test")
                   for item in node.body):
                return True
    return False


def discover(root):
    """Return (tracked test files, errors)."""
    root = Path(root)
    tracked = git_paths(root)
    files = [p for p in tracked if is_test_path(p)]
    errors = []
    for path in git_paths(root, "--others"):
        if TEST_FILE.fullmatch(path.rsplit("/", 1)[-1]):
            errors.append(f"orphan: {path} is an untracked test file; track it or delete it")
    for path in tracked:
        if path in files or not path.endswith(".py"):
            continue
        if TEST_FILE.fullmatch(path.rsplit("/", 1)[-1]):
            errors.append(f"orphan: {path} is a test file outside tests/ that ci-gate never runs")
        elif path.startswith("tests/") and defines_test_case((root / path).read_text(encoding="utf-8")):
            errors.append(f"orphan: {path} defines a TestCase but is not named test_*.py")
    stems = collections.Counter(Path(p).stem for p in files)
    for stem, count in sorted(stems.items()):
        if count > 1:
            errors.append(f"duplicate module name {stem!r} in {count} test files")
    if not files:
        errors.append("no tracked tests/**/test_*.py files found")
    return files, errors


# ---------------------------------------------------------------- static checks


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return tuple(reversed(parts))


def static_findings(path, source, module, allowed=None):
    """Return error strings for sleeps, unallowed skip markers and load_tests hooks in one file."""
    allowed = ALLOWED_SKIPS if allowed is None else allowed
    tree = ast.parse(source, filename=path)
    aliases = import_aliases(tree)
    errors = []
    for node in tree.body:
        bound = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bound = [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound = [a.asname or a.name.split(".")[0] for a in node.names]
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                bound.append("*")
        if "load_tests" in bound:
            errors.append(f"{path}:{node.lineno}: module-level load_tests can filter tests; remove it")
        elif "*" in bound:
            errors.append(f"{path}:{node.lineno}: star import can bind load_tests or hide names; import names")

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = scope + (child.name,)
                for deco in child.decorator_list:
                    target = deco.func if isinstance(deco, ast.Call) else deco
                    name = _dotted(target)
                    origin = resolve(target, aliases)
                    if name and origin.rsplit(".", 1)[-1] in SKIP_MARKERS:
                        test_id = ".".join((module,) + inner)
                        if test_id not in allowed:
                            errors.append(f"{path}:{deco.lineno}: @{'.'.join(name)} on {test_id} has no allowance")
            elif isinstance(child, ast.Call):
                name = _dotted(child.func)
                if resolve(child.func, aliases) in SLEEP_CALLS:
                    errors.append(f"{path}:{child.lineno}: {'.'.join(name)}() in a unit test; use a fake clock")
                elif name and name[-1] == "skipTest":
                    test_id = ".".join((module,) + scope)
                    if test_id not in allowed:
                        errors.append(f"{path}:{child.lineno}: skipTest in {test_id} has no allowance")
            elif isinstance(child, ast.Raise) and child.exc is not None:
                exc = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
                if resolve(exc, aliases).endswith("SkipTest"):
                    test_id = ".".join((module,) + scope)
                    if test_id not in allowed:
                        errors.append(f"{path}:{child.lineno}: raise SkipTest in {test_id} has no allowance")
            visit(child, inner)

    visit(tree, ())
    return errors


# ---------------------------------------------------------------- runtime guards


class Guards:
    """Replace sleep and outbound socket entry points while tests import and run."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.violations = []
        self.current = "<collection>"
        self._saved = []

    def _record(self, what):
        message = f"{self.current}: {what}"
        self.violations.append(message)
        return GateError(message)

    def _set(self, owner, name, value):
        self._saved.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def __enter__(self):
        guards = self
        inet = (socket.AF_INET, socket.AF_INET6)

        def from_repository(depth=2):
            # Only repository code (tests and the tools they call) may not sleep; the standard
            # library's own polling loops (for example subprocess waits) are not test sleeps.
            caller = Path(sys._getframe(depth).f_code.co_filename).resolve()
            return caller != Path(__file__).resolve() and caller.is_relative_to(guards.root), caller.name

        def sleep(seconds=0, *args, **kwargs):
            inside, name = from_repository()
            if not inside:
                return original_sleep(seconds, *args, **kwargs)
            raise guards._record(f"time.sleep({seconds!r}) called from {name}")

        def async_sleep(delay=0, *args, **kwargs):
            # A plain function, so the check runs where the coroutine is created, in the caller.
            inside, name = from_repository()
            if not inside:
                return original_async_sleep(delay, *args, **kwargs)
            raise guards._record(f"asyncio.sleep({delay!r}) called from {name}")

        def connect(sock, address, *args):
            if sock.family in inet:
                raise guards._record(f"outbound socket connect to {address!r}")
            return original_connect(sock, address, *args)

        def connect_ex(sock, address, *args):
            if sock.family in inet:
                raise guards._record(f"outbound socket connect_ex to {address!r}")
            return original_connect_ex(sock, address, *args)

        def sendto(sock, data, *args):
            if sock.family in inet:
                raise guards._record(f"outbound socket sendto {args[-1]!r}")
            return original_sendto(sock, data, *args)

        def create_connection(address, *args, **kwargs):
            raise guards._record(f"socket.create_connection to {address!r}")

        def getaddrinfo(host, *args, **kwargs):
            raise guards._record(f"socket.getaddrinfo for {host!r}")

        original_sleep = time.sleep
        original_async_sleep = asyncio.sleep
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        original_sendto = socket.socket.sendto
        self._set(time, "sleep", sleep)
        self._set(asyncio, "sleep", async_sleep)
        self._set(asyncio.tasks, "sleep", async_sleep)
        self._set(socket.socket, "connect", connect)
        self._set(socket.socket, "connect_ex", connect_ex)
        self._set(socket.socket, "sendto", sendto)
        self._set(socket, "create_connection", create_connection)
        self._set(socket, "getaddrinfo", getaddrinfo)
        return self

    def __exit__(self, *exc):
        while self._saved:
            owner, name, value = self._saved.pop()
            setattr(owner, name, value)
        return False


@contextlib.contextmanager
def hang_guard(seconds, label, clock=time.monotonic):
    """Raise GateError in the main thread after ``seconds``; restore any outer timer afterwards."""
    if not hasattr(signal, "setitimer") or not _main_thread():
        raise RuntimeError("hang guard needs SIGALRM in the main thread")

    def fire(signum, frame):
        raise GateError(f"{label}: exceeded the {seconds:g} s hang guard")

    started = clock()
    previous = signal.signal(signal.SIGALRM, fire)
    outer, _ = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if outer:
            signal.setitimer(signal.ITIMER_REAL, max(outer - (clock() - started), 0.001))


def _main_thread():
    import threading
    return threading.current_thread() is threading.main_thread()


# ---------------------------------------------------------------- collection and execution


def iter_tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        else:
            yield item


@contextlib.contextmanager
def isolated_imports():
    """Undo sys.path and sys.modules changes, so nested and repeated runs import their own files."""
    path = list(sys.path)
    modules = dict(sys.modules)
    try:
        yield
    finally:
        sys.path[:] = path
        for name in [n for n in sys.modules if n not in modules]:
            del sys.modules[name]
        sys.modules.update(modules)


def collect(root, files, guards, clock, hang_seconds=HANG_SECONDS):
    """Import and load every file before any test runs. Returns ({path: (tests, seconds)}, errors).

    Each file is imported afresh (an earlier file may have imported it as a helper), under the
    runtime guards and its own hang guard, and the import is timed.
    """
    collected, errors = {}, []
    for path in files:
        full = (Path(root) / path).resolve()
        stem = full.stem
        sys.modules.pop(stem, None)
        sys.path.insert(0, str(full.parent))
        loader = unittest.TestLoader()
        guards.current = f"<import {path}>"
        started = clock()
        try:
            with hang_guard(hang_seconds, f"{path} (import)"):
                module = importlib.import_module(stem)
                if hasattr(module, "load_tests"):
                    raise GateError("module has load_tests after import; it can filter tests")
                tests = list(iter_tests(loader.loadTestsFromModule(module)))
        except Exception as exc:  # noqa: BLE001 - every import error fails the gate
            errors.append(f"{path}: import failed: {type(exc).__name__}: {exc}")
            continue
        finally:
            seconds = clock() - started
        if Path(getattr(module, "__file__", "") or "").resolve() != full:
            errors.append(f"{path}: imported {module.__name__} from another file")
            continue
        errors.extend(f"{path}: load error: {e.strip().splitlines()[-1]}" for e in loader.errors)
        broken = [t.id() for t in tests if isinstance(t, unittest.loader._FailedTest)]
        errors.extend(f"{path}: failed to load {name}" for name in broken)
        if not tests:
            errors.append(f"{path}: collected zero tests")
        collected[path] = (tests, seconds)
    ids = collections.Counter(t.id() for tests, _ in collected.values() for t in tests)
    errors.extend(f"duplicate test ID {i} collected {n} times" for i, n in sorted(ids.items()) if n > 1)
    return collected, errors


class RecordingResult(unittest.TextTestResult):
    """TextTestResult that also records (test ID, event) for every start and outcome."""

    def __init__(self, stream, guards):
        super().__init__(unittest.runner._WritelnDecorator(stream), descriptions=False, verbosity=1)
        self.events = []
        self.guards = guards

    def startTest(self, test):
        self.guards.current = test.id()
        self.events.append((test.id(), "start"))
        super().startTest(test)

    def _event(self, test, kind):
        self.events.append((test.id(), kind))

    def addSuccess(self, test):
        self._event(test, "success")
        super().addSuccess(test)

    def addFailure(self, test, err):
        self._event(test, "failure")
        super().addFailure(test, err)

    def addError(self, test, err):
        self._event(test, "error")
        super().addError(test, err)

    def addSkip(self, test, reason):
        self._event(test, "skip")
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self._event(test, "expected_failure")
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self._event(test, "unexpected_success")
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self._event(test, "subtest_failure")
        super().addSubTest(test, subtest, err)


def reconcile(expected, events, allowed=None):
    """Prove each expected ID started once and ended once with an allowed outcome. Returns errors."""
    allowed = ALLOWED_SKIPS if allowed is None else allowed
    errors = []
    want = collections.Counter(expected)
    errors.extend(f"duplicate test ID {i} expected {n} times" for i, n in sorted(want.items()) if n > 1)
    starts = collections.Counter(i for i, kind in events if kind == "start")
    terminals = collections.defaultdict(list)
    sub_failed = set()
    for test_id, kind in events:
        if kind in TERMINAL:
            terminals[test_id].append(kind)
        elif kind == "subtest_failure":
            sub_failed.add(test_id)
        elif kind != "start":
            errors.append(f"{test_id}: unknown event {kind!r}")
    for test_id in sorted(want):
        ran = starts.get(test_id, 0)
        ends = terminals.get(test_id, [])
        if ran == 0:
            errors.append(f"missing: {test_id} was collected but never ran")
            continue
        if ran > 1:
            errors.append(f"duplicate: {test_id} ran {ran} times")
        if len(ends) > 1:
            errors.append(f"duplicate: {test_id} reported {len(ends)} outcomes {ends}")
        if not ends and test_id not in sub_failed:
            errors.append(f"missing: {test_id} started but reported no outcome")
        if test_id in sub_failed:
            errors.append(f"failed: {test_id} has failing subtests")
        for kind in ends:
            if kind in ("failure", "error", "unexpected_success"):
                errors.append(f"failed: {test_id} ended with {kind}")
            elif kind in ("skip", "expected_failure") and test_id not in allowed:
                errors.append(f"unauthorized {kind}: {test_id}")
    for test_id in sorted((set(starts) | set(terminals) | sub_failed) - set(want)):
        errors.append(f"unexpected: {test_id} ran or reported but was never collected")
    return errors


def file_time_errors(seconds_by_file, ceiling=FILE_CEILING_SECONDS):
    """A file passes at exactly the ceiling and fails above it."""
    return [f"{path}: {seconds:.3f} s exceeds the {ceiling:g} s per-file ceiling"
            for path, seconds in sorted(seconds_by_file.items()) if seconds > ceiling]


# ---------------------------------------------------------------- job limits


def workflow_timeouts(text):
    """({job id: timeout-minutes or None}, errors) from a workflow's top-level ``jobs:`` block.

    Only the block style this repository uses is accepted: job ids at two spaces, job keys at four.
    Anything else under ``jobs:`` fails closed rather than letting a job escape its limit.
    """
    jobs, errors, current, in_jobs, seen = {}, [], None, False, set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "\t" in line[:len(line) - len(line.lstrip())]:
            errors.append(f"line {number}: tab indentation is not supported")
            continue
        if not line.startswith(" "):
            key = re.fullmatch(r"([A-Za-z0-9_-]+|'[^']*'|\"[^\"]*\"):(.*)", line)
            name = key.group(1).strip("'\"") if key else None
            in_jobs = name == "jobs"
            current = None
            if in_jobs and key.group(2).split("#", 1)[0].strip():
                errors.append(f"line {number}: jobs must be a block mapping")
            continue
        if not in_jobs:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 2:
            match = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*(#.*)?", line)
            if not match:
                errors.append(f"line {number}: unsupported job declaration {line.strip()!r}")
                current = None
                continue
            current = match.group(1)
            if current in jobs:
                errors.append(f"line {number}: job {current} is declared twice")
            jobs[current] = None
            seen = set()
        elif indent < 4 or current is None:
            errors.append(f"line {number}: unsupported YAML under jobs: {line.strip()!r}")
        elif indent == 4:
            # Job keys must be plain names; explicit (?), quoted, flow or sequence keys fail closed.
            key = re.fullmatch(r"    ([A-Za-z0-9_-]+):(?:\s.*)?", line)
            if not key:
                errors.append(f"line {number}: unsupported job key syntax {line.strip()!r} in job {current}")
                continue
            if key.group(1) in seen:
                errors.append(f"line {number}: job {current} declares {key.group(1)} twice")
            seen.add(key.group(1))
            if key.group(1) == "timeout-minutes":
                match = re.fullmatch(r"    timeout-minutes:\s*([0-9]+)\s*(#.*)?", line)
                if match:
                    jobs[current] = int(match.group(1))
                else:
                    jobs[current] = line.split(":", 1)[1].split("#", 1)[0].strip()
    return jobs, errors


def load_timings(path):
    """(data, errors) for one ci-timings.json file; checks shape, not age."""
    label = str(path)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"{label}: unreadable: {exc}"]
    keys = {"measured_at", "workflow", "runs", "first_run", "last_run", "jobs"}
    if not isinstance(data, dict) or set(data) != keys:
        return None, [f"{label}: keys must be exactly {sorted(keys)}"]
    errors = []
    try:
        data["measured_at"] = datetime.date.fromisoformat(data["measured_at"])
    except (TypeError, ValueError):
        errors.append(f"{label}: measured_at must be YYYY-MM-DD")
    for key in ("runs", "first_run", "last_run"):
        if not isinstance(data[key], int) or isinstance(data[key], bool) or data[key] <= 0:
            errors.append(f"{label}: {key} must be a positive integer")
    if not errors and data["first_run"] > data["last_run"]:
        errors.append(f"{label}: first_run is after last_run")
    if not isinstance(data["workflow"], str) or not isinstance(data["jobs"], dict) or not data["jobs"]:
        errors.append(f"{label}: workflow must be a path and jobs a non-empty object")
    else:
        for job, entry in data["jobs"].items():
            p95 = entry.get("p95_minutes") if isinstance(entry, dict) else None
            if not isinstance(p95, (int, float)) or isinstance(p95, bool) or not 0 < p95 < 1e6 \
                    or set(entry) != {"p95_minutes"}:
                errors.append(f"{label}: {job} needs exactly one positive p95_minutes")
    return (None if errors else data), errors


def limits(data):
    return {job: max(3, math.ceil(entry["p95_minutes"] * 1.5)) for job, entry in data["jobs"].items()}


def fresh(data, today):
    return 0 <= (today - data["measured_at"]).days <= TIMINGS_MAX_AGE_DAYS


def job_limit_errors(root, today, base_timings=None):
    """Check the workflow's job limits against the measurement.

    The PR's own ``.github/ci-timings.json`` must be valid and at most 35 days old, and every job
    limit must fit it. When ``base_timings`` (the base commit's file) exists, every limit must also
    fit the base measurement, so a PR cannot raise a limit with numbers it supplies itself; and a
    stale base measurement is only replaced by a newer sample (a later ``last_run``).
    """
    root = Path(root)
    data, errors = load_timings(root / TIMINGS_PATH)
    if data is None:
        return errors
    if not fresh(data, today):
        age = (today - data["measured_at"]).days
        errors.append(f"{TIMINGS_PATH}: measured_at {data['measured_at']} is {age} days old "
                      f"(allowed 0..{TIMINGS_MAX_AGE_DAYS}); re-measure from recent first-attempt PR runs")
    caps = None  # None: no base measurement (push to main, or the first PR that adds one)
    if base_timings is not None and Path(base_timings).exists():
        base, base_errors = load_timings(base_timings)
        if base is None:
            return errors + [f"base measurement: {e}" for e in base_errors]
        if base["workflow"] != data["workflow"]:
            errors.append(f"{TIMINGS_PATH}: workflow changed from {base['workflow']} to {data['workflow']}")
        if not fresh(base, today) and data["last_run"] <= base["last_run"]:
            errors.append(f"base measurement from {base['measured_at']} is stale and the PR adds no newer "
                          f"runs (last_run {data['last_run']} <= {base['last_run']})")
        caps = limits(base)
    try:
        timeouts, parse_errors = workflow_timeouts((root / data["workflow"]).read_text(encoding="utf-8"))
    except OSError as exc:
        return errors + [f"{TIMINGS_PATH}: workflow unreadable: {exc}"]
    errors.extend(f"{data['workflow']}: {e}" for e in parse_errors)
    own = limits(data)
    for job, timeout in sorted(timeouts.items()):
        if job not in own:
            errors.append(f"{job}: no entry in {TIMINGS_PATH}")
        elif not isinstance(timeout, int) or timeout <= 0:
            errors.append(f"{job}: timeout-minutes must be a positive integer, got {timeout!r}")
        elif timeout > own[job]:
            errors.append(f"{job}: timeout-minutes {timeout} exceeds max(3, ceil("
                          f"{data['jobs'][job]['p95_minutes']} x 1.5)) = {own[job]}")
        elif caps is not None and timeout > caps.get(job, 3):
            # A job the base never measured (new or renamed) gets the 3-minute floor, never a
            # limit derived from numbers the PR supplies itself.
            source = "the base measurement's limit" if job in caps else "the floor for a job the base never measured"
            errors.append(f"{job}: timeout-minutes {timeout} exceeds {caps.get(job, 3)} ({source}); "
                          "a limit is raised only after a reviewed re-measurement is on the base branch")
    for job in sorted(set(own) - set(timeouts)):
        errors.append(f"{TIMINGS_PATH}: job {job} is not in {data['workflow']}")
    if not timeouts:
        errors.append(f"{data['workflow']}: no jobs found")
    return errors


# ---------------------------------------------------------------- gate


def verify(root, stream=None, clock=time.perf_counter, hang_seconds=HANG_SECONDS,
           allowed=None, today=None, check_limits=True, base_timings=None):
    """Run the whole gate. Returns (errors, summary dict)."""
    root = Path(root).resolve()
    stream = stream if stream is not None else sys.stdout
    allowed = ALLOWED_SKIPS if allowed is None else allowed
    files, errors = discover(root)
    for path in files:
        source = (root / path).read_text(encoding="utf-8")
        try:
            errors.extend(static_findings(path, source, Path(path).stem, allowed))
        except SyntaxError as exc:
            errors.append(f"{path}: syntax error: {exc}")
    summary = {"files": len(files), "collected": 0, "executed": 0, "seconds": {}}
    with isolated_imports(), Guards(root) as guards:
        collected, collect_errors = collect(root, files, guards, clock, hang_seconds)
        errors.extend(collect_errors)
        expected = [t.id() for tests, _ in collected.values() for t in tests]
        summary["collected"] = len(expected)
        result = RecordingResult(stream, guards)
        if not collect_errors:
            for path, (tests, load_seconds) in collected.items():
                started = clock()
                try:
                    with hang_guard(hang_seconds, path):
                        unittest.TestSuite(tests).run(result)
                except GateError as exc:
                    errors.append(str(exc))
                finally:
                    summary["seconds"][path] = load_seconds + (clock() - started)
            result.printErrors()
            errors.extend(reconcile(expected, result.events, allowed))
        summary["executed"] = sum(1 for _, kind in result.events if kind == "start")
    errors.extend(f"guard: {v}" for v in guards.violations)
    errors.extend(file_time_errors(summary["seconds"]))
    if check_limits:
        today = today or datetime.datetime.now(datetime.timezone.utc).date()
        errors.extend(job_limit_errors(root, today, base_timings))
    return errors, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="Repository root (default: current directory).")
    parser.add_argument("--base-timings", help="The base commit's ci-timings.json (pull requests); "
                        "limits may not exceed it. A missing file means the base has none yet.")
    args = parser.parse_args(argv)
    errors, summary = verify(args.root, base_timings=args.base_timings)
    print()
    for path, seconds in sorted(summary["seconds"].items()):
        print(f"{seconds:8.3f} s  {path}")
    print(f"{summary['files']} files, {summary['collected']} tests collected, {summary['executed']} executed.")
    if errors:
        print(f"ci-gate verification FAILED ({len(errors)}):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("ci-gate verification passed: every collected test ran exactly once.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
