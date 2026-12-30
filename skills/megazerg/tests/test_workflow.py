import concurrent.futures
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import swarm
import trials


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
