# Headless manager workflow

How the headless manager (`manager/`, `agent_harness/engine.py`) runs a job, end to end. The interactive skill follows the same stage loop, with the agent session as manager; see `skills/trypulacion/SKILL.md`.

| Role | Who |
| --- | --- |
| Supervisor | The configured manager, or the first installed CLI in the order Claude, Codex, Pi, jcode with its own default model and effort |
| Failover | An optional configured supervisor on another account. It is used while the job's own supervisor account is drained, unless the job is `--pinned` |
| Worker | Configured role, or the first installed CLI in order Claude, Codex, Pi, jcode with CLI-default model and effort. jcode keeps `glm-5.3-flash`/`max`; a resume keeps the original runtime. Fallbacks are opt-in. |

## Integrated workflow

The development profile uses `workflow=superpowers` for new jobs. [INTEGRATIONS.md](docs/INTEGRATIONS.md) is the configuration and policy reference. Intake pins a user-approved specification (`submit --spec`), or records `paused_input`. `answer --spec` supplies approved design; `answer --text` resolves later context questions. `retry` cannot replace user input.

The controller captures the original job snapshot, plans roles/skills, dispatches the implementer, runs the stage's `checks`, and when they pass — or their fix budget is used up — dispatches a fresh independent task reviewer. Failed checks and blocking task-review findings go back to the same worker conversation as automatic fix rounds, up to `auto_fix_rounds` per stage (default 2, allowed 0–5); only when the review is green or the budget is used up does the main agent verify and decide. A stage lists the check commands that prove its acceptance (at most eight, each a short string); strict V2 supplied plans require `checks` (`[]` is allowed) and the legacy schema is unchanged. A correction resumes the original implementer; its next review is fresh. Reviewers use immutable exported sources with no repository writes or unrestricted shell, while memory retains its exact write grant. Blocking findings, failing verdicts/checks, missing handoff or stale source prevent acceptance. Main edits trigger review of the new snapshot. The final review always reaches the main agent.

After the last task, a fresh cumulative reviewer examines the whole job, including planning-time edits. The main agent performs final acceptance. At most one final correction wave precedes another cumulative review; residual findings hold at `paused_review`. Only final acceptance releases the repository claim. Role/skills, pinned sources, approved design, evidence packages, reports and phase survive restart and failover. Review failures never dispatch an implementer by mistake.

New Pi tasks use native Ponytail full and pi-memory, with effective `remember`/`recall` tools; implementation roles also receive the installed MCP adapter's `mcp` proxy. Extension discovery remains on, while selected Ponytail/Superpowers/ECC guidance is passed explicitly and pinned. Reviewers omit MCP from their read-only tool list. Source/setup failures produce `needs_setup` or `paused_config`; the profile's memory directory is granted automatically, so a memory failure is configuration, never a missing approval. Quota greetings remain isolated and integration-free. Native main sessions reuse setup's plugins; restricted headless decisions receive explicit pinned equivalents and the harness mapping. Already-recorded v1 calls retain their earlier guarded/isolated extension policy.

With the optional `graphify` profile section enabled, the controller prepares the job scope's code graph once, before initial planning. Every decision payload then carries its compact reference and fixed query command, or the recorded unavailable status; a review decision also carries `review_graph` when the reviewer's binding still matches the reviewed candidate, and accepted stage archives keep the calls' graph references under `graphs` plus the job planning graph under `job_graph`. See [INTEGRATIONS.md](docs/INTEGRATIONS.md) for configuration, worker selection and limits.

The phase reference below describes **legacy jobs**, which retain their existing policy when the profile changes. Usage gating, locks, approvals and durability remain shared by both workflows.

## 1. Intake: `submit`

1. **Folder and claim.** The folder must be inside a Git repository. Uncommitted work is fine; it is captured in the first snapshot. A repository already claimed by another active job is refused.
2. **Model check.** The chosen supervisor, and its failover, are greeted at their chosen effort. A model or effort the account cannot use is refused now. A drained account is accepted; the job will wait.
3. **Usage timer.** The worker is greeted, account windows are read, and the usage timer is armed, exactly as on a scheduler wake.
4. **Record.** The job is recorded at `phase=plan`, or `phase=worker` with `--plan`, and claims its repository.

