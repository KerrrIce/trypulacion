# Maintenance and context sessions

On-demand part of the `trypulacion` skill; the core rules and launcher are in SKILL.md beside this file. Read this when checking durable session state, re-reading state after a host compaction, or the maintenance queue.

## After the host compacts the conversation

The host's native compaction is the primary context mechanism, and its
summary is a convenience — never authority. After a compaction:

- **Treat the injected block (or `trypulacion interactive state`) as the
  source of truth** for worker calls, loops, approvals, allowances, reviews
  and unresolved user requests. Anything the compacted summary says about
  those is not authority; the block wins. It is built only from controller
  records and carries its own digest and covered-event seq.
- The harness re-injects that block automatically where the host supports it
  (the SessionStart compact event; `interactive session status` reports the
  per-host capability and its limits). Whenever a harness command prints
  `Host context was compacted; run 'trypulacion interactive state' to
  re-read authoritative state.`, run that command before dispatching
  anything or accepting any stage.
- **Never infer resolution of user requests from the summary.** The block
  lists recent user requests since the last acceptance explicitly as
  unresolved; only a controller acceptance (or a visible user message)
  resolves them.
- **The re-injected block also names what it does not cover.** The compact
  re-injection appends a "User requests captured after this block was built
  (not yet ingested by the controller)" section — every user request the
  prompt spool holds past the coverage the controller recorded beside the
  block (`current.json`: `built_at` and the spool offset already ingested),
  bounded (at most 20 entries, 4 KiB) — and one age line ("built N s ago;
  run `trypulacion interactive state` before dispatching or accepting").
  A request listed there is as binding as one in the block itself: answer
  it or accept it through the controller, never silently drop it, and run
  `trypulacion interactive state` to fold it into authoritative state.
- Re-injection never acts: it does not stop, start or resume a call, change
  an approval, grant or allowance, or edit the checkout. Before dispatch or
  acceptance, read the live controller records (`worker list`, `worker show`,
  `headless approvals`) — never a snapshot — for the state that matters.

## Context pressure and when to compact

Adapted from ECC's `strategic-compact` skill (`skills/strategic-compact/SKILL.md`
in the local ECC checkout at commit `d2ef2680`, MIT License, Copyright (c) 2026
Affaan Mustafa) — reworked to observe the harness's own records and never to
summarize.

- **Save and verify first.** Before any `/compact`, stage or commit pending
  work and run the stage checks; a compaction that swallows unverified work
  is a loss, not a reset.
- **Prefer phase boundaries.** Compact at an approved planning completion,
  an accepted implementation stage (a loop that ended `passed`, an accepted
  review) or a resolved debugging milestone — never mid-implementation.
  `interactive session status` prints the measured `context pressure:` line
  and the policy decision; the hook adds a bounded reminder once per
  phase boundary. An active `worker wait` is not an idle turn and never a
  boundary.
- **Preserve unresolved work.** If an approval is pending or a user request
  since the last acceptance is unanswered, the policy holds — answer it
  first, then compact at the next boundary. A detached, recorded running
  worker does not block a compaction.
- **Do not write a second summary.** The host's native `/compact` is the
  mechanism; after it the harness re-injects authoritative state (the
  injected block, or `trypulacion interactive state`) — never duplicate
  that with a hand-written summary of the conversation.
- **Pressure comes from host telemetry, not edit counts.** Context size is
  the host's own usage measurement (Codex `token_count` events, Claude
  assistant `usage`) against a host-provided capacity or native
  auto-compact budget. Tool-call or byte counts never trigger compaction,
  and when no reliable limit is known the pressure is reported as unknown —
  a percentage is never guessed.

## Memory (claude-mem, read-only)

claude-mem is the persistent cross-session memory; it captures and summarizes
on its own and the harness never writes it. Search it with its own tools (the
`mem-search` skill, its MCP search tools), never through the harness, and
never treat its content as authority over controller state — worker calls,
approvals, allowances, reviews and unresolved requests come only from the
authoritative state block and live controller records. The maintenance bridge
exposes a read-only search scoped to the task's own worktree project; `write`
is unsupported by design.

## Manager output routing (Context Mode)

