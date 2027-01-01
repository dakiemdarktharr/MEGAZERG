"""MEGAZERG. Local transactional dispatch ledger. Python 3.10+, stdlib only."""
import argparse
import contextlib
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time


def require(value, reason):
    if not value:
        raise ValueError(reason)


def valid_id(s):
    return isinstance(s, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', s)


def check_windows_output(path, drive):
    """Check local Win32 names before a missing directory can mask an invalid component."""
    if drive.startswith('\\\\'):  # Keep the existing rules for UNC workspaces.
        return
    require(not re.search(r'[<>"|?*\x01-\x1f]', str(path)), 'invalid Windows output name')
    # Ask Windows which prefixes actually resolve to devices. A fixed list of stems
    # would also reject ordinary files on some systems.
    for prefix in (path, *path.parents):
        require(not os.path.abspath(prefix).startswith('\\\\.\\'), 'Windows output refers to a device')


def windows_component_limit(directory):
    """Query the local volume containing an existing directory. Never guess a limit."""
    if os.name != 'nt':
        return None
    location = os.path.abspath(directory)
    if location.startswith('\\\\'):
        return None
    import ctypes
    kernel = ctypes.windll.kernel32
    volume = ctypes.create_unicode_buffer(len(location) * 2 + 2)
    maximum = ctypes.c_ulong()
    if (kernel.GetVolumePathNameW(location, volume, len(volume))
            and kernel.GetVolumeInformationW(volume.value, None, 0, None, ctypes.byref(maximum), None, None, 0)):
        return maximum.value or None
    return None


def workspace_base(cwd):
    """Use extended Win32 paths only for local drive workspaces."""
    if os.name == 'nt' and re.fullmatch('[A-Za-z]:', cwd.drive):
        return Path('\\\\?\\' + os.path.normpath(cwd))
    return Path()


def check_output(path, base, limits):
    file = base / path
    require(not file.exists() or file.is_file(), 'output is not a regular file')
    for parent in path.parents:
        directory = base / parent
        if directory.exists():
            require(directory.is_dir(), 'output parent is not a directory')
            if parent not in limits:
                limits[parent] = windows_component_limit(parent)
            limit = limits[parent]
            if limit:
                # A mount point's own name belongs to the enclosing volume.
                for part in path.relative_to(parent).parts:
                    require(len(part.encode('utf-16-le')) // 2 <= limit,
                            f'output component exceeds {limit} UTF-16 units')
            break


def local(name, *, output_limits=None, for_io=False):
    require(isinstance(name, str) and name and not any(c in name for c in ':\\\0'),
            'relative path with forward slashes required')
    p = Path(name)
    require(not p.anchor and '..' not in p.parts and p.parts, 'path escape')
    # Windows drops trailing dots and spaces, so "a.txt." would open "a.txt".
    require(all(part == part.rstrip('. ') for part in p.parts), 'name ends with a dot or space')
    cwd = Path.cwd()
    base = workspace_base(cwd)
    # An extended path bypasses DOS device handling. Check ordinary names first.
    if os.name == 'nt':
        check_windows_output(p, cwd.drive)
    file = base / p
    for f in (p, *p.parents):
        require(not (base / f).is_symlink(), 'symlink')
    try:
        real, root = file.resolve(), base.resolve()
    except RuntimeError as e:  # Python before 3.13 reports a loop of links this way.
        raise ValueError(str(e)) from None
    require(real.is_relative_to(root), 'outside workspace')
    # A junction or a short 8.3 name inside the workspace gives one file a second path.
    require(real.relative_to(root).as_posix().casefold() == p.as_posix().casefold(), 'aliased path')
    if output_limits is not None:
        check_output(p, base, output_limits)
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        info = file.stat()
        require(not stat.S_ISREG(info.st_mode) or info.st_nlink == 1, 'hard link')
    return file if for_io else p


def digest(name):
    p = local(name, for_io=True)
    require(p.is_file() and p.stat().st_size, f'missing or empty {name}')
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def parse(text):
    """Read JSON that has one meaning: no repeated keys, NaN or infinity."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f'duplicate key: {key}')
            result[key] = value
        return result
    try:
        value = json.loads(text, object_pairs_hook=unique)
        json.dumps(value, indent=2, allow_nan=False)
    except RecursionError:
        raise ValueError('JSON is nested too deeply') from None
    return value


def read_plan(name):
    return parse(local(name, for_io=True).read_text(encoding='utf-8-sig'))


def ordered(tasks):
    """Dependency order in layers sorted by name, in time linear in tasks and dependencies."""
    waiting = {k: len(spec['needs']) for k, spec in tasks.items()}
    consumers = {k: [] for k in tasks}
    for k, spec in tasks.items():
        for need in spec['needs']:
            consumers[need].append(k)
    order = []
    layer = [k for k, count in waiting.items() if not count]
    while layer:
        order += sorted(layer)
        freed = []
        for consumer in (c for k in layer for c in consumers[k]):
            waiting[consumer] -= 1
            if not waiting[consumer]:
                freed.append(consumer)
        layer = freed
    require(len(order) == len(tasks), 'dependency cycle')
    return order


def distinct_files(outputs, reserved=()):
    """Reserve each file and its parents, including proofs retained across steering."""
    paths, folders = set(), set()
    for names in (outputs, reserved):
        for name in names:
            path = PurePosixPath(name.casefold())
            parents = set(path.parents)
            require(path not in paths and path not in folders and paths.isdisjoint(parents),
                    'overlapping outputs, plan or proofs')
            paths.add(path)
            folders |= parents


def validate(plan, source=None):
    require(isinstance(plan, dict) and isinstance(plan.get('goal'), str) and plan['goal'].strip(), 'goal')
    tasks = plan.get('tasks')
    require(isinstance(tasks, dict) and tasks, 'tasks')
    for key in ('workers', 'attempts', 'minutes'):
        require(type(plan.get(key)) is int and 0 < plan[key] <= 100000, key)
    outputs = []
    limits = {}
    for name, spec in tasks.items():
        require(valid_id(name) and isinstance(spec, dict), 'task')
        require(all(isinstance(spec.get(k), str) and spec[k].strip() for k in ('check', 'output')), 'check/output')
        path = local(spec['output'], output_limits=limits)
        out = path.as_posix().casefold()
        require(not out.startswith('.swarm/') and out != '.swarm', 'state output')
        outputs.append(out)
        needs = spec.get('needs')
        require(isinstance(needs, list) and all(valid_id(k) and k in tasks for k in needs), 'bad dependency')
        require(valid_id(spec.get('lane', 'free')), 'lane')
        require(len(set(needs)) == len(needs), 'duplicate dependency')
    distinct_files(outputs, [source] if source else ())
    order = ordered(tasks)
    sinks = set(tasks).difference(*(spec['needs'] for spec in tasks.values()))
    require(len(sinks) == 1, 'connect all branches to one final task: ' + ', '.join(sorted(sinks)))
    return order


# Words that report success without saying what was inspected.
VERDICT_WORDS = frozenset("""0 a all and are as been check checked checker checks code command complete completed
correct done error errors everything exit exitcode exited exits failed failure failures fine good great has is it lgtm looks no ok okay
pass passed passes passing problem problems process ran rc result return returncode returned returns run status succeeded success
successful successfully suite test tested tests the this true unit valid verified verify was were with without
works yes zero""".split())
# An exit status. Other codes, such as an HTTP status, can be the thing under test.
PROCESS_END = r'(?:process|command) (?:finished|ended|terminated|completed?) with'
EXIT_STATUS = re.compile(
    rf'\b(?:{PROCESS_END} (?:error code|code|status)|(?:{PROCESS_END} )?(?:(?:non zero|nonzero) )?'
    r'(?:exit|exited|exits|exitcode|returncode|rc|return status|return code'
    r'|returned code|(?:process|command) returned(?: error code)?))'
    r'\b(?: (?:with error|with|status|code|of|is|was|non|zero|nonzero)\b)*'
    r'(?: (?:0x[0-9a-f]+|\d+)\b(?: (?:code|status) (?:0x[0-9a-f]+|\d+)\b)*(?: 0x[0-9a-f]+\b)?)?')


def specific(text):
    """Reject a bare verdict or exit status. Whether an observation is true still needs a reviewer."""
    # Treat "0, status 404" like "0 and status 404" before dropping punctuation.
    # Keep wrapped exit codes and parenthetical repeats such as "1 (code 1)" together.
    text = re.sub(r'\b(0x[0-9a-f]+|\d+)[ \t]*[,;|\r\n.]\s*(?=(?:code|status)\b)', r'\1 and ', text.casefold())
    words = re.findall(r'[^\W_]+', text)
    remaining = EXIT_STATUS.sub(' ', ' '.join(words)).split()
    return not VERDICT_WORDS.issuperset(remaining)


def invalid(state, read=digest, *, strict=False):
    """Return stale nodes and all their consumers, preserving historical records.

    A file that cannot be read is not current. It may still be unchanged, so strict raises instead.
    """
    bad = set()
    # The plan was validated by init or steer. Checking its paths again here would
    # block every command, cancel included, once one output path turned bad.
    for key in ordered(state['plan']['tasks']):
        r = state['records'][key]
        if bad.intersection(state['plan']['tasks'][key]['needs']):
            bad.add(key)
        if r['status'] not in ('VERIFIED', 'VERIFYING'):
            continue
        files = [(state['plan']['tasks'][key]['output'], r['sha256'])]
        if r['status'] == 'VERIFIED':
            files.append((r['proof'], r['proof_hash']))
        for name, expected in files:
            try:
                if read(name) != expected:
                    bad.add(key)
            except (ValueError, FileNotFoundError):
                bad.add(key)
            except OSError as e:
                require(not strict, f'cannot read {name}: {e}')
                bad.add(key)
    return bad


def view(state, read=digest):
    plan = state['plan']
    records = state['records']
    bad = invalid(state, read)
    busy = [r for r in records.values() if r['status'] in ('RUNNING', 'VERIFYING')]
    eligible = []
    for key, spec in plan['tasks'].items():
        if records[key]['attempts'] >= plan['attempts'] or key in bad or records[key]['status'] != 'PENDING':
            continue
        if any(records[k]['status'] != 'VERIFIED' for k in spec['needs']):
            continue
        if 'lane' in spec and any(r.get('lane') == spec['lane'] for r in busy):
            continue
        eligible.append(key)
    mode = state['mode']
    if time.time() >= state['deadline'] and mode == 'active':
        mode = 'expired'
    # Records keep their history. A stale VERIFIED record must not read as current.
    summary = {k: f"STALE ({r['status']})" if k in bad else r['status'] for k, r in records.items()}
    done = not bad and all(r['status'] == 'VERIFIED' for r in records.values())
    return dict(mode=mode, version=state['version'], goal=plan['goal'], deadline=state['deadline'],
                stale=sorted(bad), summary=summary,
                ready=eligible if mode == 'active' and len(busy) < plan['workers'] else [],
                records=records, accepted=done and mode != 'cancelled')


def pending(attempts=0):
    return {'status': 'PENDING', 'attempts': attempts}


def check_proof_paths(plan, records, extra=None):
    proofs = [r['proof'] for r in records.values() if r['status'] == 'VERIFIED']
    if extra:
        proofs.append(extra)
    distinct_files((spec['output'] for spec in plan['tasks'].values()), proofs)


def change(state, op, args, read=digest):
    if op == 'init':
        require(not state, 'existing run')
        plan, order = args
        state.update(plan=plan, version=1, mode='active', deadline=time.time()+60*plan['minutes'],
                     records={k: pending() for k in order})
        return
    require(state['mode'] != 'cancelled', 'cancelled run')
    if op in ('pause', 'resume', 'cancel'):
        state['mode'] = {'pause': 'paused', 'resume': 'active', 'cancel': 'cancelled'}[op]
        return
    plan, records = state['plan'], state['records']
    if op == 'steer':
        require(all(r['status'] not in ('RUNNING', 'VERIFYING') for r in records.values()), 'reconcile claims first')
        new = read_plan(args[0])
        changed = set()
        new_records = {}
        for k in validate(new, args[0]):
            spec = new['tasks'][k]
            # Compare as JSON. Python treats 1, 1.0 and true as equal.
            old = json.dumps(plan['tasks'].get(k), sort_keys=True)
            if json.dumps(spec, sort_keys=True) != old or changed.intersection(spec['needs']):
                changed.add(k)
            new_records[k] = pending() if k in changed else records[k]
        require(changed or new['goal'] == plan['goal'], 'encode goal changes in task specs')
        require(new['minutes'] == plan['minutes'], 'deadline is immutable')
        require(all(r['attempts'] < new['attempts'] or r['status'] != 'PENDING'
                    for r in new_records.values()), 'pending task has no attempts left')
        check_proof_paths(new, new_records)
        state.update(version=state['version']+1, plan=new, records=new_records)
        return
    if op == 'repair':
        bad = invalid(state, read, strict=True)
        for k in bad:
            r = records[k]
            require(r['status'] not in ('RUNNING', 'VERIFYING'), 'reconcile claims first')
            records[k] = pending(r['attempts']) if r['attempts'] < plan['attempts'] else dict(r, status='FAILED')
        return
    key = args[0]
    require(key in records, f'unknown task: {key}')
    r, spec = records[key], plan['tasks'][key]
    if op == 'claim':
        require(key in view(state, read)['ready'] and r['attempts'] < plan['attempts'], 'not eligible')
        require(valid_id(args[1]), 'worker ID')
        records[key] = r = pending(r['attempts'])
        r.update(status='RUNNING', token=secrets.token_hex(12), worker=args[1], started=time.time(),
                 lane=spec.get('lane'), attempts=r['attempts']+1)
        return
    require(r['status'] in ('RUNNING', 'VERIFYING') and args[1] == r['token'], 'stale or wrong claim')
    if op == 'fail':
        r.update(status='FAILED' if r['attempts'] >= plan['attempts'] else 'PENDING', reason=args[2], ended=time.time())
        return
    if op == 'submit':
        require(r['status'] == 'RUNNING', 'already submitted')
        require(key not in invalid(state, read), 'stale dependencies or artifact')
        r.update(status='VERIFYING', sha256=read(spec['output']))
        return
    require(op == 'verify' and r['status'] == 'VERIFYING', 'submit first')
    report = local(args[2], for_io=True)
    check_proof_paths(plan, records, args[2])
    # Bind the verdict to the exact bytes parsed, even if the file is swapped and restored.
    require(report.is_file() and report.stat().st_size, f'missing or empty {args[2]}')
    with report.open('rb') as f:
        content = f.read(1024*1024 + 1)
    require(len(content) <= 1024*1024, 'oversize evidence')
    before = hashlib.sha256(content).hexdigest()
    data = parse(content.decode('utf-8-sig'))
    require(isinstance(data, dict), 'evidence must be a JSON object')
    require(all(data.get(k) == v for k, v in dict(task=key, token=r['token'], sha256=r['sha256'],
                check=spec['check'], verdict='PASS').items()), 'wrong evidence or failed check')
    require(valid_id(data.get('checker')) and data['checker'].casefold() != r['worker'].casefold(),
            'separate checker required')
    require(all(isinstance(data.get(k), str) and data[k].strip() for k in ('method','observed')), 'observations required')
    require(specific(data['observed']), 'observed must state what was seen, not only that it passed')
    require(before == digest(args[2]), 'proof changed')
    # First hash the submitted file and its inputs only after reading the evidence.
    # The reply can reuse those hashes without carrying a pre-review snapshot.
    require(key not in invalid(state, read), 'stale dependencies or artifact')
    r.update(status='VERIFIED', proof=args[2], proof_hash=before, checker=data['checker'], ended=time.time())


def packet(state, key, token):
    require(key in state['records'], f'unknown task: {key}')
    record = state['records'][key]
    require(state['mode'] != 'cancelled' and record['status'] in ('RUNNING', 'VERIFYING')
            and record['token'] == token, 'inactive claim')
    require(key not in invalid(state), 'stale inputs or artifact')
    plan = state['plan']
    spec = plan['tasks'][key]
    inputs = {k: dict(output=plan['tasks'][k]['output'], sha256=state['records'][k]['sha256'])
              for k in spec['needs']}
    return dict(goal=plan['goal'], version=state['version'], deadline=state['deadline'],
                task=key, worker=record['worker'], status=record['status'], inputs=inputs,
                spec=spec, sha256=record.get('sha256'))


def undo(before, after):
    """Return what one command replaced. Only for commands that keep the plan."""
    return dict(undo=dict(mode=before['mode'], records={k: r for k, r in before['records'].items()
                                                        if r != after['records'][k]}))


def execute(run, op, args):
    require(valid_id(run), 'run name')
    if op == 'validate':
        plan = read_plan(args[0])
        order = validate(plan, args[0])
        return dict(order=order, roots=[k for k in order if not plan['tasks'][k]['needs']],
                    final=order[-1])
    path = local('.swarm/' + run + '.sqlite')
    if op == 'init':
        # Reject a bad plan before creating any file.
        plan = read_plan(args[0])
        args = plan, validate(plan, args[0])
        path.parent.mkdir(exist_ok=True)
        # Another run in this workspace can create the file first.
        with contextlib.suppress(FileExistsError), (path.parent / '.gitignore').open('x') as ignore:
            ignore.write('*\n')
    else:
        require(path.is_file(), 'no such run')
    reading = op in ('status', 'packet')
    # A command can check the same output several times. Hash each file once.
    read = functools.lru_cache(maxsize=None)(digest)
    with contextlib.closing(sqlite3.connect(path, timeout=10)) as db, db:
        if not reading:
            db.execute('BEGIN IMMEDIATE')
        if op == 'init':
            db.execute('CREATE TABLE IF NOT EXISTS events(t REAL, action TEXT, snapshot TEXT)')
        # An interrupted init can leave a file without a table or without a record.
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone()
        row = table and db.execute('SELECT snapshot, rowid FROM events ORDER BY rowid DESC LIMIT 1').fetchone()
        state = json.loads(row[0]) if row else {}
        require(state or op == 'init', 'no such run')
        if not reading:
            change(state, op, args, read)
            # The last row holds the full state. Every earlier row keeps only what the next command
            # replaced, or the ledger would grow with the square of the number of tasks.
            if op not in ('init', 'steer'):
                db.execute('UPDATE events SET snapshot = ? WHERE rowid = ?',
                           (json.dumps(undo(json.loads(row[0]), state)), row[1]))
            db.execute('INSERT INTO events VALUES (?,?,?)', (time.time(), op, json.dumps(state)))
    # Hash files for the reply after the lock is released.
    if op == 'packet':
        return packet(state, *args)
    return view(state, read)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--run', default='default')
    sub = cli.add_subparsers(dest='op', required=True)
    forms = dict(doctor='', validate='plan', packet='task token', init='plan', status='', pause='', resume='', cancel='', repair='', steer='plan',
                 claim='task worker', submit='task token', verify='task token evidence', fail='task token reason')
    for action, fields in forms.items():
        p = sub.add_parser(action)
        for field in fields.split():
            p.add_argument(field)
    a = cli.parse_args()
    if a.op == 'doctor':
        return dict(python=sys.version.split()[0], sqlite=sqlite3.sqlite_version,
                    on_path={name: bool(shutil.which(name)) for name in ('git','node','gt','bd','dolt','uv','python')},
                    ledger='local', free_bytes=shutil.disk_usage('.').free)
    return execute(a.run, a.op, [getattr(a, key) for key in forms[a.op].split()])


if __name__ == '__main__':
    try:
        print(json.dumps(main(), indent=2))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
        sys.exit(f'Blocked: {e}')