## 2. Scheduler: `run`, `run --watch`, `start`

One process owns a runtime at a time (`.runtime/runner.lock`). `start` runs `run --watch` in the background, and `stop` ends it with SIGTERM.

Each wake:

```
greet worker + read usage → arm timer → inspect jobs → apply controls → resolve approvals → gate → advance
```

- **Order.** The timer is armed before any job is read.
- **One step per job.** Each wake advances each runnable job one step.
- **Worker calls.** These run detached. A running call is polled every 5 seconds, and other jobs keep moving meanwhile.
- **One-shot runs.** `run` without `--watch` returns once nothing can advance and no worker call is running.

## 3. The usage gate

A job may run only while:
- the worker's account (Z.ai) is usable, **and**
- at least one supervisor account it may use is usable.

**Where usage is known from:**
- **Z.ai** publishes no endpoint, so the wake greeting and the worker's own calls are its only usage reports.
- **Codex** is read from its account endpoint.
- **Claude** windows come from the `rate_limit_event` of every Claude call. A cheap Haiku greeting bootstraps one when no current reset is known.

The armed timer is one of:

| Kind | When | Fires at |
| --- | --- | --- |
| `usage_reset` | A job is held by drained accounts | The earliest moment any held job could run again |
| `usage_poll` | Nothing is blocking | The next known reset; housekeeping only |
| `quota_discovery_retry` | A drained account has no reported reset | `quota_retry_seconds` later; never a fabricated reset |

The gate does not apply in two cases:
- the `accept` phase, which is local bookkeeping;
- a worker call already running.

## 4. Job phases

```mermaid
flowchart TD
    Q[queued] --> P[plan]
    Q -->|--plan| W
    P -->|stages| W[worker]
    W -->|call finished| R[review]
    R -->|approve| A[accept]
    R -->|revise| W
    R -->|replan| W
    R -->|revision limit| PR[paused_review]
    A -->|more stages| W
    A -->|last stage| D[completed]
```

Every manager decision is a call to the job's supervisor, or to its failover, in the folder, inside the boundary.
- **Tools.** It may read, run commands and tests, edit, commit, branch, and make copies in the job's copies directory.
- **Decisions.** Its answer is a strictly validated JSON decision.
- **Permission requests.** Its `permission_requests` go to the approvals queue.

### plan
The manager sees the objective and the file listing. With the optional `graphify` section enabled, the scope's code graph is prepared once before this decision (both workflows), and the payload carries its reference or unavailable status. It returns stages, each with:
- `title`, `task` and `acceptance`;
- `worker_tools`, `required_tools` and `worker_cwd`.

### worker
1. **Dispatch.** A detached, sandboxed GLM-5.3 call starts with exactly the granted tools, in `worker_cwd`, with writable paths = the job's copies directory, approved paths and the automatically granted memory directory. On the optional jcode runtime the same dispatch runs `glm-5.3-flash`/`max` with the mapped tools (`grep`/`find`/`ls` become `agentgrep`), its whole state isolated in the call's scratch, and no memory/graph/MCP tools.
2. **Snapshots.** The call records `base` and `after` snapshots. The first call of a stage fixes the stage base.
   - Every snapshot continues the job's previous one, so a file a new ignore rule hides stays in the snapshots while it is on disk, instead of reading as deleted.
3. **Missing executables** become install requests. A package in `standing_grants` installs without asking.
4. **Checks and automatic fixes.** After a complete report, the runner executes the stage's `checks` inside the same write boundary, storing each exit code and the tail of its output. Failing checks (or a blocking task review, while budget remains) resume the same implementer with the failures as feedback, up to `auto_fix_rounds` rounds (default 2, 0–5); the manager is consulted only on green or when the budget is used up.
5. **Failures.**
   - A drained worker pauses the job until its reset.
   - A dropped connection is first retried inside the call, continuing the worker's kept conversation (`worker_resume_delays`).
   - Transient failures that outlast those retries, and lost runners, back off and retry with a new call.