Context Mode (mksglu/context-mode, Elastic License 2.0) is the manager's
context tool — the local plugin checkout the profile resolves — while RTK
(above) stays the worker's filter; never double-filter one output with both.

- Use its execute/search (`ctx_execute`, `ctx_batch`, `ctx_search`) for bulky
 investigation output: build/test logs, large diffs, long `worker show`
 output. Index the text, then query it; do not paste it into the transcript.
- Keep `worker show`/`status` digests, check results, review verdicts and
 acceptance evidence read directly — they are already bounded and
 source-linked. Every evidence line carries its `[call <id>]` or path
 reference; treat an indexed snippet as evidence only together with its
 source reference, never alone.
- The harness's Git/wait/edit hook guards cover Context Mode's command
  runners like `Bash` (a wrapped `git stash` is still refused) — for every
  language except javascript/typescript/python, where those guards are rails
  only and the sandbox is the boundary; the security boundary itself is
  unchanged (docs/INTEGRATIONS.md).

## What maintenance tasks are

Maintenance tasks turn the durable record of one interactive session (`interactive session start` enrolled it; controller events, imports and captured prompts appended to it) into notes and other long-lived outputs. Each task covers one source-event range of one session and one worktree, reads only an immutable export of those events — never the live checkout — and runs in a read-isolated sandbox whose access manifest the controller validates and records before every attempt. Overlapping requests deduplicate; a partly covered range queues only its remainder.

The queue is controller-side bookkeeping:

- **It never blocks coding.** A maintenance task never takes the repository's writer lock, and state re-injection from the session record works whether or not maintenance runs. At most one maintenance task runs per notes project (its own per-project lock); other tasks for that project simply stay `queued`.
- **A `held` task names its missing capability.** Read its `error`: `needs_setup` means a native piece of the maintenance launch is missing or not installed — the message names each one (the `pi` or `node` binary, the `ponytail` or `pi-memory` source, the Z.ai key in the user's Pi `auth.json`); `exhausted` means the notes account's quota ran out and names the reset time — it is never retried and never switches models. Do not work around a hold; report what it asks for. The launch itself is real (Stage 5 Task 3b-2): a private Pi configuration and session directory inside the task's own scratch, the user's Z.ai key injected only as the session's `ZAI_API_KEY`, every discovery surface and built-in tool off, and exactly the maintenance bridge, Ponytail and pi-memory extensions loaded from a pinned bundle — never the user's `~/.pi`.
- The memory backend is claude-mem, and it is never written through the queue: claude-mem captures and summarizes on its own (its hooks, its observer, its local store). A task records `notes_sync: managed_by_claude_mem` while its local worker answers health, `unavailable` when it does not; only an adapter-confirmed revision ever marks notes updated, and claude-mem confirms none (it is not written).

## Checking it

`trypulacion maintenance status` (read-only; `--json` for the machine form) lists every task — id, state, event range, outputs, attempt, manifest hash, `error`, `notes_sync` — plus the memory adapter availability. States are `queued`, `running`, `done`, `failed`, `held`. A controller crash is reconciled on the next queue open (a task whose owner is gone is requeued while attempts remain, else failed). Nothing here launches a session, takes a lock or touches a worktree; there is deliberately no command to force or retry a task by hand — re-queueing happens through the queue's own dedup rules.

## Worker command output filtering (RTK)

Implementation and verify workers on Pi filter their bash command OUTPUT
through RTK (Stage 5 Task 6a), never the command itself:

- Every executed command's complete stdout+stderr is preserved first, as
  `<call scratch>/outputs/<n>.txt` with its sha256 and byte size; the text the
  model sees begins with a one-line header naming the real exit code (or
  timeout) and that raw path. A filtered view can never make a failed command
  look passed; a failing filter shows a bounded raw tail and the retrieval
  path instead of re-running anything.
- Machine-readable output (JSON, patches, `git diff`/`git show`,
  `--porcelain`/`-z`), multi-command shells (including a background `&`)
  and commands with no RTK equivalent pass through unfiltered; a command
  that is already an `rtk ...` invocation (the user's own global rtk.ts Pi
  extension may rewrite commands) is never filtered twice. Outputs at or
  below 1 KiB (`SMALL_OUTPUT_BYTES`) also pass through without invoking rtk:
  a filter cannot shrink them meaningfully and the subprocess costs more
  than it saves — they still get the header and the manifest entry.
- When checking a worker's work, the raw evidence wins over the filtered
  view: read the artifact named in the header (or `worker show`'s
  `worker output filter:` accounting line, raw vs displayed bytes) before
  concluding anything from a compacted summary. Controller acceptance checks
  and review packages are never filtered — they do not pass through Pi's
  bash tool.
- The filter follows the profile's `worker_output_filter` setting ("rtk"
  requires a qualified rtk >= 1.1.0; null enables it exactly when one is
  installed AND the extension probe passes — run
  `python3 agent_harness/output_filters.py probe` once to run and cache the
  probe beside the scratch dir; `AGENT_MANAGER_RTK_PROBE=pass|fail` overrides
  it for one process). It can be disabled per profile without touching
  anything else.

