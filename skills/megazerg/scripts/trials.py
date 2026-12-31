"""Bounded local minimization. Python callbacks run serially, no remote jobs."""
import json
import math
from pathlib import Path


def run(log, baseline, candidates, measure, budget=4, improvement=.05):
    if not (type(budget) is int and 0 < budget and 0 <= improvement < 1
            and type(baseline) in (int, float) and math.isfinite(baseline) and baseline > 0):
        raise ValueError('invalid budget, baseline or threshold')
    candidates = list(candidates)
    # The log holds JSON, where a tuple is a list. Compare candidates in that form.
    logged = json.loads(json.dumps(candidates, allow_nan=False))
    path = Path(log)
    initial = {'baseline': baseline, 'budget': budget, 'improvement': improvement}
    if not path.exists():
        with path.open('x') as f:
            f.write(json.dumps(initial)+'\n')
    header, *rows = map(json.loads, path.read_text().splitlines())
    if header != initial or [x['candidate'] for x in rows] != logged[:len(rows)]:
        raise ValueError('changed baseline, budget or candidates')
    best = ('baseline', baseline)
    for candidate, row in zip(candidates, rows):
        if row['decision'] == 'KEEP':
            best = candidate, row['value']
    for candidate in candidates[len(rows):budget]:
        try:
            value, valid = measure(candidate)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError('invalid measurement')
            decision = 'DISCARD'
            if valid is True and value < best[1] and (best[1]-value)/best[1] >= improvement:
                decision = 'KEEP'
                best = candidate, value
        except Exception:
            decision, value = 'CRASH', None
        with path.open('a') as f:
            f.write(json.dumps(dict(candidate=candidate, decision=decision, value=value))+'\n')
    return best