### review
The manager examines four things:
- the worker's report;
- the diff from the stage base;
- `ignore_changes`: files an ignore-rule change hid (still on disk) or revealed (existed before);
- the tail of the worker's trace.

The stage's checks have already run inside the boundary; their results travel with the evidence, and the manager re-runs one only to settle a specific doubt.

**Outer-host-only checks.** Tests that need real nested `sandbox-exec` or `ps` cannot run inside any harness sandbox: they skip with a reason starting `OUTER-HOST-ONLY:`, and the worker must report each one under `checks` as `passed: false` with evidence `not run: needs outer host` — such a skip is never a pass. The headless supervisor is sandboxed too (same write boundary), so a headless job can never verify these checks itself: it accepts them only as explicit not-run items, and the suite is rerun on the outer host — outside any sandbox, by the person or interactive session driving the harness — before final acceptance.

After the call, the folder is snapshotted again. Any edits the manager made itself become part of the stage, recorded as `supervisor_edited`.

| Verdict | Effect |
| --- | --- |
| `approve` | Needs a handoff and a diff within `DIFF_REVIEW_LIMIT`; otherwise it counts as `revise` |
| `revise` | Concrete feedback, plus new tools and executables for the retry |
| `replan` | `remaining_stages` replaces this stage and every later one |

### accept
1. **Archive.** The stage goes to `.runtime/stages/<job>/NNN.json`, including the calls' graph references (`graphs`, plus `job_graph` when the job prepared one).
2. **Ref.** `refs/agent-manager/<job>/stage-NNN` marks the accepted snapshot.
3. **Handoff.** The handoff becomes the job's memory.
4. **Completion.** After the last stage the job is `completed`, and its repository claim is released. The harness never commits on your branch.

## 5. Approvals

| Request | Approved means |
| --- | --- |
| `install` (binary, package) | The runner installs it with the fixed `tool_install_command` (argv only, no shell) |
| `write_outside` (path) | The path joins the job's writable paths, for the supervisor and the worker |

**Refused at once:**
- unusable names;
- grants that are too broad (`/`, your home directory) or overlap a harness runtime.

**Decisions:**
- **Approved at once:** standing grants.
- **Everything else** waits in `paused_approval` until `approve` or `deny`.
- The next manager decision sees every outcome as `approvals`. Each boundary refusal reaches the manager as `boundary_denials`.

## 6. Stop conditions

| Status | Cause | Resumes |
| --- | --- | --- |
| `paused_usage` | Worker, or all allowed supervisors, drained | Automatically, at the earliest usable reset |
| `paused_reset_unknown` | Drained with no reported reset | Automatically, once metadata or `set-reset` arrives |
| `paused_transient` | Transport failure, lost runner, busy repository | Automatically, with backoff (up to 5 attempts) |
| `paused_approval` | Requests wait for the user | Automatically, once every request is decided |
| `paused_review` | Revision limit reached | Operator `retry` |
| `paused_tools` | An approved install did not provide the executable | Operator `retry` |
| `paused_input` | Approved design or user context is missing | User `answer JOB --spec FILE` or `--text TEXT` |
| `paused_config` | A required integration/source/store is unavailable | Correct setup/authority, then operator `retry` |
| `paused_error` | Invalid decision, Git or auth failure | Operator `retry` |
| `paused_manual` | `pause JOB`, or a stopped worker call | Operator `retry` |
| `adopted` | `adopt JOB`: an interactive session took over | Operator `release` |
| `cancelled` / `completed` | Done | — |

`notify_command` hears about `paused_approval`, `paused_error`, `paused_review`, `paused_config` and `paused_tools`.

## 7. Durability

SQLite (WAL, `synchronous=FULL`) is authoritative for jobs, usage, timer, approvals and events, and `events.jsonl` is a replayable export.
- **Model calls:** every model call keeps its prompt, command, sandbox profile and logs.
- **Worker calls:** each runs detached and records its own state, so a restarted runner resumes polling it. Partial work is always snapshotted.
- **Sleep:** the Python timer cannot wake a sleeping Mac. A resumed process reconciles deadlines within 60 seconds.