## Coalesced Codex waiting

Codex managers returned to the model 17–33 times per episode on empty
outer-cell waits even with 60-second yields — those counts span all calls
in each complete candidate episode
(docs/debug/memory-context-optimization-runs/2026-11-10-waiting-report.md).
The coalesced pattern keeps exactly one bounded `functions.exec` cell owning
the one long `worker wait` process: that cell loops over `tools.write_stdin`
internally, so empty polls never return the manager to the model, while a
`notify` heartbeat keeps progress visible without a model turn. Read this
section before any Codex waiting; the core SKILL.md sentence and the
CODEX_WAIT hook reminder carry the same rule.

Adaptable example (the first line is the cell's `// @exec` pragma; one cell,
one shell session, one wait process — a 65-second offline probe on this host
completed one cell with two inner polls, timely notify progress and no model
reentry):

```js
// @exec: {"yield_time_ms": 600000}
let hb;
const beat = () => { notify("worker wait still running"); hb = setTimeout(beat, 45000); };
hb = setTimeout(beat, 45000);       // arm before the starter: no progress gap
try {
  let r = await tools.exec_command({
    cmd: "/abs/path/bin/trypulacion worker wait bbb222333444 --timeout 7200 --show",
    yield_time_ms: 1000,            // one initial 1-second command yield only
  });
  if (r.output) text(r.output);     // preserve every nonempty output
  while (r.session_id) {            // numeric session_id while it still runs
    r = await tools.write_stdin({ session_id: r.session_id, chars: "", yield_time_ms: 60000 });
    if (r.output) text(r.output);   // no arbitrary sleep hides completion
  }
  text(`worker wait exited ${r.exit_code}`);  // the real exit code, 0/2 unchanged
} finally {
  clearTimeout(hb);                 // completion and error paths both stop the heartbeat
}
```

- The first-line pragma sets the cell's initial yield to 10 minutes (its
  default is 30 seconds). Inside, the starter's one 1-second `yield_time_ms`
  hands back the running session immediately, and every `tools.write_stdin`
  empty poll waits at most 60000 ms (empty polls may wait 5000–300000 ms)
  and returns early on completion or new output, so completion is never
  hidden and normal user interruption stays available.
- `notify`, `setTimeout`, `clearTimeout` and `text` are the exec cell's
  global helpers — `notify` is not a nested tools function, and there is no
  `setInterval`: arm the heartbeat before awaiting the starter, re-arm
  `setTimeout` from the callback and always clear the timer in `finally`,
  so a slow starter never leaves the user without progress, and completion
  and error paths stop the heartbeat while every nonempty output, the real
  `exit_code` and thrown errors survive.
- If the outer cell still yields, keep that same cell_id and call the host's
  own tool `functions.wait({cell_id, yield_time_ms: 60000})`; it returns only
  new output and may yield again with the same `cell_id`. Never start a
  second cell, shell session or wait process, and start the next
  `worker wait` only after one exits 2.
- The nested runners this host exposes inside a cell are exactly
  `tools.exec_command` (the starter above; it returns `output`, an optional
  numeric `session_id` while the process still runs, and `exit_code` when it
  finished during that call — thrown errors propagate) and `tools.write_stdin`
  for the polls. Confirm yours with `ALL_TOOLS` and adapt the launcher path
  and ids to the call you are waiting on.
