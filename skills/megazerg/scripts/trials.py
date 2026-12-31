"""Bounded local minimization. Python callbacks run serially, no remote jobs."""
import copy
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
    # Compare text, because Python treats 1 and true as equal.
    def text(value):
        return json.dumps(value, sort_keys=True)
    if header != initial or text([x['candidate'] for x in rows]) != text(logged[:len(rows)]):
        raise ValueError('changed baseline, budget or candidates')
    best = ('baseline', baseline)
    for candidate, row in zip(candidates, rows):
        if row['decision'] == 'KEEP':
            best = candidate, row['value']
    for candidate, entry in list(zip(candidates, logged))[len(rows):budget]:
        try:
            # The callback may change its argument. The log and the result keep the original.
            value, valid = measure(copy.deepcopy(candidate))
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError('invalid measurement')
            decision = 'DISCARD'
            gain = (best[1]-value)/best[1]
            # 0.7 to 0.665 is 5 percent, but the float result is slightly less.
            if valid is True and value < best[1] and (gain >= improvement or math.isclose(gain, improvement)):
                decision = 'KEEP'
                best = candidate, value
        except (Exception, SystemExit):
            decision, value = 'CRASH', None
        with path.open('a') as f:
            f.write(json.dumps(dict(candidate=entry, decision=decision, value=value))+'\n')
    return best
