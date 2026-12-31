"""Run the check entry point as a process against small synthetic suites."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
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
