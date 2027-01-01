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


def run(log, baseline, candidates, measure, budget=4, improvement=.05):
    if not (type(budget) is int and 0 < budget and type(improvement) in (int, float)
            and 0 <= improvement < 1 and metric(baseline)):
        raise ValueError('invalid budget, baseline or threshold')
    # Use decimal spellings so 0.7 -> 0.665 meets 5% without rounding up smaller gains.
    factor = 1 - Fraction(str(improvement))

    def improves(value, previous):
        return value < previous and Fraction(str(value)) <= Fraction(str(previous)) * factor

    candidates = list(candidates)
    # The log holds JSON, where a tuple is a list. Compare candidates in that form.
    logged = json.loads(json.dumps(candidates, allow_nan=False), object_pairs_hook=unique)
    path = Path(log)
    initial = {'baseline': baseline, 'budget': budget, 'improvement': improvement}
    if not path.exists():
        with path.open('x') as f:
            f.write(json.dumps(initial)+'\n')
    contents = path.read_text()
    header, *rows = (json.loads(line, object_pairs_hook=unique) for line in contents.splitlines())
    separator = '' if contents.endswith('\n') else '\n'
    if len(rows) > budget or any(not isinstance(row, dict) or 'candidate' not in row for row in rows):
        raise ValueError('invalid trial history')

    # Compare text, because Python treats 1 and true as equal.
    def text(value):
        return json.dumps(value, sort_keys=True)
    if header != initial or text([x['candidate'] for x in rows]) != text(logged[:len(rows)]):
        raise ValueError('changed baseline, budget or candidates')
    best = ('baseline', baseline)
    for candidate, row in zip(candidates, rows):
        decision, value = row.get('decision'), row.get('value')
        if decision == 'CRASH' and 'value' in row and value is None:
            continue
        if decision not in ('KEEP', 'DISCARD') or not metric(value):
            raise ValueError('invalid trial history')
        if decision == 'KEEP':
            if not improves(value, best[1]):
                raise ValueError('recorded gain below threshold')
            best = candidate, value
    for candidate, entry in list(zip(candidates, logged))[len(rows):budget]:
        try:
            # The callback may change its argument. The log and the result keep the original.
            value, valid = measure(copy.deepcopy(candidate))
            if not metric(value):
                raise ValueError('invalid measurement')
            decision = 'DISCARD'
            if valid is True and improves(value, best[1]):
                decision = 'KEEP'
                best = candidate, value
        except (Exception, SystemExit):
            decision, value = 'CRASH', None
        with path.open('a') as f:
            f.write(separator + json.dumps(dict(candidate=entry, decision=decision, value=value))+'\n')
        separator = ''
    return best
