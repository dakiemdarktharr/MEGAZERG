"""Drive the real swarm.py command line in a separate process for every step.

The author and checker IDs are fixtures in one test process. They show that the
ledger binds evidence to a task, claim and digest. They do not show that an
independent reviewer was authenticated.
"""
import contextlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SWARM = Path(__file__).resolve().parents[1] / 'scripts/swarm.py'
SCHEMA = json.dumps({'fields': ['id', 'amount']})
ROWS = json.dumps([{'id': 1, 'amount': 40}, {'id': 2, 'amount': 60}])


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.proofs = 0
        self.checks = dict(schema='Fields are exactly id, amount', data='Two records with amounts 40 and 60',
                           join='Recount the records and recompute the sum')
        self.write('plan.json', json.dumps(dict(goal='Join a synthetic schema and data', workers=2, attempts=3, minutes=45,
            tasks={k: dict(output=k+'.json', needs=['schema', 'data'] if k == 'join' else [], check=check)
                   for k, check in self.checks.items()})))
        self.cli('init', 'plan.json')

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding='utf-8')

    def load(self, name):
        return json.loads((self.dir / name).read_text(encoding='utf-8'))

    def raw(self, *args):
        return subprocess.run([sys.executable, '-B', str(SWARM), '--run', 'e2e', *args], cwd=self.dir,
                              capture_output=True, text=True, timeout=60)

    def cli(self, *args):
        p = self.raw(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    @contextlib.contextmanager
    def unchanged(self):
        before = self.cli('status')
        yield
        self.assertEqual(self.cli('status'), before)

    def blocked(self, *args, reason):
        p = self.raw(*args)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn('Blocked: ', p.stderr)
        self.assertRegex(p.stderr, reason)
        self.assertEqual(p.stdout, '')

    def submit(self, task, text):
        token = self.cli('claim', task, 'author')['records'][task]['token']
        self.write(task + '.json', text)
        return token, self.cli('submit', task, token)['records'][task]['sha256']

    def proof(self, task, token, sha, changes=None):
        """Write a new proof from what this checker reads in the submitted file."""
        seen = self.load(task + '.json')
        if task == 'schema':
            good, observed = seen['fields'] == ['id', 'amount'], f"fields {seen['fields']}"
        elif task == 'data':
            good, observed = [r['amount'] for r in seen] == [40, 60], f'{len(seen)} records {seen}'
        else:
            rows = self.load('data.json')
            expected = dict(count=len(rows), sum=sum(r['amount'] for r in rows))
            good, observed = seen == expected, f'submitted {seen}, recomputed {expected}'
        self.proofs += 1
        name = f'proof-{self.proofs}.json'
        self.write(name, json.dumps(dict(task=task, token=token, sha256=sha, check=self.checks[task],
            checker='fixture-checker', method='Reopened the file and compared values', observed=observed,
            verdict='PASS' if good else 'FAIL') | (changes or {})))
        return name

    def complete(self, task, text):
        token, sha = self.submit(task, text)
        name = self.proof(task, token, sha)
        return token, sha, name, self.cli('verify', task, token, name)

    def join(self):
        rows = self.load('data.json')
        return json.dumps(dict(count=len(rows), sum=sum(r['amount'] for r in rows)))

    def test_selective_recovery(self):
        # 1. Verify the two inputs and their join.
        _, old_sha, old_proof, _ = self.complete('schema', SCHEMA)
        self.assertEqual(self.complete('data', ROWS)[3]['ready'], ['join'])
        first = self.complete('join', self.join())[3]
        self.assertTrue(first['accepted'])
        self.assertEqual(self.load('join.json'), {'count': 2, 'sum': 100})
        original = first['records']

        # 2. Change the schema output only. History says VERIFIED, the summary says stale.
        self.write('schema.json', json.dumps({'fields': ['id', 'amount', 'currency']}))
        stale = self.cli('status')
        self.assertFalse(stale['accepted'])
        self.assertEqual(stale['stale'], ['join', 'schema'])
        self.assertEqual(stale['ready'], [])
        self.assertEqual(stale['records'], original)
        self.assertEqual({r['status'] for r in stale['records'].values()}, {'VERIFIED'})
        self.assertEqual(stale['summary'],
                         dict(schema='STALE (VERIFIED)', join='STALE (VERIFIED)', data='VERIFIED'))

        # 3. Repair requeues the affected chain and leaves data untouched.
        repaired = self.cli('repair')
        self.assertFalse(repaired['accepted'])
        self.assertEqual(repaired['records'], dict(schema={'status': 'PENDING', 'attempts': 1}, data=original['data'],
                                                   join={'status': 'PENDING', 'attempts': 1}))
        self.assertEqual((repaired['stale'], repaired['ready']), ([], ['schema']))

        # 4. The same bytes under a new claim need new evidence.
        token, sha = self.submit('schema', SCHEMA)
        self.assertEqual(sha, old_sha)
        self.assertNotEqual(token, original['schema']['token'])
        with self.unchanged():
            self.blocked('verify', 'schema', token, old_proof, reason='wrong evidence')
            self.blocked('verify', 'schema', original['schema']['token'], old_proof, reason='wrong claim')
        ready = self.cli('verify', 'schema', token, self.proof('schema', token, sha))
        self.assertEqual(ready['ready'], ['join'])
        self.assertFalse(ready['accepted'])

        # 5. Recompute the join. Only the affected tasks used another attempt.
        final = self.complete('join', self.join())[3]
        self.assertTrue(final['accepted'])
        self.assertEqual({k: r['attempts'] for k, r in final['records'].items()}, dict(schema=2, join=2, data=1))
        self.assertEqual(final['records']['data'], original['data'])
        self.assertEqual(set(final['summary'].values()), {'VERIFIED'})
        self.assertTrue(self.cli('status')['accepted'])

    def test_bad_evidence_files(self):
        token, sha = self.submit('schema', SCHEMA)
        cases = ('', ' \n', 'All tests passed. Exit code 0.', '"PASS"', '0', 'null', '["PASS"]', '{}',
                 '{"exit_code": 0, "verdict": "PASS"}')
        with self.unchanged():
            self.blocked('verify', 'schema', token, 'absent.json', reason='absent.json')
            for text in cases:
                with self.subTest(evidence=text):
                    self.write('bad.json', text)
                    self.blocked('verify', 'schema', token, 'bad.json', reason='evidence|bad.json|Expecting value')
        self.assertEqual(self.cli('status')['summary']['schema'], 'VERIFYING')
        self.cli('verify', 'schema', token, self.proof('schema', token, sha))

    def test_bad_evidence_fields(self):
        token, sha = self.submit('schema', SCHEMA)
        binding, observations = 'wrong evidence', 'observations required'
        cases = ((dict(task='data'), binding), (dict(token='0'*24), binding), (dict(sha256='0'*64), binding),
                 (dict(check='another check'), binding), (dict(verdict='FAIL'), binding), (dict(verdict=True), binding),
                 (dict(checker='author'), 'separate checker'), (dict(checker='Author'), 'separate checker'), (dict(checker=''), 'separate checker'),
                 (dict(method=' '), observations), (dict(method=None), observations), (dict(observed=''), observations),
                 (dict(observed=' \n'), observations), (dict(observed=0), observations), (dict(observed=['id']), observations))
        with self.unchanged():
            for change, reason in cases:
                with self.subTest(change=change):
                    self.blocked('verify', 'schema', token, self.proof('schema', token, sha, change), reason=reason)

    def test_ambiguous_evidence(self):
        token, sha = self.submit('schema', SCHEMA)
        good = (self.dir / self.proof('schema', token, sha)).read_text(encoding='utf-8')
        with self.unchanged():
            for extra, reason in (('"verdict": "FAIL"', 'duplicate key: verdict'),
                                  ('"observed": "the amount field is missing"', 'duplicate key: observed'),
                                  ('"score": NaN', 'not JSON compliant'), ('"score": 1e999', 'not JSON compliant'),
                                  ('"deep": ' + '['*100000 + ']'*100000, 'nested too deeply')):
                with self.subTest(extra=extra[:40]):
                    self.write('mixed.json', '{' + extra + ', ' + good[1:])
                    self.blocked('verify', 'schema', token, 'mixed.json', reason=reason)
        self.write('good.json', good)
        self.cli('verify', 'schema', token, 'good.json')

    def test_numbers_can_be_observations(self):
        token, sha = self.submit('schema', SCHEMA)
        self.cli('verify', 'schema', token, self.proof('schema', token, sha, dict(observed='Returned status code 404')))
        sys.path.insert(0, str(SWARM.parent))
        import swarm
        for text in ('8', 'Total is 8', 'HTTP status 200', 'Error code 42', '42 rows, exit code 0'):
            with self.subTest(observed=text):
                self.assertTrue(swarm.specific(text))

    def test_success_prose_is_not_an_observation(self):
        token, sha = self.submit('schema', SCHEMA)
        cases = ('PASS', 'ok', 'exit 0', 'Checker exited with code 0.', 'All tests passed successfully!',
                 'LGTM', 'Everything looks good', '...', 'exit_code=0', 'returncode: 0', 'rc=0', 'Return code 0',
                 'All tests are passing', 'ALL_TESTS_PASSED', 'Ran successfully', 'Exit status 1',
                 'exit code 0x0', 'All unit tests passed', 'Process returned 1', 'Exit code 1 (failure)')
        with self.unchanged():
            for text in cases:
                with self.subTest(observed=text):
                    self.blocked('verify', 'schema', token, self.proof('schema', token, sha, dict(observed=text)),
                                 reason='state what was seen')


if __name__ == '__main__':
    unittest.main()
