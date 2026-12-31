# From a brief to a host workflow

## Design backwards

Write the acceptance question in the user's terms. List required artifacts, immutable source versions, forbidden changes and observable failure cases. Map every criterion to a task and a checker. If a check depends on a missing tool, arrange a suitable reviewer or flag that gap before claiming coverage.

1. Choose the final deliverable or an inspection record as the last task. Work backwards to its inputs. Split only where ownership or verification changes. For a single result one task can suffice.
2. Specify interfaces before parallel work. Independent producers can share an agreed format. If a producer must read another's result, add that dependency. For several files use separate tasks or one archive whose contents the checker actually inspects. A manifest alone cannot detect changes to external files.
3. Choose a bounded shape. Use a chain for dependent transformations, fork and join for independent outputs, or separate candidate outputs followed by a selector with a fixed rubric and tie rule. Every node must pass, so evaluate optional losing candidates inside a bounded task when failure is expected. Use retries for defects and steering for changed requirements. Never draw a cycle.
4. Set limits from the host and brief. Reserve review capacity. A lane serializes one shared resource through review. The host enforces any additional resource, time and spending limits.

## Plan contract

Use [example.json](example.json) for a complete fork and join. Replace all domain details. Each plan is UTF-8 JSON without repeated keys, NaN or infinity.

| Field | Meaning |
| --- | --- |
| goal | Nonempty success condition with source identifiers and constraints safe for workers |
| workers, attempts, minutes | Integers 1–100000 for active claims, claims per task and wall time for new claims |
| tasks | Object keyed by unique IDs. IDs start with an ASCII letter or digit and allow letters, digits, hyphens and underscores up to 64 characters |
| output | One nonempty file per task, relative to the private workspace. Use forward slashes and no name that ends with a dot or space. Avoid overlapping paths, symlinks, junctions, state, proof and input paths |
| needs | Array of distinct prerequisite IDs, empty for roots. All branches feed one terminal task |
| check | Explicit method and expected observations or thresholds |
| lane | Optional exclusive resource ID |
| instruction | Recommended task-specific action. The harness interprets this and any additional metadata. The ledger never executes it |

For example, a serial migration audit could use the following plan. Supply the two read-only snapshots separately.

~~~json
{
  "goal": "Audit source.csv against target.csv by unique id without modifying either snapshot.",
  "workers": 1, "attempts": 2, "minutes": 20,
  "tasks": {
    "diff": {"needs": [], "output": "diff.json", "instruction": "List missing, extra and duplicate IDs by side.", "check": "Recompute ID frequencies from both snapshots and compare every category exactly."},
    "audit": {"needs": ["diff"], "output": "audit.md", "instruction": "Report discrepancies and whether IDs match.", "check": "Trace every reported count to diff.json and reject a clean verdict if any category is nonempty."}
  }
}
~~~

Dry-run with `python skills/megazerg/scripts/swarm.py validate plan.json` from the workspace, substituting the installed script path as needed. This reads the plan without starting a clock. Inspect roots, order and final task. Walk through one failed check and one changed input. Validation cannot infer missing requirements or judge the quality of a check.

## Bind the harness

Write down the actual host operations for dispatch, job lookup, reading artifacts, independent checking, cancellation and private receipt storage. Mark unavailable operations explicitly. Stage approved inputs with version hashes. The ledger tracks only declared outputs and proofs. If a source changes, update its version in each affected task and steer.

- **Worker API** — One coordinator owns the ledger. Launch only authorized jobs, map each claim to a real job ID and collect outputs in the coordinator workspace. Use isolated directories for remote workers and verify transferred hashes.
- **Serial shell** — Set workers to 1. Perform each task locally, then use an independently specified test or separate reviewer. For subjective criteria without an independent reviewer report the gap and withhold PASS.
- **No shell or Python** — Use the same graph and a single writer in the host's own state store. Track version, attempts, deadline, active ownership, dependencies, hashes and proof references. Recheck inputs before accepting each result and invalidate changed nodes plus descendants. Without durable state or reliable checksums restrict claims to what can be inspected in-session. Do not claim SQLite recovery or verified integrity.

## Dispatch loop

Use the [command and proof reference](ledger.md). Successful commands emit JSON on stdout. On nonzero exit inspect stderr and refresh status before deciding whether to retry.

~~~text
read status
if cancelled, stop and reconcile host jobs
if accepted, inspect the actual delivery against the brief
if stale, reconcile affected active claims before repair
if ready, claim one eligible task and refresh capacity before the next claim
for each active claim, consult the receipt before launching or resuming
  packet TASK TOKEN gives the current task specification and input hashes
  RUNNING -> perform work once, collect artifact, submit
  VERIFYING -> refresh packet, inspect exact digest, collect proof, verify
on confirmed defect, fail the claim and diagnose before retrying
when nothing can advance, checkpoint with a concrete blocker
~~~

The coordinator keeps the token. Send only relevant authorized context to each participant.

**Worker message** — “For goal {goal} version {version}, perform {spec.instruction}. Read {inputs} after checking their hashes and use only {approved sources and actions}. Write only {spec.output}. Meet {spec.check} by {deadline}. Return the path, job receipt and unresolved issues.”

**Checker message** — “Inspect {spec.output} at {sha256} against {goal}, {constraints}, {inputs} and {spec.check}. Independently run the check. Return your identity, method, observations, limitations and verdict.” Withhold the author's judgment. Bind the result to the current claim before recording evidence.

Return the plan and host mapping for reuse. Include the actual validation result and distinguish simulated steps from executed ones.
