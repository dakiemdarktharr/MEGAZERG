# Run locally

Use Python 3.10+ and a private project directory. Commands below assume the skill folder is available at skills/megazerg relative to the project. For a user-level installation substitute the actual absolute script and template paths. Copy [example.json](example.json) to plan.json and adapt the goal, task names, ownership and acceptance checks. The numbers are example caps. Editing an unrelated project requires its own goal.

~~~sh
python skills/megazerg/scripts/swarm.py doctor
python skills/megazerg/scripts/swarm.py init plan.json
python skills/megazerg/scripts/swarm.py status
python skills/megazerg/scripts/swarm.py claim schema author
~~~

Add **--run project-id** before the action in all commands when several runs coexist. Keep separate working directories for overlapping mutable outputs. The project-local .swarm directory contains a SQLite file per run. Its last row holds the full state and earlier rows hold what each command replaced. Claims are serialized inside a run. The ready list shows alternatives. A successful claim reserves a worker slot and its optional exclusive lane through verification. Use short alphanumeric identifiers with optional hyphens or underscores. Keep the original working directory for every command.

Substitute the current records.schema.token for CLAIM. Retrieve the assignment before dispatch. Submit only after the worker writes its nonempty file.

~~~sh
python skills/megazerg/scripts/swarm.py packet schema CLAIM
python skills/megazerg/scripts/swarm.py submit schema CLAIM
~~~

The packet includes the absolute deadline in Unix seconds. After submission the same command also returns the submitted digest.

For the example's build task, a RUNNING packet contains these fields (excerpt with abbreviated hashes).

~~~json
{
  "task": "build",
  "status": "RUNNING",
  "inputs": {
    "schema": {"output": "schema.json", "sha256": "a92..."},
    "data": {"output": "rows.csv", "sha256": "b18..."}
  },
  "spec": {"output": "report.html", "needs": ["schema", "data"]},
  "sha256": null
}
~~~

Read each prerequisite digest from `inputs[task_id].sha256`. In VERIFYING, use the top-level `sha256` for the proof and `spec.check` for the exact rubric. The token comes from `records[task_id].token` in the claim response.

The coordinator keeps the claim token private. The checker inspects this exact version and returns their identity, method, observations, limitations and verdict to the coordinator.

The coordinator creates a new proof file, for example proof-1.json. Use task, token, sha256 and check exactly as recorded in the ledger and plan. Record the checker’s findings and verdict faithfully, including any limitations in observed.

~~~json
{
  "task": "schema",
  "token": "CLAIM",
  "sha256": "DIGEST_FROM_SUBMIT",
  "check": "Parse JSON and compare columns to id, name, count in order.",
  "checker": "reviewer-2",
  "method": "Parse the submitted file and compare the columns array",
  "observed": "Record concrete counts, artifacts and limitations here",
  "verdict": "PASS"
}
~~~

~~~sh
python skills/megazerg/scripts/swarm.py verify schema CLAIM proof-1.json
python skills/megazerg/scripts/swarm.py status
~~~

A checker must have a distinct ID. The ledger verifies binding and file consistency. It rejects an observation made up only of success words or an exit status, such as `exit 0` or `all tests passed`, and a file that repeats a key. This is a word list that catches common cases, so the reviewer still judges the wording. It cannot authenticate identities or determine whether a supplied observation is truthful. Retain unique proof files in the workspace. Repeat for each eligible task. Acceptance requires all tasks currently verified. Use a new output or fresh run if an artifact is intentionally replaced. Keep the ledger on a trusted local filesystem.

## Control and recovery

- **pause**, **resume** and **cancel** control dispatch. Cancellation leaves a frozen checkpoint with in-flight claims visible. Stop real jobs via their host and save receipts separately. Wall time continues during pause. Deadline expiry stops new claims. Existing work may finish verification.
- **status** recomputes hashes. Missing files and changes invalidate dependent proofs. `records` is history and can still say VERIFIED for a stale task. Report the current state from `summary`, which shows `STALE (VERIFIED)`, or from `stale`. If a claim survived interruption, inspect the output and current worker state. For completed work continue with the existing token. For confirmed failure run **fail schema CLAIM "reason"**. Never blindly reissue a potentially paid action.
- **repair** requeues stale work after unresolved claims in the affected chain have been reconciled. It stops without changes if a recorded file cannot be read, for example while another program locks it. Invalidation retains consumed attempts. A FAILED node needs explicit investigation. Archive an exhausted run and obtain any required budget update before beginning another.
- **steer new-plan.json** applies a new plan after claims are reconciled. Encode the changed requirement in every directly affected task specification. Changed nodes and consumers reset while independent verified results survive. The original deadline remains. Inspect new resource caps and permissions before steering. Do not bypass retry limits by relabeling the same failure.
- Check the integrated result again before delivery. If no tasks are ready, inspect running jobs, stale files, expired budgets, cancellation and blocked prerequisites. Stop with a precise blocker when nothing can progress.

Run the isolated tests from the repository root with **python -B skills/megazerg/scripts/check.py**. Its receipt covers this skill's own test suite and source files. It has no task, token or submitted digest, so it cannot serve as a proof for `verify`.
