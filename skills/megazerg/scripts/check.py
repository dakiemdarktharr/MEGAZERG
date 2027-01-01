"""Run the declared MEGAZERG tests and print a receipt. Python 3.10+, stdlib only.

An exit code or a printed "OK" is not evidence that tests ran. This entry point
records the outcome of every test through a unittest result object, compares the
IDs with tests/required.json and exits nonzero unless each one passed. The receipt
covers this skill's own test suite. It is not a ledger proof for a task.

The tests run in a child process. A test can end that process at any point and with
any exit code, so this process owns the receipt and the exit code. It accepts only a
complete result from a child that ended normally. Tests run with the user's
permissions and must be trusted. Process supervision is not a sandbox.
"""
import argparse
from collections import Counter, defaultdict
import contextlib
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
# A test can report more than one outcome through subtests. The worst one stands.
# A permitted skip must not hide an expected failure under the same ID.
RANK = ('passed', 'skipped', 'expected_failure', 'failed', 'error')
# Seconds that an interrupted child gets to clean up, once by itself and once after a signal.
GRACE = 2


class Outcomes(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = {}
        self.completed = defaultdict(list)
        self.current = None

    def startTest(self, test):
        super().startTest(test)
        self.current = None

    def note(self, test, outcome):
        # A regular TestCase can itself define a method named test_case.
        key = test.test_case.id() if isinstance(test, unittest.case._SubTest) else test.id()
        self.current = max(self.current or outcome, outcome, key=RANK.index)
        self.seen[key] = max(self.seen.get(key, outcome), outcome, key=RANK.index)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.note(test, 'passed')

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.note(test, 'failed')

    def addError(self, test, err):
        super().addError(test, err)
        self.note(test, 'error')

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.note(test, 'skipped')

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.note(test, 'expected_failure')

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.note(test, 'failed')

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.note(test, 'failed' if issubclass(err[0], test.failureException) else 'error')

    def stopTest(self, test):
        super().stopTest(test)
        if self.current is None:
            self.note(test, 'error')
        self.completed[id(test), test.id()].append(self.current)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def checked_call(method, failure, *, asynchronous=False, after=None):
    """Catch deferred work before unittest discards a callback's return value."""
    def checked(result):
        # contextlib retains the generator factory until __enter__ or
        # __aenter__. Never enter a returned manager on the test's behalf.
        if (isinstance(result, (contextlib._GeneratorContextManager, contextlib._AsyncGeneratorContextManager))
                and hasattr(result, 'func')):
            raise failure('unentered generator context manager returned by a test or fixture')
        if inspect.isawaitable(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
            if inspect.iscoroutine(result):
                result.close()
            raise failure('unexecuted coroutine or generator returned by a test or fixture')
        if after is not None:
            after()
        return result

    if asynchronous and inspect.iscoroutinefunction(method):
        @functools.wraps(method)
        async def called(*args, **kwargs):
            return checked(await method(*args, **kwargs))
    else:
        @functools.wraps(method)
        def called(*args, **kwargs):
            return checked(method(*args, **kwargs))
    return called


class CheckedCleanups(list):
    """Wrap each callback as unittest pops it, including cleanups registered by another cleanup."""
    def __init__(self, stack, *, asynchronous=False):
        super().__init__(stack)
        self.asynchronous = asynchronous

    def pop(self, index=-1):
        callback, args, kwargs = super().pop(index)
        return checked_call(callback, AssertionError, asynchronous=self.asynchronous), args, kwargs


def require_body(case):
    name = getattr(case, '_testMethodName', None)
    if not name:
        return
    asynchronous = isinstance(case, unittest.IsolatedAsyncioTestCase)
    case._cleanups = CheckedCleanups(case._cleanups, asynchronous=asynchronous)
    # unittest selects the test method after module/class setup. Fixtures can
    # also replace tearDown during setUp or the test. Check the callbacks in
    # their own phase so an instance wrapper cannot hide a later class change.
    def phase(call, *callbacks, following=None):
        @functools.wraps(call)
        def run(*args):
            if callbacks[0] in ('tearDown', 'asyncTearDown'):
                # A skipped subtest or cleanup can suppress addExpectedFailure.
                # Preserve the actual exception unittest captured in the body
                # before it clears the outcome, without inferring one from a decorator.
                outcome = getattr(case, '_outcome', None)
                if getattr(outcome, 'expectedFailure', None) is not None and isinstance(outcome.result, Outcomes):
                    outcome.result.note(case, 'expected_failure')
            with contextlib.ExitStack() as stack:
                def wrap(key, after=None):
                    method = getattr(case, key, None)
                    if method is not None:
                        checked = checked_call(method, case.failureException,
                                               asynchronous=key.startswith('async'), after=after)
                        stack.enter_context(patch.object(case, key, checked))

                for key in callbacks:
                    wrap(key, (lambda: wrap(following)) if following else None)
                return call(*args)
        return run

    # IsolatedAsyncioTestCase calls two fixtures per phase. Resolve the second
    # one only after the first has run, in unittest's own event loop/context.
    if asynchronous:
        case._callSetUp = phase(case._callSetUp, 'setUp', following='asyncSetUp')
        case._callTearDown = phase(case._callTearDown, 'asyncTearDown', following='tearDown')
        test = case._callTestMethod
    elif isinstance(case, unittest.FunctionTestCase):
        # Its runTest, setUp and tearDown all discard the inner callback's result.
        case._callSetUp = phase(case._callSetUp, 'setUp', '_setUpFunc')
        case._callTearDown = phase(case._callTearDown, 'tearDown', '_tearDownFunc')
        test = phase(case._callTestMethod, '_testFunc')
    else:
        case._callSetUp = phase(case._callSetUp, 'setUp')
        case._callTearDown = phase(case._callTearDown, 'tearDown')
        test = case._callTestMethod

    def run_test(method):
        return test(checked_call(method, case.failureException, asynchronous=asynchronous))
    case._callTestMethod = run_test


def fixture_lookup(owner, name, *default):
    """Check the bound hook selected by TestSuite, even if an earlier fixture replaced it."""
    hook = getattr(owner, name, *default)
    if name in ('setUpModule', 'tearDownModule', 'setUpClass', 'tearDownClass') and callable(hook):
        return checked_call(hook, AssertionError)
    return hook


def shared_fixtures(classes):
    """Also guard hooks called directly, for example through super().setUpClass()."""
    # The module and class cleanup runners discard return values directly.
    unittest.case._module_cleanups = CheckedCleanups(unittest.case._module_cleanups)
    for cls in classes:
        if hasattr(cls, '_class_cleanups'):
            cls._class_cleanups = CheckedCleanups(cls._class_cleanups)
    for base in {base for cls in classes for base in cls.__mro__} - {object, unittest.TestCase}:
        for name in ('setUpClass', 'tearDownClass'):
            hook = vars(base).get(name)
            if isinstance(hook, classmethod):
                setattr(base, name, classmethod(checked_call(hook.__func__, AssertionError)))
            elif isinstance(hook, staticmethod):
                setattr(base, name, staticmethod(checked_call(hook.__func__, AssertionError)))
            elif callable(hook):
                setattr(base, name, checked_call(hook, AssertionError))
    for module in {sys.modules.get(cls.__module__) for cls in classes}:
        for name in ('setUpModule', 'tearDownModule'):
            hook = getattr(module, name, None)
            if callable(hook):
                setattr(module, name, checked_call(hook, AssertionError))


def declared(path):
    return parse_manifest(path.read_bytes())


def parse_manifest(content):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate manifest key')
        return obj

    data = json.loads(content.decode('utf-8'), object_pairs_hook=unique)
    required, may_skip = data.get('required'), data.get('may_skip', [])
    for names in (required, may_skip):
        if not (isinstance(names, list) and all(isinstance(k, str) and k.strip() for k in names)
                and len(set(names)) == len(names)):
            raise ValueError('test IDs must be a list of unique names')
    if not required:
        raise ValueError('declare at least one required test')
    if not set(may_skip) <= set(required):
        raise ValueError('may_skip must name required tests')
    return required, may_skip


def fingerprint(*roots):
    """Bind the receipt to the bytes of the code and tests that were present."""
    h = hashlib.sha256()
    for root in roots:
        # Path objects sort differently on Windows. Plain names give one order everywhere.
        for name in sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()):
            if '__pycache__' not in name.split('/'):
                h.update(f'{name}\0'.encode())
                h.update(hashlib.sha256((root / name).read_bytes()).digest())
    return h.hexdigest()


def judge(required, may_skip, discovered, seen, no_skips=False, *, completed=None):
    """Return the receipt fields and every reason the run is not acceptable."""
    problems = []
    # Keep the worst outcome per ID for the manifest, but account for each
    # occurrence separately so an earlier pass cannot hide a missing run.
    expected = Counter(discovered)
    if completed is None:
        completed = [(k, v) for k, v in seen.items() if k in expected]
    finished = Counter(k for k, _ in completed)
    pending = expected - finished
    for k in sorted(pending):
        if k in seen:
            problems.append(f'{k}: completed {finished[k]} of {expected[k]} cases')
    count = Counter(outcome for _, outcome in completed)
    count.update(v for k, v in seen.items() if k not in expected)
    missing = sorted(set(required) - set(discovered))
    unlisted = sorted((set(discovered) | set(seen)) - set(required))
    if not discovered:
        problems.append('no tests discovered')
    elif not any(k in expected and outcome == 'passed' for k, outcome in completed):
        problems.append('no effective passes')
    if missing:
        problems.append('required tests not discovered: ' + ', '.join(missing))
    if unlisted:
        problems.append('tests or fixtures absent from the manifest: ' + ', '.join(unlisted))
    for k in required:
        outcome = seen.get(k, 'not_run')
        if k in missing or outcome == 'passed':
            continue
        if outcome == 'skipped' and k in may_skip and not no_skips:
            continue
        problems.append(f'{k}: {outcome}')
    # Fixture errors stay visible in outcomes but are not executions of discovered tests.
    executed = sum(outcome != 'skipped' for _, outcome in completed)
    counts = dict(required=len(required), discovered=len(discovered),
                  executed=executed, passed=count['passed'], failed=count['failed'],
                  errors=count['error'], skipped=count['skipped'], expected_failures=count['expected_failure'],
                  not_run=sum(pending.values()))
    return counts, problems


def windows_job():
    """Only this worker owns the job handle. Its exit closes the job and stops descendants."""
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimits(c.Structure):
        _fields_ = [('process_time', c.c_longlong), ('job_time', c.c_longlong), ('flags', w.DWORD),
                    ('min_set', c.c_size_t), ('max_set', c.c_size_t), ('active', w.DWORD),
                    ('affinity', c.c_size_t), ('priority', w.DWORD), ('scheduling', w.DWORD)]

    class ExtendedLimits(c.Structure):
        _fields_ = [('basic', BasicLimits), ('io_counters', c.c_ulonglong * 6), ('memory', c.c_size_t * 4)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job or not kernel.SetInformationJobObject(w.HANDLE(job), 9, c.byref(limits), c.sizeof(limits)):
        raise c.WinError(c.get_last_error())
    if not kernel.AssignProcessToJobObject(w.HANDLE(job), w.HANDLE(-1)):  # current process
        raise c.WinError(c.get_last_error())
    # Intentionally leave the non-inheritable handle open for the process lifetime.


def watch_supervisor():
    """The supervisor owns the only write end. Even a hard kill closes it."""
    parent = os.dup(0)
    with open(os.devnull, 'rb') as empty:
        os.dup2(empty.fileno(), 0)
    if os.name == 'nt':
        windows_job()
    elif os.getpgrp() != os.getpid():
        raise ValueError('test worker requires its own process group')

    def monitor():
        try:
            os.read(parent, 1)
        finally:
            if os.name != 'nt':
                os.killpg(os.getpid(), signal.SIGKILL)
            os._exit(1)

    threading.Thread(target=monitor, daemon=True).start()


def execute(suite, result_file):
    """Child process. Run the tests, then write one complete result."""
    try:
        # -B suppresses writes but still loads stale bytecode. Use an empty cache.
        sys.pycache_prefix = str(Path(tempfile.gettempdir()) / f'megazerg-{os.getpid()}-nocache')
        tests = unittest.TestLoader().discover(str(suite))
        # Hold the discovered objects until the run ends so their identities
        # cannot be reused when unittest releases completed cases.
        items = list(cases(tests))
        discovered = [case.id() for case in items]
        slots = Counter((id(case), key) for case, key in zip(items, discovered))
        shared_fixtures({type(case) for case in items})
        for case in {id(item): item for item in items}.values():
            require_body(case)
        # TestSuite looks up shared hooks with getattr immediately before calling
        # them. Scope the lookup to unittest.suite in this worker, leaving builtins alone.
        with patch.object(unittest.suite, 'getattr', fixture_lookup, create=True):
            result = unittest.TextTestRunner(sys.stderr, verbosity=2, resultclass=Outcomes).run(tests)
    except SystemExit as e:
        # unittest lets this through from module and class fixtures, even after a failure.
        raise ValueError(f'a fixture stopped the run with SystemExit({e.code})') from None
    # A suite may register one object several times. Extra retries of it
    # cannot fill another object's slot, even if both report the same test ID.
    completed = []
    for slot, limit in slots.items():
        outcomes = result.completed[slot]
        if len(outcomes) > limit:
            outcomes[limit-1:] = [max(outcomes[limit-1:], key=RANK.index)]
        completed.extend((slot[1], outcome) for outcome in outcomes)
    json.dump(dict(discovered=discovered, seen=result.seen, completed=completed,
                   successful=result.wasSuccessful()), result_file)


def wait(child, seconds, received, most):
    """Wait for the child until the time is up or more than the given number of signals arrived."""
    end = time.monotonic() + seconds
    while child.poll() is None and time.monotonic() < end and len(received) <= most:
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(.1)
    return child.poll() is not None


def supervise(suite):
    """Run the child and return its result. Reject a child that ended early, whatever its exit code."""
    # Record signals instead of raising. An exception while the child is being created
    # would lose the only handle to it.
    received, previous = [], {}
    for number in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(number) != signal.SIG_IGN:
            previous[number] = signal.signal(number, lambda n, frame: received.append(n)) or signal.SIG_DFL
    try:
        with tempfile.TemporaryFile() as result_file:
            sys.stderr.flush()
            child = subprocess.Popen([sys.executable, '-B', __file__, '--suite', str(suite), '--worker'],
                                     stdin=subprocess.PIPE, stdout=result_file, start_new_session=os.name != 'nt')
            try:
                wait(child, float('inf'), received, 0)
                # Give the worker time to finish before interrupting its isolated group.
                if received and not wait(child, GRACE, received, 1) and os.name != 'nt':
                    child.send_signal(signal.SIGINT)
                    wait(child, GRACE, received, 1)
            finally:
                if os.name != 'nt':
                    # Also clean up descendants if a test abruptly terminated the worker.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                child.kill()
                child.wait()
                child.stdin.close()
            try:
                result_file.seek(0)
                result = json.load(result_file)
            except (OSError, ValueError):
                result = None
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    if signal.SIGINT in received:
        raise KeyboardInterrupt
    if received:
        sys.exit(128 + received[0])
    if child.returncode or not result:
        raise ValueError(f'the test process ended with exit code {child.returncode} '
                         + ('after' if result else 'without') + ' a complete result')
    return result


def run(suite, manifest, no_skips=False):
    roots = [suite] if suite != SKILL / 'tests' else [SKILL]
    before = fingerprint(*roots)
    manifest_bytes = manifest.read_bytes()
    required, may_skip = parse_manifest(manifest_bytes)
    result = supervise(suite)
    discovered, seen = result['discovered'], result['seen']
    counts, problems = judge(required, may_skip, discovered, seen, no_skips, completed=result['completed'])
    if not result['successful'] and not problems:
        problems.append('unittest reported failure')
    if fingerprint(*roots) != before or manifest.read_bytes() != manifest_bytes:
        problems.append('files changed while tests were running')
    return dict(receipt='megazerg-check/1', scope='skill test suite, not a ledger proof',
                verdict='FAIL' if problems else 'PASS', problems=problems, counts=counts,
                skipped=sorted(k for k, v in seen.items() if v == 'skipped'),
                outcomes=dict(sorted(seen.items())), python=sys.version.split()[0],
                platform=sys.platform, source_sha256=before)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--suite', type=Path, default=SKILL / 'tests')
    cli.add_argument('--manifest', type=Path)
    cli.add_argument('--no-skips', action='store_true', help='reject permitted skips too')
    cli.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    a = cli.parse_args()
    suite = a.suite.resolve()
    if a.worker:
        watch_supervisor()
        # Keep the result channel private before importing tests. All test output goes to stderr.
        with os.fdopen(os.dup(1), 'w', encoding='utf-8') as result_file:
            os.dup2(2, 1)
            return execute(suite, result_file)
    receipt = run(suite, a.manifest or suite / 'required.json', a.no_skips)
    print(json.dumps(receipt, indent=2))
    return receipt['verdict'] != 'PASS'


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    try:
        sys.exit(main())
    except (OSError, ImportError, ValueError, TypeError, AttributeError) as e:
        sys.exit(f'Blocked: {e}')
