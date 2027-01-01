"""Bounded local minimization. Python callbacks run serially, no remote jobs."""
import copy
from fractions import Fraction
import json
import math
from pathlib import Path


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate JSON key')
    return obj


def metric(value):
    return type(value) in (int, float) and value > 0 and (type(value) is int or math.isfinite(value))


def candidate_types(value, mutable=None):
    """Record JSON type distinctions and reject shared mutable objects within one candidate."""
    if mutable is None:
        mutable = set()
    # deepcopy preserves aliases during measurement, but the trial log is a tree.
    if type(value) in (dict, list):
        if id(value) in mutable:
            raise ValueError('shared mutable candidate value')
        mutable.add(id(value))
    if type(value) in (list, tuple):
        return [type(value).__name__, [candidate_types(item, mutable) for item in value]]
    if type(value) is dict:
        # Encoding the key itself keeps the integer 1 distinct from the string "1".
        for key in value:
            candidate_types(key, mutable)
        return {json.dumps(key): candidate_types(item, mutable) for key, item in value.items()}
    # JSON silently converts subclasses such as IntEnum into their base types.
    if value is not None and type(value) not in (str, int, float, bool):
        raise TypeError('unsupported candidate type')
    # JSON decoding combines adjacent UTF-16 surrogate code points into a
    # single character. Reject a changed string before it can share a score.
    if type(value) is str and json.loads(json.dumps(value)) != value:
        raise ValueError('candidate string changes during JSON round trip')
    return None


def ambiguous_legacy(value):
    if isinstance(value, list):
        return True  # May have been a tuple.
    if isinstance(value, dict):
        for key, child in value.items():
            if ambiguous_legacy(child):
                return True
            try:
                decoded = json.loads(key)
            except ValueError:
                continue
            if (decoded is None or type(decoded) in (int, float, bool)) and json.dumps(decoded) == key:
                return True
    return False


def run(log, baseline, candidates, measure, budget=4, improvement=.05):
    if not (type(budget) is int and 0 < budget and type(improvement) in (int, float)
            and 0 <= improvement < 1 and metric(baseline)):
        raise ValueError('invalid budget, baseline or threshold')
    # Use decimal spellings so 0.7 -> 0.665 meets 5% without rounding up smaller gains.
    factor = 1 - Fraction(str(improvement))

    def improves(value, previous):
        current, prior = Fraction(str(value)), Fraction(str(previous))
        return current < prior and current <= prior * factor

    candidates = list(candidates)
    # Check JSON compatibility before measuring any candidate.
    types = [candidate_types(c) for c in candidates]
    logged = json.loads(json.dumps(candidates, allow_nan=False), object_pairs_hook=unique)
    path = Path(log)
    initial = {'baseline': baseline, 'budget': budget, 'improvement': improvement}
    fresh = not path.exists()
    contents = json.dumps(initial)+'\n' if fresh else path.read_text()

    def decode(line):
        return json.loads(line, object_pairs_hook=unique)

    header, *rows = map(decode, contents.splitlines())
    separator = '' if contents.endswith('\n') else '\n'
    if len(rows) > budget or any(not isinstance(row, dict) or 'candidate' not in row for row in rows):
        raise ValueError('invalid trial history')

    # Compare text, because Python treats 1 and true as equal.
    def text(value):
        return json.dumps(value, sort_keys=True)
    if (header != initial or type(header['budget']) is not int or not metric(header['baseline'])
            or Fraction(str(header['baseline'])) != Fraction(str(baseline))
            or type(header['improvement']) not in (int, float)
            or text([x['candidate'] for x in rows]) != text(logged[:len(rows)])):
        raise ValueError('changed baseline, budget or candidates')
    best = ('baseline', baseline)
    for candidate, kind, row in zip(candidates, types, rows):
        if 'types' not in row:
            if ambiguous_legacy(row['candidate']):
                raise ValueError('ambiguous candidate types in legacy trial history')
        elif row['types'] != kind:
            raise ValueError('changed candidate types')
        decision, value = row.get('decision'), row.get('value')
        if decision == 'CRASH' and 'value' in row and value is None:
            continue
        if decision not in ('KEEP', 'DISCARD') or not metric(value):
            raise ValueError('invalid trial history')
        if decision == 'KEEP':
            if not improves(value, best[1]):
                raise ValueError('recorded gain below threshold')
            best = candidate, value

    # Type metadata can nest more deeply than the candidate. Check the full
    # row and prepare independent callback arguments before spending any attempts.
    pending = []
    for candidate, entry, kind in list(zip(candidates, logged, types))[len(rows):budget]:
        row = dict(candidate=entry, types=kind, decision='CRASH', value=None)
        if decode(json.dumps(row))['types'] != kind:
            raise ValueError('candidate types change during JSON round trip')
        pending.append((candidate, copy.deepcopy(candidate), row))
    if fresh:
        with path.open('x') as f:
            f.write(contents)
    for candidate, argument, row in pending:
        try:
            value, valid = measure(argument)
            if not metric(value):
                raise ValueError('invalid measurement')
            # A positive integer can exceed Python's decimal digit limit.
            # Check it before accepting a result so the attempt still counts.
            json.dumps(value)
            decision = 'DISCARD'
            if valid is True and improves(value, best[1]):
                decision = 'KEEP'
                best = candidate, value
        except (Exception, SystemExit):
            decision, value = 'CRASH', None
        with path.open('a') as f:
            row.update(decision=decision, value=value)
            f.write(separator + json.dumps(row)+'\n')
        separator = ''
    return best
