# Modes and verification

## Select the operating mode

- **Build** traces entry point to user-visible output. Agree data contracts first. Write a failing fixture when practical. Verify the final artifact and its installed behavior separately.
- **Research** links each claim to specific accessible evidence, preserving conflicting results and gaps. Separate hypotheses and proposed trials from actual measurements. A planning budget is not spending permission.
- **Design and engineering** specify users, constraints, units, interfaces and failure modes. Check edge cases and accessibility. Distinguish simulation from device tests. Avoid actuating physical hardware without authorization.
- **Review** stays read-only. Include reproduction, expected behavior, observed behavior, severity and uncertainty.

## Optional systems

Use capability discovery. The local doctor reports executable presence only. If a particular backend is explicitly required and inaccessible, report that limitation and finish independent work.

| System | When available and selected | Local alternative |
|---|---|---|
| [Pstack](https://github.com/ahmedbenaw/pstack) | Read the relevant pinned playbook. Use architect for interfaces, swarm for slice coverage, and show-me-your-work for evidence. | Apply the brief, graph and independent proof checks here. |
| [Gas Town](https://github.com/gastownhall/gastown) | Verify gt, bd, dolt and version-specific help. Identify the actual Town, Rig and Convoy. Reuse its ownership, liveness and integration controls. Keep discovery read-only until writes are authorized. | SQLite coordinates local claims. Use one scheduler only. |
| [Autoresearch](https://github.com/karpathy/autoresearch) | Only for a requested and authorized training experiment. Preserve its evaluator, baseline, data split, trial interval and cost limits. | Bound a local minimization experiment using scripts/trials.py. |

An example from the skill's scripts directory, in an isolated working copy, uses fixture data. Keep local trial logs out of the installed skill.

~~~python
from tempfile import TemporaryDirectory
from pathlib import Path
from trials import run
with TemporaryDirectory() as out:
    cases = {'A': (80, True), 'B': (70, False), 'C': (78, True), 'D': None}
    print(run(Path(out)/'ledger.jsonl', 100, list(cases), cases.get, budget=4))
~~~

Use built-in Python values for candidates and their nested contents. The trial log supports JSON scalars, lists, tuples and dictionaries with JSON-compatible keys. Subclasses such as IntEnum and OrderedDict lose their type in JSON and are rejected before measurement. Each list or dictionary must occur only once within a candidate. For example, use `[{}, {}]` for two independent dictionaries. `[{}] * 2` shares a single dictionary, which JSON cannot preserve. Strings and dictionary keys must survive a JSON round trip unchanged. Decode UTF-16 data into Unicode characters before measuring. If an older log used subclasses, shared mutable values or strings that changed during JSON decoding, start a fresh log with plain, independent values.

The baseline must already pass the fixed evaluator. A serial callback returns a positive metric and correctness boolean. The demonstration minimizes latency, requires 5 percent improvement over the incumbent, and counts invalid or crashed attempts. Preserve the evaluator and candidate order across recovery. Resume only deterministic local evaluations with negligible side effects. The helper does not enforce a process timeout, provide training infrastructure or dispatch jobs. Unknown outcomes require manual reconciliation.
