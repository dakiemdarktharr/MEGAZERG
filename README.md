# MEGAZERG

[MEGAZERG](skills/megazerg/SKILL.md) helps an AI agent divide a project into tasks, assign each output to one owner and verify the result before dependent work begins. A local SQLite ledger keeps track of claims, attempts and evidence across interruptions.

[Workflow](#workflow) · [Task verification](#2-verify-each-output) · [Recovery](#3-recover-or-change-direction) · [Start a project](#start-a-project)

## Give this to your agent

~~~text
Use https://github.com/dakiemdarktharr/MEGAZERG for this project.
Read skills/megazerg/SKILL.md and references/workflow.md inside the skill.
Map my brief to a custom plan and bind it to the tools you actually have.
Validate the graph before dispatch. For design-only requests stop after the dry run.
Use MEGAZERG to plan dependencies, coordinate the work and verify the deliverables.
Report what passed, what was skipped and what remains unresolved.
My brief is [replace this with your goal, constraints and deliverables].
~~~

## Design a custom workflow

Start with the [harness guide](skills/megazerg/references/workflow.md). It covers branching, integration, bounded experiments, host capabilities and the messages sent to workers and reviewers. A harness without skill discovery can load the Markdown directly. The sample inventory report and migration audit illustrate two different graphs.

~~~sh
python skills/megazerg/scripts/swarm.py validate skills/megazerg/references/example.json
~~~

This prints roots, dependency order and the final task without creating a run. During execution, use `packet TASK TOKEN` after a claim to retrieve its instructions and verified input hashes. The coordinator retains credentials and claim tokens.

## Install

Copy the complete [megazerg directory](skills/megazerg) into your agent’s skills folder. For Codex the default location is ~/.codex/skills/megazerg/. Preserve local edits if a copy already exists. Restart the client to discover the skill.

Your agent host supplies the model and worker APIs. If the host has no worker support, the agent can run tasks sequentially. The ledger uses the Python 3.10+ standard library and runs locally.

## Check the installation

Run these commands at the repository root.

~~~sh
python skills/megazerg/scripts/swarm.py doctor
python -B skills/megazerg/scripts/check.py
~~~

The check command discovers the suite in `skills/megazerg/tests` and compares it with the test IDs declared in [required.json](skills/megazerg/tests/required.json). It prints a JSON receipt with the discovered, executed, passed, failed, skipped and expected-failure counts, the outcome of every test and a digest of the skill files. When several cases share an ID, the counts include each case and the outcomes map retains the worst result for that ID. Every discovered case must be accounted for. The exit code is nonzero when no test ran, a declared test is missing or did not pass, or a discovered test is not declared. The tests run in a child process, so a test that ends the process early also fails the check. The symlink test may skip on systems that do not permit symlinks. Add `--no-skips` to reject that skip too. CI does.

For plain test output run `python -B -m unittest discover -s skills/megazerg/tests -v`. Discovery from the repository root finds no tests and Python 3.10 and 3.11 still exit with 0 in that case.

## Workflow

The **orchestrator** interprets the brief, assigns workers through the host and reviews the integrated result. The **ledger** validates the plan, reserves work and checks that evidence still matches the files. Each command reads or updates one run. The orchestrator decides when to call the next command.

### Parallel work at a glance

The [example plan](skills/megazerg/references/example.json) has two worker slots, three attempts per task and a 45-minute deadline. The two initial tasks own different files. Only one task at a time can use the shared preview lane.

```mermaid
flowchart TD
    Start(["Orchestrator reads the brief"]) --> A["Worker A · schema"]
    Start --> B["Worker B · data"]
    A --> AC["Check schema.json against the field list"]
    B --> BC["Check rows.csv against source records"]
    AC -->|VERIFIED| Join{"Both inputs current?"}
    BC -->|VERIFIED| Join
    Join -->|Yes| Build["build · generate and check report.html"]
    Join -->|No| Repair["Resolve the affected branch"]
    Repair --> Join
    Build -->|VERIFIED| QA["accept · reopen the report and verify delivery.md"]
    QA -->|VERIFIED| Done(["Check status and report the result"])
    classDef worker fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    classDef pass fill:#d1fae5,stroke:#059669,color:#064e3b
    classDef issue fill:#ffedd5,stroke:#ea580c,color:#7c2d12
    class A,B,Build worker
    class Done pass
    class Repair issue
```

Each arrow marked **VERIFIED** represents a separate review. If the data changes after integration, its hash no longer matches. The ledger marks the data, build and final review stale. `records` keeps the earlier `VERIFIED` status as history, so read `summary`, where the same tasks show `STALE (VERIFIED)`. The verified schema stays valid.

### 1. Plan and dispatch

Start with the result a reviewer should be able to observe. Give every task one output path, a concrete check and a list of prerequisites. Make the integration task depend on every required branch.

```mermaid
flowchart TD
    Brief(["Brief and acceptance criteria"]) --> Tools["doctor · inspect local tools"]
    Tools --> Plan["Define tasks, dependencies and limits"]
    Plan --> Init{"init · valid plan?"}
    Init -->|No| Fix["Fix cycles, paths or limits"]
    Fix --> Plan
    Init -->|Yes| State["status · refresh hashes and readiness"]
    State --> Done{"accepted?"}
    Done -->|Yes| Final["Reopen the integrated result"]
    Final --> Report(["Report checks, files and limitations"])
    Done -->|No| Ready{"Any ready tasks?"}
    Ready -->|Yes| Claim["claim · reserve a slot and optional lane"]
    Claim --> Work["Host runs the task and arranges review"]
    Work --> State
    Ready -->|No| Inspect["Check active jobs, stale files and run limits"]
    Inspect -->|Progress possible| State
    Inspect -->|Blocked| Stop(["Record the blocker and checkpoint"])
    classDef host fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    classDef ledger fill:#ede9fe,stroke:#7c3aed,color:#4c1d95
    classDef finish fill:#d1fae5,stroke:#059669,color:#064e3b
    class Plan,Work,Final,Inspect,Fix host
    class Tools,Init,State,Claim ledger
    class Report finish
```

**Parallel work.** With two slots, two independent tasks can run together. If both name the same exclusive `lane`, one waits until the other leaves review. Each successful `claim` consumes an attempt and returns a token. Read `status` again after each claim because the ready list shows candidates that may compete for the same resource.

**Completion.** The ledger returns `accepted: true` only when every task is `VERIFIED`, every recorded output and proof is current, and the run is not cancelled. If the final inspection reveals a gap, report it and reopen the affected work before declaring success.

### 2. Verify each output

```mermaid
flowchart TD
    Pending(["PENDING"]) -->|claim| Run["RUNNING · worker owns the output"]
    Run -->|submit| Review["VERIFYING · record the output hash"]
    Review --> Test{"Independent check passes?"}
    Test -->|Yes| Proof["Checker records method and observations"]
    Proof --> Verify{"verify · proof matches?"}
    Verify -->|Yes| Pass(["VERIFIED · release slot and lane"])
    Verify -->|Invalid proof| Correct["Correct evidence for this attempt"]
    Correct --> Test
    Run -->|Confirmed failure| Fail["fail · record the reason"]
    Test -->|Defect confirmed| Fail
    Test -->|Inconclusive| Hold["Keep the claim open and investigate"]
    Hold --> Test
    Fail --> Limit{"Attempts left?"}
    Limit -->|Yes| Pending
    Limit -->|No| Failed(["FAILED · investigate before restarting"])
    classDef active fill:#ede9fe,stroke:#7c3aed,color:#4c1d95
    classDef success fill:#d1fae5,stroke:#059669,color:#064e3b
    classDef issue fill:#ffedd5,stroke:#ea580c,color:#7c2d12
    class Run,Review active
    class Pass success
    class Hold,Fail,Failed issue
```

The checker inspects the exact file submitted. A [proof document](skills/megazerg/references/ledger.md) must match the task, token, SHA-256 digest and planned check. It must include a distinct checker ID, a method, observations and a `PASS` verdict. An exit status or a phrase such as “all tests passed” is not an observation and is rejected. The orchestrator is responsible for the checker's independence and the accuracy of the observations.

A rejected `verify` leaves the claim in `VERIFYING`. Correct a paperwork error using the same token. If the artifact itself failed, use `fail` and diagnose the defect before claiming another attempt. A new claim gets a new token and needs fresh evidence.

### 3. Recover or change direction

After an interruption, inspect the host's job records before repeating an action. Use the original working directory and run ID. A missing or modified file can invalidate every task that depends on it.

```mermaid
flowchart TD
    Start(["status · compare ledger and actual files"]) --> Cause{"What changed?"}
    Cause -->|Worker interrupted| Job{"Host confirms outcome?"}
    Job -->|Completed| Continue["Continue submit or verify with original token"]
    Job -->|Failed| Fail["fail · record the confirmed failure"]
    Job -->|Unknown| Wait(["Hold the claim and check receipts"])
    Cause -->|Stale output or proof| Resolve["Resolve active claims in the affected chain"]
    Resolve --> Repair["repair · preserve attempts and requeue eligible tasks"]
    Cause -->|New requirements| Pause["pause · stop new claims"]
    Pause --> Clear["Reconcile active claims"]
    Clear --> Change["Update affected task specifications"]
    Change --> Steer["steer · reset changed tasks and their consumers"]
    Steer --> Resume["resume · keep the original deadline"]
    Continue --> Status(["status · reassess the run"])
    Fail --> Status
    Repair --> Status
    Resume --> Status
    classDef control fill:#ede9fe,stroke:#7c3aed,color:#4c1d95
    classDef hold fill:#ffedd5,stroke:#ea580c,color:#7c2d12
    class Repair,Pause,Steer,Resume control
    class Wait hold
```

| Control | Effect |
| --- | --- |
| `pause` and `resume` | Pause blocks new claims. The clock keeps running. Existing claims can still finish verification, even after the deadline. |
| `repair` | Requeue stale tasks and downstream consumers. Exhausted tasks become `FAILED`. |
| `steer revised.json` | Apply a revised plan after all claims are resolved. Keep independent results and increment the plan version. Encode new requirements in the affected tasks. |
| `cancel` | Freeze the run permanently. The host must stop actual jobs separately. Keep receipts for any work already in flight. |

## Start a project

Adapt the [example plan](skills/megazerg/references/example.json) to your deliverables. Set task dependencies, output paths, checks and resource limits before starting a run. The [ledger guide](skills/megazerg/references/ledger.md) walks through claiming tasks, submitting work and verifying evidence. See [operating modes](skills/megazerg/references/modes.md) for review and bounded experiments.

To inspect a fresh example without launching workers, run the following once at the repository root. It creates `.swarm/demo.sqlite` and starts the example's deadline. Reuse the second command to inspect it later.

~~~sh
python skills/megazerg/scripts/swarm.py --run demo init skills/megazerg/references/example.json
python skills/megazerg/scripts/swarm.py --run demo status
~~~

Look for two entries in `ready`. After workers complete both tasks and reviewers verify their outputs, the integration task becomes eligible. The final review depends on that integrated output. Use a separate run ID and private working directory for your own project.
