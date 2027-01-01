import concurrent.futures
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import swarm
import trials


def link_directory(name, target):
    """Link a directory. Windows allows junctions without the symlink privilege."""
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(target), str(name))
    else:
        Path(name).symlink_to(target, target_is_directory=True)


def command(op, *args):
    return swarm.execute('demo', op, args)


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        self.plan = dict(goal='Kiểm tra hai bên và tích hợp', workers=2, attempts=2, minutes=45,
            tasks={k:dict(needs=[] if k!='join' else ['schema','data'], output=k+'.txt',
                          check='contains exactly '+k) for k in ('schema','data','join')})
        self.store()
        command('init','plan.json')

    def store(self):
        Path('plan.json').write_text(json.dumps(self.plan))

    def submit(self, k):
        t = command('claim', k, 'writer')['records'][k]['token']
        Path(k+'.txt').write_text(k)
        return t, command('submit', k, t)['records'][k]['sha256']

    def verify(self, k):
        t,h = self.submit(k)
        seen = Path(k+'.txt').read_text()
        report = dict(task=k,token=t,sha256=h,check='contains exactly '+k,checker='fixture',
                      verdict='PASS' if seen==k else 'FAIL',method='read text',observed=seen)
        Path(k+'.json').write_text(json.dumps(report))
        return command('verify', k,t,k+'.json')

    def test_full_and_stale(self):
        self.assertIn('Kiểm tra',command('status')['goal'])
        self.assertEqual(command('status')['ready'], ['schema','data'])
        self.verify('schema')
        self.assertEqual(self.verify('data')['ready'], ['join'])
        self.assertTrue(self.verify('join')['accepted'])
        Path('schema.txt').write_text('altered')
        self.assertFalse(command('status')['accepted'])
        self.assertEqual(command('repair')['ready'], ['schema'])
        Path('data.json').unlink()
        self.assertIn('data',command('status')['stale'])

    def test_recovery_and_failure(self):
        t,h = self.submit('schema')
        self.assertEqual(command('status')['records']['schema']['token'],t)
        Path('fail.json').write_text('{"verdict":"FAIL"}')
        with self.assertRaises(ValueError):
            command('verify','schema',t,'fail.json')
        command('fail','schema',t,'invalid')
        t2,_ = self.submit('schema')
        with self.assertRaises(ValueError):
            command('fail','schema',t,'wrong claim')
        self.assertEqual(command('fail','schema',t2,'limit')['records']['schema']['status'],'FAILED')
        with self.assertRaises(ValueError):
            command('claim','schema','third')

    def test_invalid_plan(self):
        for spec in [dict(output='../escape'),dict(output='/root'),dict(needs=['join']),
                     dict(output='DATA.txt'),dict(needs=['absent']),dict(check='')]:
            bad = json.loads(json.dumps(self.plan))
            bad['tasks']['schema'].update(spec)
            with self.assertRaises(ValueError):
                swarm.validate(bad)

    def test_preflight(self):
        result = swarm.execute('dry', 'validate', ['plan.json'])
        self.assertEqual(result['roots'], ['data', 'schema'])
        self.assertEqual(result['final'], 'join')
        self.assertFalse(Path('.swarm/dry.sqlite').exists())
        self.plan['tasks']['join']['needs'] = ['data']
        self.store()
        with self.assertRaisesRegex(ValueError, 'final task'):
            command('validate', 'plan.json')
        Path('plan.json').write_text('{"tasks":{}, "tasks":{}}')
        with self.assertRaisesRegex(ValueError, 'duplicate key'):
            command('validate', 'plan.json')
        for text, reason in (('{"goal": NaN}', 'not JSON compliant'), ('['*100000, 'nested too deeply')):
            Path('plan.json').write_text(text)
            with self.assertRaisesRegex(ValueError, reason):
                command('validate', 'plan.json')

    def test_rejected_init_leaves_no_run(self):
        Path('bad.json').write_text('{}')
        for plan in ('bad.json', 'absent.json'):
            with self.assertRaises((ValueError, OSError)):
                swarm.execute('other', 'init', [plan])
            self.assertFalse(Path('.swarm/other.sqlite').exists())
        with self.assertRaisesRegex(ValueError, 'existing run'):
            command('init', 'plan.json')

    def test_interrupted_init(self):
        Path('.swarm/empty.sqlite').touch()
        with contextlib.closing(sqlite3.connect('.swarm/table.sqlite')) as db, db:
            db.execute('CREATE TABLE events(t REAL, action TEXT, snapshot TEXT)')
        for run in ('empty', 'table', 'absent'):
            for op in (['status'], ['packet', 'schema', 'x'], ['claim', 'schema', 'x'], ['cancel']):
                with self.subTest(run=run, op=op[0]), self.assertRaisesRegex(ValueError, 'no such run'):
                    swarm.execute(run, op[0], op[1:])
            self.assertEqual(swarm.execute(run, 'init', ['plan.json'])['ready'], ['schema', 'data'])

    def test_runs_can_start_together(self):
        # The other process creates .swarm/.gitignore just after this one looked for it.
        with patch('swarm.Path.exists', return_value=False):
            swarm.execute('second', 'init', ['plan.json'])
        self.assertEqual(Path('.swarm/.gitignore').read_text(), '*\n')

    def test_unknown_task(self):
        for op in (['claim', 'absent', 'writer'], ['packet', 'absent', 'x'], ['fail', 'absent', 'x', 'reason']):
            with self.subTest(op=op[0]), self.assertRaisesRegex(ValueError, 'unknown task: absent'):
                command(*op)

    def test_handoff(self):
        self.verify('schema')
        self.verify('data')
        t = command('claim', 'join', 'writer')['records']['join']['token']
        packet = command('packet', 'join', t)
        self.assertEqual(packet['inputs']['data']['sha256'], swarm.digest('data.txt'))
        self.assertEqual(packet['spec'], self.plan['tasks']['join'])
        self.assertNotIn(t, json.dumps(packet))
        with self.assertRaises(ValueError):
            command('packet', 'join', 'wrong')
        Path('join.txt').write_text('join')
        command('submit', 'join', t)
        self.assertEqual(command('packet', 'join', t)['sha256'], swarm.digest('join.txt'))
        Path('data.txt').write_text('changed')
        with self.assertRaises(ValueError):
            command('packet', 'join', t)
        with self.assertRaises(ValueError):
            command('repair')
        command('fail', 'join', t, 'source changed')
        self.assertEqual(command('repair')['ready'], ['data'])

    def test_retry_budget(self):
        t, _ = self.submit('schema')
        command('fail', 'schema', t, 'incorrect')
        self.plan['attempts'] = 1
        self.store()
        with self.assertRaises(ValueError):
            command('steer', 'plan.json')
        record = command('claim', 'schema', 'writer')['records']['schema']
        self.assertNotIn('sha256', record)
        self.assertEqual(record['attempts'], 2)

    def test_symlink(self):
        try:
            Path('link').symlink_to(Path.cwd().parent, target_is_directory=True)
        except OSError:
            self.skipTest('symlink creation unavailable')
        with self.assertRaises(ValueError):
            swarm.local('link/away')

    def test_workspace_alias(self):
        # Windows can report the working directory as a short 8.3 path or a junction.
        Path('sub').mkdir()
        with patch('swarm.Path.cwd', return_value=Path.cwd()/'sub'/'..'):
            self.assertEqual(swarm.local('plan.json'), Path('plan.json'))
            with self.assertRaises(ValueError):
                swarm.local('../plan.json')

    def test_redirected_output_does_not_block_the_run(self):
        self.plan['tasks']['schema']['output'] = 'out/schema.txt'
        self.store()
        command('steer', 'plan.json')
        Path('out').mkdir()
        token = command('claim', 'schema', 'writer')['records']['schema']['token']
        Path('out/schema.txt').write_text('schema')
        command('submit', 'schema', token)
        Path('out').rename('kept')
        with tempfile.TemporaryDirectory() as outside:
            Path(outside, 'schema.txt').write_text('schema')
            link_directory('out', outside)
            try:
                # The same bytes outside the workspace are not the submitted file.
                self.assertEqual(command('status')['stale'], ['join', 'schema'])
                with self.assertRaises(ValueError):
                    command('packet', 'schema', token)
                command('fail', 'schema', token, 'output redirected')
                self.assertEqual(command('claim', 'data', 'writer')['records']['data']['status'], 'RUNNING')
                self.assertEqual(command('cancel')['mode'], 'cancelled')
            finally:
                os.rmdir('out') if os.name == 'nt' else os.unlink('out')

    def test_reading_does_not_wait_for_a_writer(self):
        token = command('claim', 'schema', 'writer')['records']['schema']['token']
        writer = sqlite3.connect('.swarm/demo.sqlite')
        self.addCleanup(writer.close)
        writer.execute('BEGIN IMMEDIATE')
        self.assertEqual(command('status')['summary']['schema'], 'RUNNING')
        self.assertEqual(command('packet', 'schema', token)['status'], 'RUNNING')

    def test_each_file_is_hashed_once_per_command(self):
        self.verify('schema')
        self.verify('data')
        with patch('swarm.digest', side_effect=swarm.digest) as digest:
            token = command('claim', 'join', 'writer')['records']['join']['token']
            self.assertEqual(sorted(c.args[0] for c in digest.call_args_list),
                             ['data.json', 'data.txt', 'schema.json', 'schema.txt'])
            Path('schema.txt').write_text('altered between commands')
            self.assertEqual(command('status')['stale'], ['join', 'schema'])
            with self.assertRaises(ValueError):
                command('packet', 'join', token)

    def test_order(self):
        tasks = {k: dict(needs=list(needs)) for k, needs in dict(z='', d='bz', c='a', b='a', a='', e='dc').items()}
        self.assertEqual(swarm.ordered(tasks), ['a', 'z', 'b', 'c', 'd', 'e'])
        chain = {f't{i:04}': dict(output=f'{i}.txt', check='c', needs=[f't{i-1:04}'] if i else []) for i in range(3000)}
        self.assertEqual(swarm.ordered(dict(reversed(chain.items()))), list(chain))
        tasks['a']['needs'] = ['e']
        with self.assertRaisesRegex(ValueError, 'cycle'):
            swarm.ordered(tasks)

    def test_overlapping_outputs(self):
        for first, second, overlap in [('a', 'a/b', True), ('a/b', 'a', True), ('a/b/c', 'A', True), ('a/b', 'a/B', True),
                                       ('a/b', 'a/bc', False), ('a.b', 'a/b', False), ('a', 'b/a', False)]:
            with self.subTest(first=first, second=second):
                self.plan['tasks']['schema']['output'] = first
                self.plan['tasks']['data']['output'] = second
                if overlap:
                    with self.assertRaisesRegex(ValueError, 'overlapping'):
                        swarm.validate(self.plan)
                else:
                    swarm.validate(self.plan)

    def test_link_loop_is_stale(self):
        self.plan['tasks']['schema']['output'] = 'out/schema.txt'
        self.store()
        command('steer', 'plan.json')
        Path('out').mkdir()
        token = command('claim', 'schema', 'writer')['records']['schema']['token']
        Path('out/schema.txt').write_text('schema')
        command('submit', 'schema', token)
        Path('out').rename('kept')
        here = Path.cwd().resolve()
        # A junction can only be made to a directory that exists.
        Path('other').mkdir()
        link_directory('out', here / 'other')
        Path('other').rmdir()
        link_directory('other', here / 'out')
        try:
            self.assertEqual(command('status')['stale'], ['join', 'schema'])
            with self.assertRaises(ValueError):
                command('validate', 'plan.json')
            self.assertEqual(command('cancel')['mode'], 'cancelled')
        finally:
            for name in ('out', 'other'):
                os.rmdir(name) if os.name == 'nt' else os.unlink(name)

    def test_unreadable_file_is_not_repaired(self):
        self.verify('schema')
        self.verify('data')
        before = command('status')['records']
        read = swarm.digest
        def locked(name):
            if name == 'schema.txt':
                raise PermissionError(13, 'Permission denied')
            return read(name)
        with patch('swarm.digest', side_effect=locked):
            self.assertEqual(command('status')['stale'], ['join', 'schema'])
            with self.assertRaisesRegex(ValueError, 'cannot read schema.txt'):
                command('repair')
        after = command('status')
        self.assertEqual((after['records'], after['stale'], after['ready']), (before, [], ['join']))

    def test_history_is_compact_and_complete(self):
        def stored():
            with contextlib.closing(sqlite3.connect('.swarm/demo.sqlite')) as db:
                return [json.loads(text) for text, in db.execute('SELECT snapshot FROM events ORDER BY rowid')]
        states = stored()
        def run(op, *args):
            command(op, *args)
            states.append(stored()[-1])
        def finish(k):
            run('claim', k, 'writer')
            token = states[-1]['records'][k]['token']
            Path(k+'.txt').write_text(k)
            run('submit', k, token)
            report = dict(task=k, token=token, sha256=swarm.digest(k+'.txt'), check='contains exactly '+k,
                          checker='other', method='read', observed=k, verdict='PASS')
            Path(k+'.json').write_text(json.dumps(report))
            run('verify', k, token, k+'.json')
        finish('schema')
        run('pause')
        self.plan['tasks']['data']['output'] = 'new.txt'
        self.store()
        run('steer', 'plan.json')
        run('resume')
        Path('schema.txt').write_text('altered')
        run('repair')
        finish('schema')
        rows = stored()
        self.assertEqual(len(rows), len(states))
        # Only the last state and the one that steer replaced are complete.
        self.assertEqual([i for i, row in enumerate(rows) if 'plan' in row], [4, len(rows)-1])
        current = None
        for row, expected in zip(reversed(rows), reversed(states)):
            if 'undo' in row:
                current = dict(current, mode=row['undo']['mode'], records=current['records'] | row['undo']['records'])
            else:
                current = row
            self.assertEqual(current, expected)

    def test_older_ledger(self):
        # Earlier versions stored the full state in every row.
        full = json.dumps(command('status')['records'])
        with contextlib.closing(sqlite3.connect('.swarm/demo.sqlite')) as db, db:
            text, = db.execute('SELECT snapshot FROM events').fetchone()
            db.executemany('INSERT INTO events VALUES (0, ?, ?)', [('pause', text), ('resume', text)])
        self.assertEqual(json.dumps(command('status')['records']), full)
        self.assertEqual(self.verify('schema')['summary']['schema'], 'VERIFIED')
        with contextlib.closing(sqlite3.connect('.swarm/demo.sqlite')) as db:
            rows = [text for text, in db.execute('SELECT snapshot FROM events ORDER BY rowid')]
        self.assertEqual(rows[:2], [text, text])

    def test_steering_compares_json_values(self):
        for first, second in ((0, False), (1, True), (1, 1.0)):
            with self.subTest(first=first, second=second):
                self.plan['tasks']['schema']['strict'] = first
                self.store()
                command('steer', 'plan.json')
                self.verify('schema')
                command('steer', 'plan.json')
                self.assertEqual(command('status')['summary']['schema'], 'VERIFIED')
                self.plan['tasks']['schema']['strict'] = second
                self.store()
                self.assertEqual(command('steer', 'plan.json')['summary']['schema'], 'PENDING')

    def test_one_file_cannot_have_two_paths(self):
        for name in ('data.txt.', 'data.txt ', 'data.txt. .', '.swarm./demo.sqlite', 'out /schema.txt'):
            with self.subTest(output=name):
                self.plan['tasks']['schema']['output'] = name
                with self.assertRaisesRegex(ValueError, 'dot or space'):
                    swarm.validate(self.plan)
        Path('real').mkdir()
        link_directory('link', Path('real').resolve())
        try:
            self.plan['tasks']['schema']['output'] = 'link/data.txt'
            with self.assertRaisesRegex(ValueError, 'symlink|aliased path'):
                swarm.validate(self.plan)
        finally:
            os.rmdir('link') if os.name == 'nt' else os.unlink('link')
        for name in ('.hidden/a.b.txt', 'REAL/Data.txt', './real//x'):
            with self.subTest(output=name):
                self.plan['tasks']['schema']['output'] = name
                swarm.validate(self.plan)

    def test_steering(self):
        self.verify('data')
        self.verify('schema')
        self.verify('join')
        self.plan['tasks']['data']['check'] = 'new rule'
        self.store()
        v = command('steer','plan.json')
        self.assertEqual(v['version'],2)
        self.assertEqual(v['ready'],['data'])
        self.assertEqual(v['records']['schema']['status'],'VERIFIED')

    def test_control(self):
        self.assertEqual(command('pause')['ready'],[])
        with self.assertRaises(ValueError):
            command('claim','schema','worker')
        command('resume')
        self.submit('data')
        self.assertEqual(command('cancel')['records']['data']['status'],'VERIFYING')
        with self.assertRaises(ValueError):
            command('resume')

    def test_deadline(self):
        future = command('status')['deadline'] + 1
        with patch('swarm.time.time', return_value=future):
            self.assertEqual(command('status')['mode'], 'expired')
            with self.assertRaises(ValueError):
                command('claim', 'schema', 'late')

    def test_template(self):
        sample = Path(__file__).resolve().parents[1] / 'references/example.json'
        order = swarm.validate(json.loads(sample.read_text(encoding='utf8')))
        self.assertEqual(order[-2:], ['build', 'accept'])

    def test_evidence_cannot_cross_attempts(self):
        token, sha = self.submit('schema')
        record = dict(task='schema', token=token, sha256=sha, check='contains exactly schema',
                      checker='other', method='read', observed='schema', verdict='PASS')
        command('fail', 'schema', token, 'incomplete inspection')
        new_token, _ = self.submit('schema')
        Path('old.json').write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            command('verify', 'schema', new_token, 'old.json')

    def test_concurrent_claim(self):
        def attempt(i):
            try:
                command('claim','schema','worker'+str(i))
                return 1
            except ValueError:
                return 0
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(attempt,[1,2])),1)

    def test_lane(self):
        for spec in self.plan['tasks'].values():
            spec['lane'] = 'preview'
        self.store()
        command('steer','plan.json')
        self.assertEqual(command('claim','data','datawriter')['ready'],[])

    def test_hardlink_alias(self):
        self.verify('schema')
        Path('data.txt').hardlink_to('schema.txt')
        with self.assertRaisesRegex(ValueError, 'hard link'):
            command('validate', 'plan.json')
        self.assertEqual(command('status')['stale'], ['join', 'schema'])
        token = command('claim', 'data', 'writer')['records']['data']['token']
        with self.assertRaisesRegex(ValueError, 'hard link'):
            command('submit', 'data', token)

    def test_plan_is_not_an_output(self):
        self.plan['tasks']['schema']['output'] = './plan.json'
        self.store()
        for op in ('validate', 'init', 'steer'):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, 'overlap'):
                swarm.execute('demo' if op == 'steer' else 'other', op, ['plan.json'])
        self.assertFalse(Path('.swarm/other.sqlite').exists())

    def test_verified_bytes_match_proof(self):
        token, sha = self.submit('schema')
        report = dict(task='schema', token=token, sha256=sha, check='contains exactly schema',
                      checker='other', method='read', observed='schema', verdict='PASS')
        proof = Path('proof.json')
        failure = json.dumps(dict(report, verdict='FAIL'))
        proof.write_text(failure)
        digest, parse = swarm.digest, swarm.parse

        def after_hash(name):
            value = digest(name)
            if name == proof.name:
                proof.write_text(json.dumps(report))
            return value

        def after_read(text):
            proof.write_text(failure)
            return parse(text)

        with patch('swarm.digest', after_hash), patch('swarm.parse', after_read):
            with self.assertRaises(ValueError):
                command('verify', 'schema', token, proof.name)
        self.assertEqual(command('status')['summary']['schema'], 'VERIFYING')

    def test_exit_status_only(self):
        for text in ('Command returned non-zero exit status 1.', 'Return status: 2', 'Exited with nonzero code 3'):
            with self.subTest(text=text):
                self.assertFalse(swarm.specific(text))
        self.assertTrue(swarm.specific('Returned status code 404'))

    def test_proof_overlaps_output(self):
        t, h = self.submit('schema')
        record = dict(task='schema', token=t, sha256=h, check='contains exactly schema',
                      checker='other', method='read', observed='schema', verdict='PASS')
        Path('data.txt').write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            command('verify', 'schema', t, './data.txt')
        self.assertEqual(command('status')['summary']['schema'], 'VERIFYING')

    def test_steer_overlaps_proof(self):
        before = self.verify('schema')
        self.plan['tasks']['data']['output'] = './schema.json'
        self.store()
        with self.assertRaisesRegex(ValueError, 'overlap'):
            command('steer', 'plan.json')
        self.assertEqual(command('status'), before)

    def test_resume_preserves_candidate_types(self):
        pairs = [({1: 'a'}, {'1': 'a'}), ((1,), [1]), ({'k': [()]}, {'k': [[]]}),
                 ({'1': 'a'}, {1: 'a'}), ([1], (1,))]
        for i, (first, changed) in enumerate(pairs):
            with self.subTest(first=first):
                log = f'typed-{i}'
                calls = []
                def measure(candidate):
                    calls.append(candidate)
                    return 85, True
                for _ in range(2):
                    self.assertEqual(trials.run(log, 100, [first], measure), (first, 85))
                with self.assertRaisesRegex(ValueError, 'changed'):
                    trials.run(log, 100, [changed], measure)
                self.assertEqual(calls, [first])

    def test_trials_reject_shared_mutable_values(self):
        item, parts = {}, []
        pair = (item,)
        for i, candidate in enumerate(([item, item], [parts, parts], (pair, pair),
                                       {'a': [item], 'b': (item,)}, {'a': parts, 'b': {'nested': parts}})):
            with self.subTest(i=i):
                calls = []
                def measure(c):
                    calls.append(c)
                    return 80, True
                path = Path(f'alias{i}')
                with self.assertRaisesRegex(ValueError, 'shared'):
                    trials.run(path, 100, ['first', candidate], measure)
                self.assertEqual(calls, [])
                self.assertFalse(path.exists())
                trials.run(path, 100, [json.loads(json.dumps(candidate))], measure)
                calls.clear()
                original = path.read_bytes()
                with self.assertRaisesRegex(ValueError, 'shared'):
                    trials.run(path, 100, [candidate], measure)
                self.assertEqual(calls, [])
                self.assertEqual(path.read_bytes(), original)

    def test_trials_independent_copies(self):
        seen = []
        def measure(c):
            c[0]['count'] = 1
            seen.append(c[1].copy())
            return (80 if c[1].get('count') else 120), True
        with self.assertRaisesRegex(ValueError, 'shared'):
            trials.run('cached', 100, [[{}] * 2], measure)
        candidate = [{}, {}]
        for _ in range(2):
            self.assertEqual(trials.run('cached', 100, [candidate, candidate], measure), ('baseline', 100))
        self.assertEqual(seen, [{}, {}])
        self.assertEqual(candidate, [{}, {}])
        immutable = ('a', 1, None)
        self.assertEqual(trials.run('tuple', 100, [[immutable] * 2], lambda c: (80, True)),
                         ([immutable, immutable], 80))

    def test_trials_require_lossless_strings(self):
        # An input assembled one UTF-16 code unit at a time differs from the
        # scalar character even though the default JSON encoder writes the same bytes.
        scalar = '\U0001f603'
        raw = scalar.encode('utf-16-le')
        units = ''.join(chr(int.from_bytes(raw[i:i+2], 'little')) for i in range(0, len(raw), 2))
        self.assertNotEqual(units, scalar)
        self.assertEqual(json.dumps(units), json.dumps(scalar))
        for i, make in enumerate((lambda s: s, lambda s: {'v': [(s,)]}, lambda s: {s: 1})):
            with self.subTest(i=i):
                path = Path(f'unicode{i}')
                calls = []
                def measure(c):
                    calls.append(c)
                    return (80, True) if c == make(units) else (120, False)
                with self.assertRaisesRegex(ValueError, 'string'):
                    trials.run(path, 100, [make(units)], measure)
                self.assertFalse(path.exists())
                self.assertEqual(calls, [])
                for _ in range(2):
                    self.assertEqual(trials.run(path, 100, [make(scalar)], measure), ('baseline', 100))
                original = path.read_bytes()
                with self.assertRaisesRegex(ValueError, 'string'):
                    trials.run(path, 100, [make(units)], measure)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(calls, [make(scalar)])

    def test_trials_reject_lossy_candidate_types(self):
        from collections import OrderedDict, namedtuple
        from enum import IntEnum
        class Quality(IntEnum):
            LOW = 1
        class Label(str): pass
        class Rate(float): pass
        class Points(list): pass
        Pair = namedtuple('Pair', 'a b')
        for i, value in enumerate((Quality.LOW, OrderedDict(a=1), Label('a'), Rate(1.5),
                                   Points([1]), Pair(1, 2), {Quality.LOW: 'v'},
                                   {Label('k'): 1}, {'nested': [(Rate(1.5),)]})):
            with self.subTest(i=i):
                path = Path(f'lossy{i}')
                calls = []
                def measure(c):
                    calls.append(c)
                    return (80, True) if type(c) is Quality else (120, True)
                with self.assertRaisesRegex(TypeError, 'candidate'):
                    trials.run(path, 100, ['before', value], measure)
                self.assertEqual(calls, [])
                self.assertFalse(path.exists())
                trials.run(path, 100, [json.loads(json.dumps(value))], measure)
                original = path.read_bytes()
                calls.clear()
                with self.assertRaisesRegex(TypeError, 'candidate'):
                    trials.run(path, 100, [value], measure)
                self.assertEqual(calls, [])
                self.assertEqual(path.read_bytes(), original)

    def test_observation_separators_preserve_status(self):
        for i, observed in enumerate(('exit code 0, status 404', 'status 404, exit code 0')):
            with self.subTest(observed=observed):
                def run(op, *args):
                    return swarm.execute(f'read{i}', op, args)
                self.plan['tasks'] = dict(read=dict(output='result', needs=[], check='status 404'))
                self.store()
                run('init', 'plan.json')
                token = run('claim', 'read', 'writer')['records']['read']['token']
                Path('result').write_text('status 404')
                sha = run('submit', 'read', token)['records']['read']['sha256']
                proof = dict(task='read', token=token, sha256=sha, check='status 404',
                             checker='other', method='read HTTP status', observed=observed, verdict='PASS')
                path = Path(f'status{i}.json')
                path.write_text(json.dumps(proof))
                self.assertTrue(run('verify', 'read', token, path.name)['accepted'])
        for sep in (', ', '; ', '\n', ' | ', '. '):
            for value in ('code 42', 'status 404', 'status 0x194'):
                for a, b in (('exit code 0', value), (value, 'exit code 0')):
                    with self.subTest(text=a+sep+b):
                        self.assertTrue(swarm.specific(a+sep+b))
            for msg in ('exit code 0', 'rc=2', 'Process finished with status 1',
                        'Process completed with code 1', 'Command completed with status 1'):
                with self.subTest(msg=msg, sep=sep):
                    self.assertFalse(swarm.specific('exit code 1' + sep + msg))

        for msg in ('exit code\n1', 'Process finished with exit\ncode 1',
                    'Process finished with code 1\n(0xFFFFFFFF)', 'exit code 1, (code 1)'):
            with self.subTest(msg=msg):
                self.assertFalse(swarm.specific(msg))

    def test_untyped_legacy_candidate(self):
        header = dict(baseline=100, budget=4, improvement=.05)
        for value in ([1], {'1': 'a'}):
            row = dict(candidate=value, decision='KEEP', value=85)
            Path('old').write_text(json.dumps(header) + '\n' + json.dumps(row))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'ambiguous'):
                trials.run('old', 100, [value], self.fail)
        row['candidate'] = 'A'
        Path('old').write_text(json.dumps(header) + '\n' + json.dumps(row))
        self.assertEqual(trials.run('old', 100, ['A'], self.fail), ('A', 85))

    def test_change_during_verification(self):
        self.verify('schema')
        self.verify('data')
        token, sha = self.submit('join')
        proof = dict(task='join', token=token, sha256=sha, check='contains exactly join',
                     checker='other', method='read', observed='join', verdict='PASS')
        Path('join.json').write_text(json.dumps(proof))
        parse = swarm.parse
        for name in ('join.txt', 'schema.txt', 'data.json'):
            with self.subTest(name=name):
                path = Path(name)
                original = path.read_bytes()
                def rewrite(text):
                    path.write_text('changed during proof review')
                    return parse(text)
                try:
                    with patch('swarm.parse', rewrite), self.assertRaisesRegex(ValueError, 'stale'):
                        command('verify', 'join', token, 'join.json')
                    self.assertEqual(command('status')['records']['join']['status'], 'VERIFYING')
                finally:
                    path.write_bytes(original)
        self.assertTrue(command('verify', 'join', token, 'join.json')['accepted'])

    def test_output_names_before_and_after_mkdir(self):
        original = command('status')
        for exists in (False, True):
            if exists:
                Path('fresh/raw').mkdir(parents=True)
            self.plan['tasks']['schema']['output'] = 'fresh/raw/sales?.csv'
            self.store()
            run = f'export{int(exists)}'
            if os.name == 'nt':
                for op in ('validate', 'init', 'steer'):
                    with self.subTest(exists=exists, op=op), self.assertRaisesRegex(ValueError, 'Windows output'):
                        swarm.execute('demo' if op == 'steer' else run, op, ['plan.json'])
                with self.subTest(exists=exists):
                    self.assertFalse(Path(f'.swarm/{run}.sqlite').exists())
                    self.assertEqual(command('status'), original)
            else:
                command('validate', 'plan.json')
                self.assertIn('schema', swarm.execute(run, 'init', ['plan.json'])['ready'])
                if exists:
                    Path('fresh/raw/sales?.csv').write_text('sample')
            self.plan['tasks']['schema']['output'] = 'fresh/raw/sales-2027.csv'
            self.store()
            command('validate', 'plan.json')
        self.assertEqual(command('steer', 'plan.json')['ready'], ['schema', 'data'])

    def test_output_character_groups(self):
        for char in '<>"|?*' + ''.join(chr(i) for i in range(1, 32)):
            for output in (f'fresh/raw/sales{char}.csv', f'fresh/r{char}w/data.csv'):
                with self.subTest(output=output):
                    self.plan['tasks']['schema']['output'] = output
                    if os.name == 'nt':
                        with self.assertRaisesRegex(ValueError, 'Windows output'):
                            swarm.validate(self.plan)
                    else:
                        swarm.validate(self.plan)
        for name in ('file[1].csv', 'a+b & c.txt', 'report#2.csv', 'COM10.csv', 'NUL-data', 'lpt0.txt'):
            self.plan['tasks']['schema']['output'] = 'fresh/raw/' + name
            swarm.validate(self.plan)

    def test_output_device_aliases(self):
        for output in ('fresh/raw/NuL', 'fresh/raw/NUL/data.csv', 'fresh/raw/AUX.txt', 'fresh/raw/NUL.csv'):
            with self.subTest(output=output):
                self.plan['tasks']['schema']['output'] = output
                # Windows versions differ on which path components refer to DOS devices.
                path = Path(output)
                if os.name == 'nt' and any(os.path.abspath(p).startswith('\\\\.\\') for p in (path, *path.parents)):
                    with self.assertRaisesRegex(ValueError, 'Windows output'):
                        swarm.validate(self.plan)
                else:
                    swarm.validate(self.plan)

    def test_unc_uses_existing_path_rules(self):
        # No connection to a share. The local device and character checks must not run.
        self.assertEqual(swarm.workspace_base(Path(r'\\server\share\project')), Path())
        with patch('swarm.os.path.abspath', side_effect=AssertionError('local resolution')):
            for name in ('fresh/raw/NUL', 'fresh/raw/sales?.csv'):
                swarm.check_windows_output(Path(name), r'\\server\share')

    def deep_folder(self):
        # Create the fixture independently of the ledger and of Windows' long-path policy.
        root = Path.cwd()
        if os.name == 'nt' and not root.drive.startswith('\\\\'):
            root = Path('\\\\?\\' + str(root))
        folder = Path('staged-reports/' * 20)
        (root / folder).mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root / folder.parts[0])
        return folder, root / folder

    def test_long_artifact_and_proof(self):
        folder, disk = self.deep_folder()
        output = (folder / 'report.txt').as_posix()
        proof = (folder / 'proof.json').as_posix()
        self.plan['tasks'] = dict(report=dict(output=output, needs=[], check='one byte'))
        self.store()
        def run(op, *args):
            return swarm.execute('deep', op, args)
        run('validate', 'plan.json')
        run('init', 'plan.json')
        token = run('claim', 'report', 'writer')['records']['report']['token']
        self.assertEqual(run('packet', 'report', token)['spec']['output'], output)
        (disk / 'report.txt').write_bytes(b'1')
        sha = run('submit', 'report', token)['records']['report']['sha256']
        self.assertEqual(sha, hashlib.sha256(b'1').hexdigest())
        data = dict(task='report', token=token, sha256=sha, check='one byte',
                    checker='other', method='read', observed='1 byte', verdict='PASS')
        (disk / 'proof.json').write_text(json.dumps(data))
        self.assertTrue(run('verify', 'report', token, proof)['accepted'])
        (disk / 'proof.json').write_text('changed')
        self.assertEqual(run('status')['stale'], ['report'])
        self.assertEqual(run('repair')['ready'], ['report'])

    def test_long_plan_and_output_checks(self):
        folder, disk = self.deep_folder()
        (disk / 'plan.json').write_bytes(Path('plan.json').read_bytes())
        with self.subTest('read plan'):
            command('validate', (folder / 'plan.json').as_posix())
        (disk / 'copy.json').hardlink_to('plan.json')
        for name, reason in [('copy.json', 'hard link'), ('plan.json/file', 'parent'), ('', 'regular file')]:
            self.plan['tasks']['schema']['output'] = (folder / name).as_posix()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, reason):
                swarm.validate(self.plan)
        link_directory('alias', Path.cwd() / folder.parts[0])
        try:
            name = (Path('alias', *folder.parts[1:]) / 'plan.json').as_posix()
            with self.assertRaisesRegex(ValueError, 'symlink|aliased path'):
                swarm.digest(name)
        finally:
            os.rmdir('alias') if os.name == 'nt' else os.unlink('alias')

    def test_long_link_outside_workspace(self):
        folder, disk = self.deep_folder()
        with tempfile.TemporaryDirectory() as outside:
            Path(outside, 'report.txt').write_bytes(b'1')
            link = disk / 'redirect'
            link_directory(link, outside)
            try:
                for name in ('report.txt', 'missing.txt'):
                    with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'symlink|outside workspace'):
                        swarm.local((folder / 'redirect' / name).as_posix())
            finally:
                os.rmdir(link) if os.name == 'nt' else link.unlink()

    def test_volume_limit_preflight(self):
        if os.name != 'nt':
            self.assertIsNone(swarm.windows_component_limit(Path('.')))
            return
        import ctypes
        # Read the test workspace volume independently of the ledger.
        kernel = ctypes.windll.kernel32
        volume = ctypes.create_unicode_buffer(len(str(Path.cwd())) * 2 + 2)
        maximum = ctypes.c_ulong()
        self.assertTrue(kernel.GetVolumePathNameW(str(Path.cwd()), volume, len(volume)))
        self.assertTrue(kernel.GetVolumeInformationW(volume.value, None, 0, None,
                                                     ctypes.byref(maximum), None, None, 0))
        n = maximum.value
        self.assertGreater(n, 0)
        for name in ('y'*n, 'a'*(n//2) + '/' + 'b'*(n - n//2)):
            self.plan['tasks']['schema']['output'] = name
            swarm.validate(self.plan)
        for name in ('y'*(n+1), 'z'*(n+1) + '/report.csv', 'a'*(n-1) + '\U0001f331'):
            self.plan['tasks']['schema']['output'] = name
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'component'):
                swarm.validate(self.plan)

    def test_unknown_volume_does_not_impose_a_length(self):
        if os.name == 'nt':
            with patch('ctypes.windll.kernel32.GetVolumePathNameW', return_value=0) as lookup:
                self.assertIsNone(swarm.windows_component_limit(Path('.')))
                lookup.assert_called_once()
                lookup.reset_mock()
                with patch('swarm.os.path.abspath', return_value=r'\\server\share\workspace'):
                    self.assertIsNone(swarm.windows_component_limit(Path('.')))
                lookup.assert_not_called()
        self.plan['tasks']['schema']['output'] = 'a'*120 + '/' + 'b'*135
        with patch('swarm.windows_component_limit', return_value=None):
            swarm.validate(self.plan)

    def test_output_component_limit(self):
        # A small synthetic limit exercises the same boundary on all CI hosts.
        original = command('status')
        with patch('swarm.windows_component_limit', create=True, return_value=12):
            for i, name in enumerate(('y'*9 + '.csv', 'z'*13 + '/report.csv', 'fresh/' + 'a'*11 + '\U0001f331')):
                self.plan['tasks']['schema']['output'] = name
                self.store()
                run = f'long{i}'
                for op in ('validate', 'init', 'steer'):
                    with self.subTest(i=i, op=op), self.assertRaisesRegex(ValueError, 'component'):
                        swarm.execute('demo' if op == 'steer' else run, op, ['plan.json'])
                with self.subTest(i=i):
                    self.assertFalse(Path(f'.swarm/{run}.sqlite').exists())
                    self.assertEqual(command('status'), original)
            for name in ('y'*8 + '.csv', 'z'*12 + '/' + 'a'*12, 'fresh/' + 'a'*10 + '\U0001f331'):
                self.plan['tasks']['schema']['output'] = name
                self.store()
                command('validate', 'plan.json')
            self.assertIn('schema', command('steer', 'plan.json')['ready'])

    def test_output_limit_uses_existing_parent(self):
        # A mounted volume can have a smaller limit than its enclosing workspace.
        mount = Path('long-mount-name')
        mount.mkdir()
        def limit(parent):
            return 8 if parent == mount else 32
        with patch('swarm.windows_component_limit', create=True, side_effect=limit):
            self.plan['tasks']['schema']['output'] = 'long-mount-name/new/12345678'
            swarm.validate(self.plan)
            self.plan['tasks']['schema']['output'] += '9'
            with self.assertRaisesRegex(ValueError, 'component'):
                swarm.validate(self.plan)

    def test_impossible_output_paths(self):
        Path('existing').mkdir()
        Path('regular').write_text('other data')
        for name in ('existing', 'regular/x.txt', 'regular/new/x.txt'):
            self.plan['tasks']['schema']['output'] = name
            self.store()
            for op in ('validate', 'init', 'steer'):
                with self.subTest(name=name, op=op), self.assertRaisesRegex(ValueError, 'output'):
                    swarm.execute('demo' if op == 'steer' else 'bad', op, ['plan.json'])
        self.assertFalse(Path('.swarm/bad.sqlite').exists())
        self.plan['tasks']['schema']['output'] = 'existing/new/x.txt'
        self.store()
        command('validate', 'plan.json')

    def test_exit_only_process_messages(self):
        messages = ('Process finished with exit code 0', 'Process exited with error code 1',
                    'Process finished with exit code -1 (0xFFFFFFFF)',
                    'Process finished with code 0', 'Process finished with status 1',
                    'Process ended with code 1', 'Process ended with status 0',
                    'Process terminated with code -1', 'Process terminated with status 1',
                    'Process finished with error code 1.', 'Process ended with error code 0',
                    'Process terminated with error code -1 (0xFFFFFFFF)',
                    'Process returned error code 1.', 'Command returned error code 2',
                    'Process completed with code 1', 'Process completed with status 1',
                    'Process completed with error code 1', 'Process complete with code -1 (0xFFFFFFFF)',
                    'Command completed with status 1', 'Command complete with error code 1',
                    'Command finished with exit code 1', 'Command ended with code 1',
                    'Command terminated with status 1')
        for i, message in enumerate(messages):
            with self.subTest(message=message):
                def run(op, *args):
                    return swarm.execute(f'exit{i}', op, args)
                run('init', 'plan.json')
                token = run('claim', 'schema', 'writer')['records']['schema']['token']
                Path('schema.txt').write_text('schema')
                sha = run('submit', 'schema', token)['records']['schema']['sha256']
                proof = dict(task='schema', token=token, sha256=sha, check='contains exactly schema',
                             checker='other', method='read', observed=message, verdict='PASS')
                path = Path(f'proof{i}.json')
                path.write_text(json.dumps(proof))
                with self.assertRaisesRegex(ValueError, 'state what was seen'):
                    run('verify', 'schema', token, path.name)
                self.assertEqual(run('status')['summary']['schema'], 'VERIFYING')
                proof['observed'] = '3 rows; exit code 0'
                path.write_text(json.dumps(proof))
                self.assertEqual(run('verify', 'schema', token, path.name)['summary']['schema'], 'VERIFIED')
        for text in ('Error code 42', 'Returned status code 404', 'Exit status 0, error code 42'):
            self.assertTrue(swarm.specific(text))

    def test_exit_status_preserves_measurements(self):
        for text in ('HTTP status 200', 'Error code 42', '8 rows', '2 tests passed, 0 failed', '8'):
            for mixed in (f'{text}, exit status 0', f'Exit code 1; {text}', f'{text} and rc=1',
                          f'{text}, process finished with code 0', f'Process ended with status 1; {text}',
                          f'Process finished with error code 1; {text}', f'{text}, process returned error code 1',
                          f'Process completed with status 1; {text}', f'{text}, command completed with error code 1'):
                with self.subTest(mixed=mixed):
                    self.assertTrue(swarm.specific(mixed))
        for text in ('exit status 0', 'exit status 11', 'exit status 1, rc=2', 'exited with code 0x80',
                     'exit nonzero', 'non-zero exit status', 'exit code 1 (code 1)'):
            with self.subTest(text=text):
                self.assertFalse(swarm.specific(text))

    def test_boolean_trial_header(self):
        for field in ('baseline', 'budget', 'improvement'):
            header = dict(baseline=1, budget=1, improvement=0)
            header[field] = bool(header[field])
            path = Path(field)
            path.write_text(json.dumps(header) + '\n')
            original = path.read_bytes()
            calls = []
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    trials.run(path, 1, ['A'], lambda c: (calls.append(c) or .8, True), 1, 0)
                self.assertEqual(calls, [])
                self.assertEqual(path.read_bytes(), original)

    def test_trials_nested_round_trip(self):
        def evaluate(candidate):
            calls.append(1)
            return 90, True

        # A list adds two levels to the type description. The exact limit
        # depends on the interpreter and the number of active frames.
        for kind, depths in (('list', [50, *range(470, 501)]), ('tuple', [50, 335, 480]),
                             ('mixed', [50, 450]), ('dict', [50, 480])):
            for depth in depths:
                with self.subTest(kind=kind, depth=depth):
                    candidate = 0
                    for i in range(depth):
                        if kind == 'dict':
                            candidate = {'k': candidate}
                        elif kind == 'tuple' or (kind == 'mixed' and i % 2):
                            candidate = (candidate,)
                        else:
                            candidate = [candidate]
                    path = Path(f'{kind}-{depth}')
                    calls = []
                    try:
                        result = trials.run(path, 100, [candidate], evaluate, budget=1)
                    except (RecursionError, ValueError):
                        self.assertGreater(depth, 50)
                        self.assertEqual(calls, [])
                        self.assertFalse(path.exists())
                        continue
                    self.assertEqual(calls, [1])
                    self.assertEqual(result[1], 90)
                    original = path.read_bytes()
                    self.assertEqual(trials.run(path, 100, [candidate], evaluate, budget=1)[1], 90)
                    self.assertEqual(calls, [1])
                    self.assertEqual(path.read_bytes(), original)

    def test_trials_preflight_before_first_measurement(self):
        candidate = 0
        for _ in range(480):
            candidate = (candidate,)
        calls = []
        def evaluate(c):
            calls.append(1)
            return 80, True
        for resume in (False, True):
            with self.subTest(resume=resume):
                path = Path(f'pending-{resume}')
                if resume:
                    trials.run(path, 100, ['A'], evaluate)
                original = path.read_bytes() if resume else None
                calls.clear()
                try:
                    trials.run(path, 100, ['A', 'B', candidate], evaluate)
                except (RecursionError, ValueError):
                    self.assertEqual(calls, [])
                    self.assertEqual(path.read_bytes() if path.exists() else None, original)
                else:
                    self.assertEqual(len(calls), 2 if resume else 3)
                    trials.run(path, 100, ['A', 'B', candidate], evaluate)
                    self.assertEqual(len(calls), 2 if resume else 3)

    def test_trials_decimal_baseline_on_resume(self):
        integer = 1000000000000000128
        floating = float(integer)
        self.assertEqual(integer, floating)
        for base, changed, expected in ((floating, integer, 'baseline'), (integer, floating, 'A')):
            with self.subTest(base=base):
                path = Path(type(base).__name__)
                calls = []
                def evaluate(c):
                    calls.append(c)
                    return 950000000000000100, True
                for _ in range(2):
                    self.assertEqual(trials.run(path, base, ['A'], evaluate)[0], expected)
                original = path.read_bytes()
                with self.assertRaisesRegex(ValueError, 'changed baseline'):
                    trials.run(path, changed, ['A', 'B'], evaluate)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(calls, ['A'])
        for base in (100, 100.0):
            self.assertEqual(trials.run('equal', base, ['A'], lambda c: (95, True)), ('A', 95))

    def test_trials_metric_digit_limit(self):
        limit = getattr(sys, 'get_int_max_str_digits', lambda: 0)()
        large = 10 ** (limit or 4300)
        boundary = large // 10
        for i, (value, valid) in enumerate(((large, True), (large * 10, False),
                                            (boundary, True), (-large, True))):
            with self.subTest(i=i):
                path = Path(f'log{i}')
                calls = []
                def evaluate(k):
                    calls.append(k)
                    return value, valid
                for _ in range(2):
                    self.assertEqual(trials.run(path, 100, ['A', 'B'], evaluate, budget=1),
                                     ('baseline', 100))
                self.assertEqual(calls, ['A'])
                header, row = map(json.loads, path.read_text().splitlines())
                self.assertEqual(header['budget'], 1)
                crash = value < 0 or (limit and value >= large)
                self.assertEqual(row['candidate'], 'A')
                self.assertEqual(row['decision'], 'CRASH' if crash else 'DISCARD')
                self.assertEqual(row['value'], None if crash else value)

        calls = []
        def measure(k):
            calls.append(k)
            return (large if k == 'B' else 80, True)
        for grid in ('A', 'ABC', 'ABC'):
            self.assertEqual(trials.run('resume', 100, grid, measure, budget=2), ('A', 80))
        self.assertEqual(calls, ['A', 'B'])

    def test_trials_header_digit_limit(self):
        limit = getattr(sys, 'get_int_max_str_digits', lambda: 0)()
        large = 10 ** (limit or 4300)
        for field in ('baseline', 'budget'):
            with self.subTest(field=field):
                path = Path(field)
                params = dict(baseline=100, budget=1)
                if limit:
                    params[field] = large
                    calls = []
                    with self.assertRaises(ValueError):
                        trials.run(path, candidates=['A'], measure=calls.append, **params)
                    self.assertEqual(calls, [])
                    self.assertFalse(path.exists())
                params[field] = large // 10
                for _ in range(2):
                    self.assertEqual(trials.run(path, candidates=['A'], measure=lambda k: (80, True),
                                                **params), ('A', 80))

    def test_trials_strict_gain(self):
        for i, (base, value) in enumerate(((100, 95.000000001), (1.2, 1.14))):
            with self.subTest(value=value):
                result = trials.run(f'log{i}', base, ['A'], lambda k: (value, True))
                self.assertEqual(result, ('baseline', base) if i == 0 else ('A', value))

    def test_trials_unterminated_row(self):
        def run(grid):
            return trials.run('log', 100, grid, lambda k: (k, True))
        run([90])
        log = Path('log')
        log.write_text(log.read_text().rstrip('\n'))
        self.assertEqual(run([90, 80]), (80, 80))
        self.assertEqual(run([90, 80]), (80, 80))

    def test_trials_ambiguous_keys(self):
        with self.assertRaisesRegex(ValueError, 'key'):
            trials.run('log', 100, [{1: 'a', '1': 'b'}], lambda k: (90, True))
        self.assertFalse(Path('log').exists())

    def test_trials_invalid_history(self):
        trials.run('log', 100, [110], lambda k: (k, True))
        path = Path('log')
        previous = path.read_text()
        for bad in (previous.replace('DISCARD', 'KEEP'), previous.replace('DISCARD', 'UNKNOWN'),
                    previous.replace('110}', 'NaN}')):
            path.write_text(bad)
            with self.subTest(row=bad), self.assertRaises(ValueError):
                trials.run('log', 100, [110], lambda k: (k, True))

    def test_trials(self):
        history=[]
        def evaluate(k):
            history.append(k)
            return dict(A=(80,True),B=(70,False),C=(78,True),D=None,E=(60,None))[k]
        for seq in [['A'],list('ABCDE')]:
            self.assertEqual(trials.run('log',100,seq,evaluate),('A',80))
        self.assertEqual(history,list('ABCD'))
        self.assertEqual([json.loads(x)['decision'] for x in Path('log').read_text().splitlines()[1:]],
                         ['KEEP','DISCARD','DISCARD','CRASH'])

    def test_trials_resume_structured_candidates(self):
        grid = ((1, 'a'), (2, 'b'), (3, 'c'))
        history = []
        def evaluate(candidate):
            history.append(candidate)
            return {1: 90, 2: 70, 3: 80}[candidate[0]], True
        self.assertEqual(trials.run('log', 100, grid[:2], evaluate), ((2, 'b'), 70))
        self.assertEqual(trials.run('log', 100, grid, evaluate), ((2, 'b'), 70))
        self.assertEqual(history, list(grid))
        with self.assertRaisesRegex(ValueError, 'changed'):
            trials.run('log', 100, grid[1:], evaluate)
        with self.assertRaises(TypeError):
            trials.run('unusable', 100, [{1}], evaluate)
        self.assertEqual(history, list(grid))
        self.assertFalse(Path('unusable').exists())

    def test_trials_keep_the_original_candidate(self):
        def evaluate(candidate):
            candidate['seed'] = {0}
            return {1: 90, 2: 80, 3: 70}[candidate.pop('rate')], True
        grid = [{'rate': 1}, {'rate': 2}, {'rate': 3}]
        self.assertEqual(trials.run('log', 100, grid[:2], evaluate), ({'rate': 2}, 80))
        self.assertEqual(trials.run('log', 100, grid, evaluate), ({'rate': 3}, 70))
        self.assertEqual(grid, [{'rate': 1}, {'rate': 2}, {'rate': 3}])
        trials.run('ordered', 100, [dict(a=1, b=2)], lambda k: (80, True))
        self.assertEqual(trials.run('ordered', 100, [dict(b=2, a=1)], evaluate)[1], 80)
        trials.run('typed', 100, [1], lambda k: (80, True))
        with self.assertRaisesRegex(ValueError, 'changed'):
            trials.run('typed', 100, [True], lambda k: (80, True))

    def test_trials_decimal_strict_gain(self):
        rounded = 1.0000000000000001e18
        equal = 1000000000000000100
        larger = 1000000000000000128
        cases = [(rounded, equal, 0, False), (larger, rounded, 1e-17, True),
                 (larger, rounded, 3e-17, False), (rounded, equal - 1, 0, True)]
        for i, (base, value, threshold, keep) in enumerate(cases):
            with self.subTest(i=i):
                path = Path(f'log{i}')
                calls = []
                def measure(candidate):
                    calls.append(candidate)
                    return value, True
                expected = ('A', value) if keep else ('baseline', base)
                for _ in range(2):
                    self.assertEqual(trials.run(path, base, ['A'], measure, improvement=threshold), expected)
                self.assertEqual(calls, ['A'])
                row = json.loads(path.read_text().splitlines()[1])
                self.assertEqual(row['decision'], 'KEEP' if keep else 'DISCARD')

        # A previously accepted tie must also fail the check during recovery.
        path = Path('log0')
        path.write_text(path.read_text().replace('DISCARD', 'KEEP'))
        with self.assertRaisesRegex(ValueError, 'below threshold'):
            trials.run(path, rounded, ['A'], self.fail, improvement=0)

    def test_trials_exact_threshold(self):
        for i, (baseline, value, improvement, kept) in enumerate([(.7, .665, .05, True), (3, 2.7, .1, True), (100, 95, .05, True),
                                                                  (100, 95.01, .05, False), (100, 100, 0, False)]):
            with self.subTest(baseline=baseline, value=value):
                best = trials.run(f'log{i}', baseline, ['A'], lambda k: (value, True), improvement=improvement)
                self.assertEqual(best[0], 'A' if kept else 'baseline')

    def test_trials_record_any_crash(self):
        errors = [subprocess.CalledProcessError(1, 'bench'), subprocess.TimeoutExpired('bench', 1),
                  AssertionError('wrong result'), AttributeError('missing'),
                  SystemExit(1)]
        def evaluate(k):
            raise errors[k]
        self.assertEqual(trials.run('log', 100, list(range(5)), evaluate, budget=5), ('baseline', 100))
        self.assertEqual([json.loads(x)['decision'] for x in Path('log').read_text().splitlines()[1:]], ['CRASH']*5)
        def stop(k):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            trials.run('stopped', 100, ['A'], stop)
        self.assertEqual(len(Path('stopped').read_text().splitlines()), 1)
