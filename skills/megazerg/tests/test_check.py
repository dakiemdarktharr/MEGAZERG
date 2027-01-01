"""Run the check entry point as a process against small synthetic suites."""
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

CHECK = Path(__file__).resolve().parents[1] / 'scripts/check.py'
sys.path.insert(0, str(CHECK.parent))
import check


class Gate(unittest.TestCase):
    def check(self, source, required, *flags, may_skip=()):
        with tempfile.TemporaryDirectory() as tmp:
            suite = Path(tmp)
            if source is not None:
                (suite / 'test_sample.py').write_text('import unittest\nclass T(unittest.TestCase):\n'
                    + textwrap.indent(textwrap.dedent(source), '    '), encoding='utf-8')
            (suite / 'required.json').write_text(json.dumps(
                dict(required=['test_sample.T.' + k for k in required], may_skip=['test_sample.T.' + k for k in may_skip])))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, *flags],
                               capture_output=True, text=True, timeout=60)
        return p, json.loads(p.stdout) if p.stdout else None

    def rejected(self, *args, reason, **kwargs):
        p, receipt = self.check(*args, **kwargs)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertRegex(' | '.join(receipt['problems']), reason)
        return receipt['counts']

    def test_pass(self):
        p, receipt = self.check('def test_a(self): self.assertEqual(1 + 1, 2)', ['test_a'])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(receipt['verdict'], 'PASS')
        self.assertEqual(receipt['counts'], dict(required=1, discovered=1, executed=1, passed=1, failed=0, errors=0,
                                                 skipped=0, expected_failures=0, not_run=0))
        self.assertEqual(receipt['outcomes'], {'test_sample.T.test_a': 'passed'})

    def test_method_named_test_case(self):
        p, receipt = self.check('def test_case(self): self.assertEqual(2 + 2, 4)', ['test_case'], '--no-skips')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(receipt['verdict'], 'PASS')
        self.assertEqual(receipt['outcomes'], {'test_sample.T.test_case': 'passed'})
        self.assertEqual([receipt['counts'][k] for k in ('discovered', 'executed', 'passed')], [1, 1, 1])

    def test_named_case_subtest_outcomes(self):
        source = """
            def test_case(self):
                with self.subTest(outer=1):
                    with self.subTest(inner=1):
                        self.skipTest('optional')
            def test_other(self):
                with self.subTest(outer=2):
                    with self.subTest(inner=2):
                        self.assertEqual(1, 1)
        """
        names = ['test_case', 'test_other']
        for flags, code in (([], 0), (['--no-skips'], 1)):
            with self.subTest(flags=flags):
                p, receipt = self.check(source, names, *flags, may_skip=['test_case'])
                self.assertEqual(p.returncode, code, p.stderr)
                self.assertIsNotNone(receipt, p.stderr)
                self.assertEqual(receipt['outcomes'], {'test_sample.T.test_case': 'skipped',
                                                       'test_sample.T.test_other': 'passed'})
        mixed = """
            def test_case(self):
                with self.subTest(outer=1):
                    with self.subTest(inner=1): self.fail()
                    with self.subTest(inner=2): self.skipTest('later')
            def test_other(self):
                with self.subTest(outer=2):
                    with self.subTest(inner=1): self.skipTest('earlier')
                    with self.subTest(inner=2): raise RuntimeError()
                    with self.subTest(inner=3): self.fail()
        """
        p, receipt = self.check(mixed, names, may_skip=names)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIsNotNone(receipt, p.stderr)
        self.assertEqual(receipt['outcomes'], {'test_sample.T.test_case': 'failed',
                                               'test_sample.T.test_other': 'error'})

    def test_repeated_id_requires_each_run(self):
        source = """
            import unittest
            class T(unittest.TestCase):
                def test_number(self):
                    if self.number == 'skip': self.skipTest('later')
                    self.assertNotEqual(self.number, -1)
                def run(self, result=None):
                    if self.number == 'silent':
                        result.startTest(self)
                        result.stopTest(self)
                        return result
                    result = super().run(result)
                    if self.number == 'stop': result.stop()
                    return result

            def load_tests(loader, tests, pattern):
                suite = unittest.TestSuite()
                for n in NUMBERS:
                    case = T('test_number')
                    case.number = n
                    suite.addTest(case)
                return suite
        """
        key = 'test_sample.T.test_number'
        for numbers, verdict, outcome, executed in (
            (['stop', -1], 'FAIL', 'passed', 1),
            ([1, 'stop', 2], 'FAIL', 'passed', 2),
            ([1, 'silent'], 'FAIL', 'error', 2),
            ([1, -1], 'FAIL', 'failed', 2),
            ([-1, 1], 'FAIL', 'failed', 2),
            ([1, 'skip'], 'FAIL', 'skipped', 1),
            ([1, 'stop'], 'PASS', 'passed', 2),
            ([1, 2], 'PASS', 'passed', 2),
        ):
            with self.subTest(numbers=numbers), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source).replace('NUMBERS', repr(numbers)))
                Path(tmp, 'required.json').write_text(json.dumps(dict(required=[key])))
                p = subprocess.run([sys.executable, '-I', '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                                   capture_output=True, text=True, timeout=60)
                receipt = json.loads(p.stdout)
                self.assertEqual(p.returncode, int(verdict == 'FAIL'), p.stderr)
                self.assertEqual(receipt['verdict'], verdict)
                self.assertEqual(receipt['outcomes'], {key: outcome})
                counts = receipt['counts']
                pending = len(numbers) - executed - numbers.count('skip')
                self.assertEqual((counts['discovered'], counts['executed'], counts['not_run']),
                                 (len(numbers), executed, pending))
                self.assertEqual(counts['skipped'], numbers.count('skip'))
                self.assertEqual(counts['passed'], executed - numbers[:executed].count(-1) - numbers.count('silent'))
                if pending:
                    self.assertIn(key, ' '.join(receipt['problems']))

    def test_expected_failure_with_skip_in_same_case(self):
        source = """
            def test_good(self): pass
            @unittest.expectedFailure
            def test_cleanup(self):
                self.addCleanup(self.skipTest, 'optional')
                self.fail('expected')
            @unittest.expectedFailure
            def test_sub(self):
                with self.subTest(n=1): self.skipTest('optional')
                with self.subTest(n=2): self.fail('expected')
        """
        names = ['test_good', 'test_cleanup', 'test_sub']
        for flags in ([], ['--no-skips']):
            with self.subTest(flags=flags):
                p, receipt = self.check(source, names, *flags, may_skip=names[1:])
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(receipt['verdict'], 'FAIL')
                self.assertEqual(receipt['outcomes'], {'test_sample.T.test_good': 'passed',
                                                       'test_sample.T.test_cleanup': 'expected_failure',
                                                       'test_sample.T.test_sub': 'expected_failure'})
                counts = receipt['counts']
                self.assertEqual((counts['executed'], counts['expected_failures'], counts['skipped']), (3, 2, 0))
                self.assertEqual(receipt['skipped'], [])

        # A decorator alone is not evidence that an expected failure occurred.
        skips = """
            def test_good(self): pass
            @unittest.skip('optional')
            @unittest.expectedFailure
            def test_before(self): self.fail()
            @unittest.expectedFailure
            def test_body(self): self.skipTest('optional')
            @unittest.expectedFailure
            def test_sub(self):
                with self.subTest(n=1): self.skipTest('optional')
                with self.subTest(n=2): self.assertTrue(True)
        """
        names = ['test_good', 'test_before', 'test_body', 'test_sub']
        for flags, code in (([], 0), (['--no-skips'], 1)):
            with self.subTest(skips=flags):
                p, receipt = self.check(skips, names, *flags, may_skip=names[1:])
                self.assertEqual(p.returncode, code, p.stderr)
                counts = receipt['counts']
                self.assertEqual((counts['passed'], counts['expected_failures'], counts['skipped']), (1, 0, 3))

    def test_repeated_id_with_permitted_skip(self):
        source = """
            import unittest
            class T(unittest.TestCase):
                def test_a(self):
                    if self.n == 2: self.skipTest('optional')
                    self.assertEqual(self.n, 1)

            class U(unittest.TestCase):
                def test_b(self): pass

            def load_tests(loader, tests, pattern):
                suite = unittest.TestSuite()
                for n in NUMBERS:
                    if n == 4:
                        suite.addTest(U('test_b'))
                        continue
                    case = T('test_a')
                    case.n = n
                    case.__unittest_expecting_failure__ = n == 3
                    suite.addTest(case)
                return suite
        """
        key = 'test_repeat.T.test_a'
        for numbers, flags, problem in (
            ([1, 2], [], None),
            ([2, 1], [], None),
            ([1, 2], ['--no-skips'], 'skipped'),
            ([2, 2], [], 'no effective passes'),
            ([1, 3, 2], [], 'expected_failure'),
            ([2, 3, 1], [], 'expected_failure'),
            ([1, 3, 2, 4], [], 'expected_failure'),
        ):
            with self.subTest(numbers=numbers, flags=flags), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, 'test_repeat.py').write_text(textwrap.dedent(source).replace('NUMBERS', repr(numbers)))
                expected = {key: 'expected_failure' if 3 in numbers else 'skipped'}
                if 4 in numbers:
                    expected['test_repeat.U.test_b'] = 'passed'
                Path(tmp, 'required.json').write_text(json.dumps(dict(required=list(expected), may_skip=[key])))
                p = subprocess.run([sys.executable, '-I', '-B', str(CHECK), '--suite', tmp, *flags],
                                   capture_output=True, text=True, timeout=60)
                receipt = json.loads(p.stdout)
                self.assertEqual(p.returncode, int(problem is not None), p.stderr)
                self.assertEqual(receipt['verdict'], 'FAIL' if problem else 'PASS')
                counts = receipt['counts']
                self.assertEqual((counts['discovered'], counts['executed'], counts['not_run']),
                                 (len(numbers), len(numbers) - numbers.count(2), 0))
                self.assertEqual((counts['passed'], counts['skipped'], counts['expected_failures']),
                                 (numbers.count(1) + numbers.count(4), numbers.count(2), numbers.count(3)))
                self.assertEqual(receipt['outcomes'], expected)
                problems = ' '.join(receipt['problems'])
                if problem:
                    self.assertIn(problem, problems)
                else:
                    self.assertEqual(problems, '')
                self.assertEqual('no effective passes' in problems, counts['passed'] == 0)

    def test_retries_cannot_replace_another_case(self):
        source = """
            import unittest
            class T(unittest.TestCase):
                def test_a(self):
                    print('\\nran', self.n, flush=True)
                    self.assertEqual(self.n, 1)
                def run(self, result):
                    super().run(result)
                    if self.n == 1:
                        if RETRY:
                            if RETRY == 'fail': self.n = 2
                            super().run(result)
                        if STOP: result.stop()
                    return result

            def load_tests(loader, tests, pattern):
                first, second = T('test_a'), T('test_a')
                first.n, second.n = 1, 2
                return unittest.TestSuite(CASES)
        """
        key = 'test_pair.T.test_a'
        for cases, retry, stop, outcome, missing, calls in (
            ('[first, second]', True, True, 'passed', 1, [1, 1]),
            ('[first, second]', False, True, 'passed', 1, [1]),
            ('[first, second]', False, False, 'failed', 0, [1, 2]),
            ('[first, second]', True, False, 'failed', 0, [1, 1, 2]),
            ('[first, first]', False, False, 'passed', 0, [1, 1]),
            ('[first]', 'fail', False, 'failed', 0, [1, 2]),
            ('[first, first, second]', True, True, 'passed', 1, [1, 1]),
        ):
            with self.subTest(cases=cases, retry=retry, stop=stop), tempfile.TemporaryDirectory() as tmp:
                code = textwrap.dedent(source).replace('CASES', cases)
                code = code.replace('RETRY', repr(retry)).replace('STOP', str(stop))
                Path(tmp, 'test_pair.py').write_text(code)
                Path(tmp, 'required.json').write_text(json.dumps(dict(required=[key])))
                p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                                   capture_output=True, text=True, timeout=60)
                receipt = json.loads(p.stdout)
                self.assertEqual([int(line[-1]) for line in p.stderr.splitlines() if line.startswith('ran ')], calls)
                fail = bool(missing or outcome != 'passed')
                self.assertEqual(p.returncode, int(fail), p.stderr)
                self.assertEqual(receipt['verdict'], 'FAIL' if fail else 'PASS')
                self.assertEqual(receipt['outcomes'], {key: outcome})
                counts = receipt['counts']
                self.assertEqual(counts['not_run'], missing)
                self.assertEqual(counts['executed'] + missing, counts['discovered'])
                self.assertEqual(counts['failed'], int(outcome == 'failed'))
                if missing:
                    self.assertIn(key, ' '.join(receipt['problems']))

    def test_zero_tests(self):
        self.assertEqual(self.rejected(None, ['test_a'], reason='no tests discovered')['discovered'], 0)
        p, receipt = self.check('def test_a(self): pass', [])
        self.assertEqual((p.returncode, receipt), (1, None))
        self.assertIn('at least one required test', p.stderr)

    def test_omitted(self):
        self.rejected('def test_a(self): pass', ['test_a', 'test_b'], reason='not discovered: test_sample.T.test_b')
        self.rejected('def test_a(self): pass\ndef test_new(self): pass', ['test_a'], reason='absent from the manifest')

    def test_skips(self):
        skipped = "@unittest.skip('later')\ndef test_a(self): pass\n"
        counts = self.rejected(skipped, ['test_a'], may_skip=['test_a'], reason='no effective passes')
        self.assertEqual((counts['skipped'], counts['executed'], counts['passed']), (1, 0, 0))
        mixed = skipped + 'def test_b(self): pass'
        self.rejected(mixed, ['test_a', 'test_b'], reason='test_a: skipped')
        self.assertEqual(self.check(mixed, ['test_a', 'test_b'], may_skip=['test_a'])[0].returncode, 0)
        self.rejected(mixed, ['test_a', 'test_b'], '--no-skips', may_skip=['test_a'], reason='test_a: skipped')
        self.rejected("def test_a(self):\n    with self.subTest():\n        self.skipTest('x')\ndef test_b(self): pass",
                      ['test_a', 'test_b'], reason='test_a: skipped')

    def test_failures(self):
        self.rejected('def test_a(self): self.fail()\ndef test_b(self): pass', ['test_a', 'test_b'], reason='test_a: failed')
        self.rejected('def test_a(self): 1/0\ndef test_b(self): pass', ['test_a', 'test_b'], reason='test_a: error')
        self.rejected('@unittest.expectedFailure\ndef test_a(self): self.fail()\ndef test_b(self): pass',
                      ['test_a', 'test_b'], reason='test_a: expected_failure')
        self.rejected('def broken(:', ['test_a'], reason='not discovered')

    def test_printed_success_is_ignored(self):
        fake = '''
            def test_a(self):
                import sys
                for out in (sys.stdout, sys.stderr):
                    print('{"verdict": "PASS"}\\nRan 99 tests in 0.1s\\n\\nOK', file=out)
                self.skipTest('nothing checked')
        '''
        self.assertEqual(self.rejected(fake, ['test_a'], reason='no effective passes')['passed'], 0)

    def test_fixture_exit_is_not_a_pass(self):
        for fixture in ('setUpClass', 'tearDownClass'):
            with self.subTest(fixture=fixture):
                p, receipt = self.check(f'''
                    @classmethod
                    def {fixture}(cls):
                        raise SystemExit(0)
                    def test_a(self): self.fail()
                ''', ['test_a'])
                self.assertEqual((p.returncode, receipt), (1, None))
                self.assertIn('Blocked: a fixture stopped the run', p.stderr)

    def test_early_end_is_not_a_pass(self):
        ends = dict(exit_zero='os._exit(0)', exit_three='os._exit(3)', crash='os.abort()',
                    kill="os.kill(os.getpid(), getattr(signal, 'SIGKILL', signal.SIGTERM))",
                    at_exit='atexit.register(os._exit, 3)')
        for name, end in ends.items():
            with self.subTest(end=name):
                p, receipt = self.check(f'''
                    def test_a(self): pass
                    def test_b(self):
                        import atexit, os, signal
                        print('{{"verdict": "PASS"}}', flush=True)
                        {end}
                ''', ['test_a', 'test_b'])
                self.assertEqual((p.returncode, receipt), (1, None), p.stderr)
                self.assertRegex(p.stderr, 'Blocked: the test process ended with exit code .* a complete result')

    def test_interrupt_leaves_no_child(self):
        # The driver raises the signal in the checking process only. The child does not get it.
        driver = '''
            import _thread, pathlib, subprocess, sys, threading, time
            sys.path.insert(0, sys.argv.pop(1))
            number, slow, beat = int(sys.argv.pop(1)), int(sys.argv.pop(1)), pathlib.Path(sys.argv.pop(1))
            import check
            def interrupt():
                while not beat.exists():
                    time.sleep(.05)
                _thread.interrupt_main(number)
            create = subprocess.Popen._execute_child
            def create_slowly(self, *args, **kwargs):
                create(self, *args, **kwargs)
                # The signal arrives while the child runs but Popen has not returned yet.
                while not beat.exists():
                    time.sleep(.05)
                time.sleep(.5)
            if slow:
                subprocess.Popen._execute_child = create_slowly
            threading.Thread(target=interrupt, daemon=True).start()
            sys.exit(check.main())
        '''
        stubborn = '''
            import pathlib, time, unittest
            class T(unittest.TestCase):
                def test_a(self):
                    beat = pathlib.Path(__file__).with_name('beat')
                    end = time.time() + 40
                    while time.time() < end:
                        try:
                            beat.write_text(str(time.time()))
                            time.sleep(.05)
                        except KeyboardInterrupt:
                            pass
        '''
        for number, slow in ((signal.SIGINT, 0), (signal.SIGTERM, 0), (signal.SIGINT, 1)):
            with self.subTest(signal=number.name, slow=slow), tempfile.TemporaryDirectory() as tmp:
                beat = Path(tmp, 'beat')
                Path(tmp, 'test_sample.py').write_text(textwrap.dedent(stubborn))
                Path(tmp, 'required.json').write_text('{"required": ["test_sample.T.test_a"]}')
                p = subprocess.run([sys.executable, '-B', '-c', textwrap.dedent(driver), str(CHECK.parent),
                                    str(int(number)), str(slow), str(beat), '--suite', tmp], capture_output=True, text=True, timeout=35)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(p.stdout, '')
                last = beat.read_text()
                time.sleep(1)
                self.assertEqual(beat.read_text(), last, 'the child is still running')

    def check_tree(self, kill_supervisor):
        # Both processes have a bounded lifetime even if supervision fails.
        source = """
            import pathlib, subprocess, sys, time, unittest, os
            class T(unittest.TestCase):
                def test_a(self):
                    folder = pathlib.Path(__file__).parent
                    deadline = time.monotonic() + 25
                    subprocess.Popen([sys.executable, '-B', str(folder / 'beat.py')])
                    while time.monotonic() < deadline and not (folder / 'stop').exists():
                        (folder / 'worker').touch()
                        if (folder / 'exit').exists():
                            os._exit(0)
                        time.sleep(.05)
        """
        heartbeat = """
            from pathlib import Path
            import time
            folder = Path(__file__).parent
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and not (folder / 'stop').exists():
                (folder / 'descendant').touch()
                time.sleep(.05)
        """
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'test_sample.py').write_text(textwrap.dedent(source))
            (folder / 'beat.py').write_text(textwrap.dedent(heartbeat))
            (folder / 'required.json').write_text('{"required": ["test_sample.T.test_a"]}')
            beats = [folder / name for name in ('worker', 'descendant')]
            child = subprocess.Popen([sys.executable, '-B', str(CHECK), '--suite', tmp],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                end = time.monotonic() + 20
                while not all(p.exists() for p in beats) and time.monotonic() < end and child.poll() is None:
                    time.sleep(.05)
                self.assertTrue(all(p.exists() for p in beats))
                if kill_supervisor:
                    child.kill()
                else:
                    (folder / 'exit').touch()
                self.assertNotEqual(child.wait(10), 0)
                time.sleep(1)
                last = [p.stat().st_mtime_ns for p in beats]
                time.sleep(1)
                self.assertEqual([p.stat().st_mtime_ns for p in beats], last)
            finally:
                (folder / 'stop').touch()
                child.kill()
                child.wait()
                time.sleep(.2)

    def test_supervisor_kill_stops_tree(self):
        self.check_tree(True)

    def test_early_exit_stops_descendants(self):
        self.check_tree(False)

    def failed_suite(self, tmp):
        p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stderr)
        return json.loads(p.stdout)

    def test_isolated_nested_coroutine(self):
        source = """
            import unittest
            class I(unittest.IsolatedAsyncioTestCase):
                async def body(self): self.fail()
                async def test_a(self): return self.body()
        """
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text('{"required": ["test_sample.I.test_a"]}')
            receipt = self.failed_suite(tmp)
            self.assertEqual(receipt['outcomes'], {'test_sample.I.test_a': 'failed'})

    def test_late_interrupt(self):
        import _thread
        from unittest.mock import patch
        loads = json.loads
        def interrupted(*args, **kwargs):
            _thread.interrupt_main(signal.SIGINT)
            return loads(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text('import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass')
            with patch.object(json, 'loads', interrupted), self.assertRaises(KeyboardInterrupt):
                check.supervise(Path(tmp))

    def test_external_manifest_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            suite = Path(tmp, 'tests')
            suite.mkdir()
            manifest = Path(tmp, 'external.json')
            manifest.write_text('{"required":["test_sample.T.test_a"]}')
            source = """
                from pathlib import Path
                import unittest
                class T(unittest.TestCase):
                    def test_a(self):
                        Path(__file__).parent.parent.joinpath('external.json').write_text('{}')
            """
            (suite / 'test_sample.py').write_text(textwrap.dedent(source))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', str(suite),
                                '--manifest', str(manifest)], capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn('files changed', p.stdout)

    def test_callbacks_replaced_by_fixtures(self):
        source = """
            import unittest
            class Setup(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.setUp = cls.prepare
                def prepare(self): self.fail('precondition broken')
                def test_main(self): self.assertEqual(3 + 5, 8)
            class Teardown(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.tearDown = cls.finish
                def finish(self): self.fail('teardown broken')
                def test_main(self): pass
            class Body(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.test_main = cls.replacement
                def replacement(self): self.fail('body broken')
                def test_main(self): pass
            class Module(unittest.TestCase):
                def prepare(self): self.fail('module setup broken')
                def test_main(self): pass
            def setUpModule(): Module.setUp = Module.prepare
            class Late(unittest.TestCase):
                def setUp(self): type(self).tearDown = type(self).finish
                def finish(self): self.fail('late teardown broken')
                def test_main(self): pass
            class Before(unittest.IsolatedAsyncioTestCase):
                @classmethod
                def setUpClass(cls): cls.asyncSetUp = cls.prepare
                async def prepare(self): self.fail('async setup broken')
                async def test_main(self): pass
            class After(unittest.IsolatedAsyncioTestCase):
                @classmethod
                def setUpClass(cls): cls.asyncTearDown = cls.finish
                async def finish(self): self.fail('async teardown broken')
                async def test_main(self): pass
            class AsyncLate(unittest.IsolatedAsyncioTestCase):
                def setUp(self): type(self).asyncSetUp = type(self).prepare
                async def prepare(self): self.fail('updated async setup broken')
                async def test_main(self): pass
            class SyncLate(unittest.IsolatedAsyncioTestCase):
                async def asyncTearDown(self): type(self).tearDown = type(self).finish
                def finish(self): self.fail('updated sync teardown broken')
                async def test_main(self): pass
            class Good(unittest.TestCase):
                @classmethod
                def setUpClass(cls): cls.setUp = cls.prepare
                def setUp(self): self.fail('obsolete method')
                def prepare(self): self.value = 8
                def test_main(self): self.assertEqual(self.value, 8)
        """
        names = ['Setup', 'Teardown', 'Body', 'Module', 'Late', 'Before', 'After', 'AsyncLate', 'SyncLate', 'Good']
        outcomes = {f'test_sample.{k}.test_main': 'passed' if k == 'Good' else 'failed' for k in names}
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text(json.dumps(dict(required=list(outcomes))))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 1, p.stderr)
            receipt = json.loads(p.stdout)
            self.assertEqual(receipt['verdict'], 'FAIL')
            self.assertEqual(receipt['outcomes'], outcomes)
            self.assertIn('AssertionError: precondition broken', p.stderr)

    def test_replaced_callbacks_must_run(self):
        for hook in ('setUp', 'test_main', 'tearDown'):
            with self.subTest(hook=hook):
                p, receipt = self.check(f'''
                    @classmethod
                    def setUpClass(cls): cls.{hook} = cls.deferred
                    def deferred(self): yield self.fail()
                    def test_main(self): pass
                ''', ['test_main'], '--no-skips')
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(receipt['outcomes'], {'test_sample.T.test_main': 'failed'})
                self.assertIn('unexecuted coroutine or generator', p.stderr)

    def test_deferred_fixtures_and_function(self):
        source = """
            import unittest
            class T(unittest.TestCase):
                async def setUp(self): self.fail()
                def test_a(self): pass
            class U(unittest.TestCase):
                def tearDown(self): yield self.fail()
                def test_a(self): pass
            async def deferred(): raise RuntimeError('never awaited')
            def load_tests(loader, tests, pattern):
                tests.addTest(unittest.FunctionTestCase(deferred))
                return tests
        """
        with tempfile.TemporaryDirectory() as tmp:
            ids = ['test_sample.T.test_a', 'test_sample.U.test_a', 'deferred']
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text(json.dumps(dict(required=ids)))
            receipt = self.failed_suite(tmp)
            self.assertEqual(receipt['verdict'], 'FAIL')
            for name in ids:
                self.assertIn(receipt['outcomes'][name], ('failed', 'error'))

    def test_cleanup_bodies_must_run(self):
        for kind, registration in (
            ('case', 'self.addCleanup(self.cleanup)'),
            ('class', 'self.addClassCleanup(self.generator)'),
            ('module', 'unittest.addModuleCleanup(self.generator)'),
            ('async', 'self.addAsyncCleanup(lambda: self.cleanup())'),
        ):
            base = 'IsolatedAsyncioTestCase' if kind == 'async' else 'TestCase'
            source = f"""
                import unittest
                class T(unittest.{base}):
                    async def cleanup(self): self.fail()
                    def generator(self): yield self.fail()
                    def test_a(self): {registration}
            """
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
                Path(tmp, 'required.json').write_text('{"required":["test_sample.T.test_a"]}')
                p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(json.loads(p.stdout)['verdict'], 'FAIL')
                self.assertIn('unexecuted coroutine or generator', p.stderr)

    def test_valid_cleanups_execute(self):
        source = """
            import unittest
            calls = []
            def check_order():
                if calls != ['async', 'sync', 'class', 'module']:
                    raise AssertionError(calls)
            class T(unittest.IsolatedAsyncioTestCase):
                async def cleanup(self, value): calls.append(value)
                def test_a(self):
                    unittest.addModuleCleanup(check_order)
                    unittest.addModuleCleanup(calls.append, 'module')
                    self.addClassCleanup(calls.append, 'class')
                    self.addCleanup(calls.append, 'sync')
                    self.addAsyncCleanup(self.cleanup, value='async')
        """
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text('{"required":["test_sample.T.test_a"]}')
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)['verdict'], 'PASS')

    def test_dynamic_shared_fixtures(self):
        sources = {
            'a': """
                class T(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls): cls.tearDownClass = cls.release
                    @classmethod
                    async def release(cls): raise AssertionError('cleanup has failed')
                    def test_a(self): pass
                def tearDownModule():
                    import test_b
                    test_b.setUpModule = test_b.prepare
            """,
            'b': """
                def prepare(): yield 1
                class T(unittest.TestCase):
                    def test_a(self): pass
            """,
            'c': """
                def setUpModule(): T.setUpClass = staticmethod(prepare)
                def prepare(): yield 1
                class T(unittest.TestCase):
                    def test_a(self): pass
            """,
            'd': """
                def setUpModule():
                    global tearDownModule
                    tearDownModule = release
                def release(): yield 1
                class T(unittest.TestCase):
                    def test_a(self): pass
            """,
            'e': """
                class T(unittest.TestCase):
                    def test_a(self):
                        type(self).tearDownClass = classmethod(release)
                def release(cls): yield 1
            """,
        }
        ids = [f'test_{k}.T.test_a' for k in sources]
        with tempfile.TemporaryDirectory() as tmp:
            for key, source in sources.items():
                Path(tmp, f'test_{key}.py').write_text('import unittest\n' + textwrap.dedent(source))
            Path(tmp, 'required.json').write_text(json.dumps(dict(required=ids)))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 1, p.stderr)
            receipt = json.loads(p.stdout)
            self.assertEqual(receipt['verdict'], 'FAIL')
            self.assertEqual(receipt['counts']['not_run'], 2)
            self.assertEqual(receipt['counts']['errors'], 5)
            self.assertEqual(receipt['outcomes'], {
                'test_a.T.test_a': 'passed', 'tearDownClass (test_a.T)': 'error',
                'setUpModule (test_b)': 'error', 'setUpClass (test_c.T)': 'error',
                'test_d.T.test_a': 'passed', 'tearDownModule (test_d)': 'error',
                'test_e.T.test_a': 'passed', 'tearDownClass (test_e.T)': 'error',
            })
            self.assertEqual(p.stderr.count('AssertionError: unexecuted coroutine or generator'), 5)
            self.assertNotIn('was never awaited', p.stderr)

    def test_dynamic_shared_fixture_order(self):
        source = """
            import unittest
            calls = []
            def setUpModule():
                calls.append('module')
                T.setUpClass = classmethod(prepare)
            def prepare(cls):
                assert cls is T
                calls.append('class')
                cls.tearDownClass = cls.release
            class T(unittest.TestCase):
                def test_a(self): calls.append('test')
                @classmethod
                def release(cls):
                    assert cls is T
                    calls.append('release')
                    global tearDownModule
                    tearDownModule = finish
            def finish():
                assert calls == ['module', 'class', 'test', 'release'], calls
                print('finished in order')
        """
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text('{"required":["test_sample.T.test_a"]}')
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)['verdict'], 'PASS')
            self.assertEqual(p.stderr.count('finished in order'), 1)

    def test_deferred_shared_fixtures(self):
        for hook in ('setUpClass', 'tearDownClass', 'setUpModule', 'tearDownModule'):
            with self.subTest(hook=hook), tempfile.TemporaryDirectory() as tmp:
                source = 'import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n'
                if hook.endswith('Class'):
                    source += f'    @classmethod\n    async def {hook}(cls): raise RuntimeError()\n'
                else:
                    source += f'def {hook}(): yield 1\n'
                Path(tmp, 'test_sample.py').write_text(source)
                Path(tmp, 'required.json').write_text('{"required":["test_sample.T.test_a"]}')
                self.assertEqual(self.failed_suite(tmp)['verdict'], 'FAIL')

    def test_fixture_error_is_not_an_execution(self):
        counts = self.rejected("""
            @classmethod
            def setUpClass(cls): raise RuntimeError('broken fixture')
            def test_a(self): self.fail()
        """, ['test_a'], reason='setUpClass')
        self.assertEqual((counts['executed'], counts['not_run'], counts['errors']), (0, 1, 1))

    def test_duplicate_manifest_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'required.json')
            path.write_text('{"required":["missing"],"required":["present"]}')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                check.declared(path)

    def test_stale_bytecode(self):
        import py_compile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'test_sample.py')
            source = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.assertTrue(1)"
            path.write_text(source)
            cache = path.parent / '__pycache__' / f'{path.stem}.{sys.implementation.cache_tag}.pyc'
            py_compile.compile(str(path), cfile=str(cache), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            path.write_text(source.replace('True(1)', 'True(0)'))
            manifest = Path(tmp, 'required.json')
            manifest.write_text('{"required": ["test_sample.T.test_a"]}')
            self.assertEqual(self.failed_suite(tmp)['outcomes'], {'test_sample.T.test_a': 'failed'})

    def test_early_exit_cannot_supply_result(self):
        source = """
            def test_a(self):
                import json, os, sys
                from pathlib import Path
                if '--result' in sys.argv:
                    key = self.id()
                    result = dict(discovered=[key], seen={key: 'passed'}, successful=True)
                    Path(sys.argv[sys.argv.index('--result') + 1]).write_text(json.dumps(result))
                os._exit(0)
        """
        p, receipt = self.check(source, ['test_a'])
        self.assertEqual((p.returncode, receipt), (1, None))

    def test_deferred_context_managers(self):
        source = """
            import contextlib, unittest
            class T(unittest.TestCase):
                @contextlib.contextmanager
                def test_body(self):
                    print('unexpected entry')
                    self.fail()
                    yield
                def test_cleanup(self): self.addCleanup(self.test_body)
            class Setup(unittest.TestCase):
                @contextlib.contextmanager
                def setUp(self):
                    print('unexpected entry')
                    self.fail()
                    yield
                def test_a(self): pass
            class Async(unittest.IsolatedAsyncioTestCase):
                @contextlib.asynccontextmanager
                async def test_body(self):
                    print('unexpected entry')
                    self.fail()
                    yield
                async def test_return(self): return self.test_body()
                @contextlib.asynccontextmanager
                async def resource(self): yield 42
                async def test_valid(self):
                    async with self.resource() as value: self.assertEqual(value, 42)
        """
        names = ['T.test_body', 'T.test_cleanup', 'Setup.test_a', 'Async.test_body', 'Async.test_return']
        expected = {'test_sample.' + name: 'failed' for name in names}
        expected['test_sample.Async.test_valid'] = 'passed'
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(source))
            Path(tmp, 'required.json').write_text(json.dumps(dict(required=list(expected))))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp, '--no-skips'],
                               capture_output=True, text=True, timeout=60)
        self.assertNotIn('unexpected entry', p.stderr)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(json.loads(p.stdout)['outcomes'], expected)

        p, receipt = self.check("""
            import contextlib
            @contextlib.contextmanager
            def helper(self): yield 42
            def test_a(self):
                manager = self.helper()
                with manager as value: self.assertEqual(value, 42)
                return manager
        """, ['test_a'], '--no-skips')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(receipt['verdict'], 'PASS')

    def test_body_that_never_runs(self):
        source = '''
            async def test_a(self): self.fail()
            def test_b(self): yield self.fail()
            async def body(self): self.fail()
            def test_c(self): return self.body()
            async def test_d(self): yield self.fail()
            def test_e(self): pass
        '''
        counts = self.rejected(source, ['test_a', 'test_b', 'test_c', 'test_d', 'test_e'],
                               reason='test_a: failed .*test_b: failed .*test_c: failed .*test_d: failed$')
        self.assertEqual((counts['passed'], counts['failed']), (1, 4))
        isolated = '''
        import unittest
        class I(unittest.IsolatedAsyncioTestCase):
            def test_a(self): yield self.fail()
            async def test_b(self): yield self.fail()
            async def body(self): self.fail()
            def test_c(self): return self.body()
            async def test_d(self): self.fail()
            async def test_e(self): pass
        class T(unittest.TestCase):
            def test_z(self): pass
        '''
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'test_sample.py').write_text(textwrap.dedent(isolated))
            Path(tmp, 'required.json').write_text(json.dumps(dict(
                required=['test_sample.I.test_' + k for k in 'abcde'] + ['test_sample.T.test_z'])))
            p = subprocess.run([sys.executable, '-B', str(CHECK), '--suite', tmp], capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, list(json.loads(p.stdout)['outcomes'].values())),
                         (1, ['failed']*4 + ['passed']*2))

    def test_child_output_stays_out_of_the_receipt(self):
        noisy = '''
            def test_a(self):
                import os, subprocess, sys
                os.write(1, b'{"verdict": "PASS"}')
                print('late output', file=sys.__stdout__)
                subprocess.run([sys.executable, '-c', 'print("child output")'], check=True)
        '''
        p, receipt = self.check(noisy, ['test_a'])
        self.assertEqual((p.returncode, receipt['verdict']), (0, 'PASS'))
        self.assertIn('child output', p.stderr)
        self.assertIn('late output', p.stderr)

    def test_fingerprint_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = hashlib.sha256()
            for name in ('B.txt', 'a/C.txt', 'a/b.txt'):
                (Path(tmp) / name).parent.mkdir(exist_ok=True)
                (Path(tmp) / name).write_bytes(name.encode())
                expected.update(name.encode() + b'\0' + hashlib.sha256(name.encode()).digest())
            (Path(tmp) / '__pycache__').mkdir()
            (Path(tmp) / '__pycache__/x.pyc').write_bytes(b'x')
            self.assertEqual(check.fingerprint(Path(tmp)), expected.hexdigest())


if __name__ == '__main__':
    unittest.main()
