# Unified manager

Create `config.json` with `{}` for detected defaults, or copy `config.example.json` and replace its placeholder models and local paths. The resulting manager profile is shared by GPT and Claude. It offers two ways in:

- **Headless jobs** (`submit`, `start`, `status`, `approvals`). A supervisor model you choose per job runs the job unattended. Each integrated stage lists `checks`; the runner executes them inside the write boundary and feeds failed checks — and blocking independent task-review findings — back to the same worker for up to `auto_fix_rounds` automatic fix rounds (default 2, 0–5), so the supervisor is consulted only when everything passed or the budget is used up; the final review always reaches it. See the [developer guide](../docs/DEVELOPMENT.md#headless-manager) and [`workflow_manager.md`](../workflow_manager.md).
- **Folder worker calls** (`worker …`). Your own session (Orca, Claude Code or Codex) is the manager and dispatches each stage, as described below.

`config.json` holds the default `supervisor` and `failover` (provider, model and effort; all your choice), `standing_grants` and `notify_command`. Headless supervisor launches carry full configuration parity (Stage 5 Task 1c, option A): they load the user's configuration, rules, MCP servers, plugins and hooks exactly as an interactive session would, hold before launch when a required integration is missing or an installed hook is untrusted, and pin the permission surface through `-c` overrides; jobs queued before the change keep the old suppressed launch. See `docs/SANDBOX_NOTES.md` for the boundary and its option-A consequences.

Unconfigured manager and worker roles use the first installed CLI in the order Claude, Codex, Pi, jcode. The reviewer follows the worker. The CLI chooses its own model and effort; jcode retains its fixed `glm-5.3-flash`/`max` identity. Configure a role explicitly to select a model, effort, OCR reviewer or fallback. A resume keeps its recorded identity. See the [developer guide](../docs/DEVELOPMENT.md#the-optional-jcode-worker-runtime) for jcode setup.

The example profile illustrates an explicit worker and fallback; replace its model names and source paths before using it. Omit the roles to use detected defaults. Read [INTEGRATIONS.md](../docs/INTEGRATIONS.md) for the required source/store configuration, setup manifest import, role/skill selection, design holds and fresh review loop. Ponytail and pi-memory are mandatory on integrated Pi calls; the profile's `memory_dir` is granted to workers automatically. Old profiles/jobs retain explicit legacy behavior.

New workers omit `--no-extensions` and use enabled native Pi extensions. Memory/Ponytail native leaf paths also support subdirectories and review snapshots without duplicate loading. Manager-selected Ponytail/Superpowers/ECC skill directories still use explicit `--skill` with normal skill discovery disabled. The MCP proxy is available on implementation/investigation/verification calls and omitted from read-only reviews.

The optional `graphify` profile section enables local code-graph context: the controller prepares one code-only graph per repository scope, main agents query it through bindings, and selected workers get one read-only `graph_query` tool. See [INTEGRATIONS.md](../docs/INTEGRATIONS.md) for configuration, storage and limits.

## As a skill

[`skills/trypulacion/`](../skills/trypulacion/SKILL.md) teaches a Claude Code or Codex agent to act as the manager. Project links belong to setup-dev-repo: it registers the Codex skill per repository by creating `<repo>/.codex/skills/trypulacion` as a link to the installed `harness-released` checkout's `skills/trypulacion`. The harness never creates, repoints or removes that repo-local link. Only for a separately authorized global installation:

```sh
python3 manager/run.py install-skill --scope global [--claude] [--codex] [--dry-run]
```

`uninstall-skill` removes the links. The skill's launcher, `skills/trypulacion/bin/trypulacion`, runs this checkout from any directory, and finds Python 3.12 or newer even where `python3` is older.

## A legacy stage, end to end

This compatibility example uses the old contract intentionally. New integrated stages add `role` and `skills`; use the [interactive skill](../skills/trypulacion/SKILL.md) for their dispatch and independent review sequence.

```sh
python3 manager/run.py worker start --mode legacy --folder "$PWD" --tools read,write,bash --stage - <<'EOF'
{"title": "Add hello script",
 "task": "Create hello.py that prints 'hello'. Run it to verify.",
 "acceptance": "python3 hello.py prints exactly: hello",
 "context": "Optional handoff from earlier stages."}
EOF
python3 manager/run.py worker wait CALL_ID           # loop while it exits 2
python3 manager/run.py worker show CALL_ID --diff --trace 10
```

`--stage` also takes a file. Agent hosts write stages to `.trypulacion/stages/` inside the folder; `worker start` adds `.trypulacion/` to the repository's `.git/info/exclude`, so drafts stay out of `git status` and snapshots.

Run the commands from the repository root of this harness, or use an absolute path to `manager/run.py`.

| Command | Result |
| --- | --- |
| `worker start` | Prints `{"status": "started", "call_id": …}` and exits 0. Exits 3 without running anything when the status is `needs_install`, `worker_drained` or `folder_busy`. `--runtime jcode` selects the optional jcode runtime for this call (a resume keeps the original runtime and refuses to switch). `--review-spec FILE` (integrated mode; loops even with zero rounds), or without it nonempty effective checks — the stage's own, the project's `.trypulacion/checks.json` defaults, or both — while `--fix-rounds` > 0, starts a fix loop: failed checks and blocking review findings resume the same worker up to `--fix-rounds` times (default: the profile's `auto_fix_rounds`) before you are needed again. The result keeps `call_id` and adds `loop_id`; use `loop_id` to wait/show/stop the loop; for feedback resume its latest implementer (`current_call` in the loop record or digest). |
| `worker wait CALL [--timeout 90]` | Exits 0 once the call is `finished`, `failed`, `stopped` or `lost`; exits 2 while it is still running. While it runs, the output adds `activity` (tools running now, and for how long), `attention` (a tool past `tool_attention_seconds`) and `retry_at` (waiting to continue after a dropped connection). `--show` prints the digest instead of JSON once the call or loop has ended. |
| `worker show CALL [--diff] [--trace N] [--json]` | Shows the report, changed files, ignore-rule changes, any failure with its reset time, retries, a `report repair: …` line when the call's one report repair ran (accepted, or attempted without a valid report — manager intervention required), and optionally the full diff and the last tool calls, including any still running. |
| `worker diff CALL [--stat]` | Shows what changed in the folder since the call ended, such as the manager's own edits. |
| `worker stop CALL` | Stops the call, and every command it started. Its partial work is still snapshotted. |
| `worker resume CALL [--note TEXT \| --note-file FILE]` | Continues an ended call's conversation in a new call, with the note as the worker's next message. Use it to continue after a stop or a failure, or to send revision feedback. Refused when the call's one report repair was attempted without producing a valid report: that conversation cannot be continued — inspect the preserved evidence; redoing the work is a deliberate new assignment, never a repair bypass. Answers like `worker start`. |
| `worker review CALL --spec FILE [--final --base-call FIRST]` | Builds snapshot-scoped evidence and starts a fresh read-only integrated reviewer. |
| `worker schema --role ROLE` | Prints the strict version-2 role report schema. |
| `skills list\|inspect [ID] --role manager\|worker` | Shows available expertise without activating it. |
| `worker list [--folder DIR \| --all]` | Lists the calls of the current repository, newest first. |
| `worker prune [--folder DIR] [--older-than DAYS] [--dry-run]` | Deletes the snapshot refs of calls older than the given number of days (default 7). Running calls are always kept. |
| `cleanup ID... [--dry-run]` | Each ID is a worker call, a fix loop (all its calls) or a headless job (all its calls), all in one folder. Deletes exactly the files those calls' reports declared `intermediate` — never files that predate them, `.trypulacion/` (or the former `.agent-manager/`) or `.docs` content, anything outside the folder, or a symlink pointing outside it — and removes their scratch directories. Files a Git ignore rule hides are invisible to the snapshots: a created-but-ignored file appears in no list and is never deleted; a declared ignored file or directory is reported under `skipped` ("not visible to the snapshots"). Every undeclared new file (deliverables included) is only listed under `undeclared`, for the manager to decide. Before deleting it creates the next free numbered `pre-cleanup` ref — create-only, so a concurrent run never moves an earlier one — and prints it: deleted repository files are restorable with `git checkout REF -- PATH` until `worker prune` runs (scratch removal is outside the repository and not restorable). A running call or loop in the folder refuses the run; `--dry-run` prints the exact lists and changes nothing. |
| `graph status [--folder DIR]` | Read-only Graphify availability: enabled/tested version, scope, known bindings and artifacts. Never creates the runtime. |
| `graph prepare [--folder DIR] [--scope REL]` | Controller operation: captures the scope, builds or reuses the code graph, publishes it and writes a binding file. |
| `graph query --binding FILE (--question TEXT \| --seed SYMBOL) [--mode bfs\|dfs] [--depth N]` | Bounded read-only query through an existing binding; prints freshness, sources and coverage. |
| `graph prune [--older-than DAYS] [--dry-run]` | Retention with real deletion: deletes graph artifacts older than DAYS (default 7) that no unfinished job or its archives, no active or recently ended call, no fresh binding and no use within `max(DAYS, 1 hour)` protects; also old dangling bindings, stale build staging, trash leftovers, lock files of deleted graphs and empty scope directories. Nothing outside `.runtime/graphs/` is touched; `--dry-run` prints the exact deletion list. |
| `install --binary B [--package P]` | Runs the fixed installer (`brew install` by default). Run it only after the person approves. |
| `install-hooks [--claude \| --codex] [--dry-run]` | Adds this checkout's hook (session status, edit guard, wait discipline, Git write guard) to `~/.claude/settings.json` and `~/.codex/hooks.json` (default: both). Marker-scoped: only entries this harness generated are added and foreign hooks keep their order; every selected file is prevalidated before the first write (a symlink, invalid JSON or another checkout's hook refuses, changing nothing), an existing file is backed up beside it once, a missing file is created mode 0o600. `--dry-run` prints `would_install`/`already_installed` per file; with `HOME` set to a temporary directory it touches nothing real. A real install ends with the Codex reminder: trust new hooks there with `/hooks`. A user-level setup change — never part of task dispatch. |
| `uninstall-hooks [--claude \| --codex] [--dry-run]` | Removes this checkout's hook entries and only the groups that removal emptied; same prevalidation and backup rules as install. `not_installed` when nothing is there; `--dry-run` prints `would_remove`. |
| `usage [--refresh]` | Shows whether the worker account is usable. `--refresh` spends a few tokens greeting it. |
| `doctor --sandbox [--live]` | Proves the write boundary; JSON report on stdout and one `PASS`/`FAIL` summary line on stderr (login is not verified). Fails only for a missing Git, `sandbox-exec`, or a runtime selected by the resolved roles, a configured fallback or `--runtime`. `--live` adds one cheap call to the worker's model. Also reports the configured worker runtime; with jcode selected, `--sandbox` runs an offline jcode probe (scripted `127.0.0.1` server, dummy key only, outbound denied except `localhost`). |

## Stage presets and project checks

An integrated stage may name a `preset` — `implementer`, `debugger`, `investigator` or `verifier` — filling `role`, `skills` and default tools in one field. Explicit stage `role`/`skills` fields and an explicit nonempty `--tools` list win over the preset's tools (an empty Pi CLI `--tools` string is treated as omitted), unknown names are refused listing the four, and nothing else changes: skill admission, the memory/Ponytail/MCP baselines and the model/effort/runtime rules are exactly those of a stage without one. Supplied headless plans do not use presets.

A repository can also keep default worker checks in `.trypulacion/checks.json` (the former `.agent-manager/checks.json` is read while only it exists): a JSON object `{"checks": ["command", ...]}` under the same bound as stage checks (at most 8 non-empty commands of at most 2000 characters). For implement and verify calls — the role a preset names decides — the project's checks run first, merged with the stage's own without duplicates; investigate calls ignore the project defaults and keep the stage's own checks, while review roles refuse stage checks outright; more than 8 distinct merged commands refuses the launch naming the file, never silently dropping an acceptance check. No sandboxed process can write the repository-root `checks.json`, so a worker cannot edit the commands that judge it. Fix-loop routing reads the same merged list: a stage whose only checks come from the project still starts an automatic loop while `--fix-rounds` is positive (default: the profile's `auto_fix_rounds`), and `--fix-rounds 0` gives a plain checked call.

## What the worker can touch

- **Writes.** The worker writes only inside the folder, its own scratch directory, `~/.pi`, and any `--grant PATH` the person approved. Everything else fails with "Operation not permitted".
- **Git internals.** `.git/hooks` and `.git/config` are never writable.
- **Reads and network.** Both stay fully open.
- **Missing programs.** A stage that needs a missing program should pass `--requires BINARY[:PACKAGE]`. The call is then refused with `needs_install` until the program exists.

See [`docs/SANDBOX_NOTES.md`](../docs/SANDBOX_NOTES.md) for how this was verified.

## Your checkout is never moved

The folder is edited in place, but the harness never changes your HEAD, branch or index. Instead, each call records a `base` and an `after` snapshot commit under `refs/agent-manager/<call>/`. The diff between them includes uncommitted and untracked work, and commits made in between.

**Ignore rules.** Snapshots leave ignored files out. A call that changes the ignore rules is handled like this:
- **Newly ignored.** A file that was in the base snapshot and is still on disk stays in the `after` snapshot even if a new rule now ignores it, so it never reads as deleted.
- **Newly visible.** A file a removed rule reveals shows as added.

`worker show` lists both kinds under "ignore rules changed what git sees". A kept file stays listed in every later snapshot that keeps it, including calls made with `worker resume`.

Only one call runs per repository at a time. Run `worker prune` to delete old snapshot refs.

A call's scratch directory (the worker's `TMPDIR`) is `~/Library/Caches/trypulacion/scratch/<call>/` (the former `agent-manager` cache folder while only it exists); `scratch_dir` in `config.json` moves it. It is kept outside every repository, so that git and other tools searching upward never mistake the worker's temporary files for part of a checkout.

## Kept conversations

The worker's Pi conversation is kept in `session/` inside the call's scratch directory. Two things use it:
- **Automatic retry.** Pi gives up on a dropped connection after three quick retries, about 15 seconds. The call then waits for each delay in `worker_resume_delays` (default 30 s, 2 min, 5 min) and continues the same conversation, up to `call_timeout_seconds` in total. Each retry is listed in the call's `retries`.
- **`worker resume`.** It forks the conversation into a new call, so the worker remembers what it read and did.

The conversation holds file contents and command output, like the call's logs.

**Report-only repair.** Integrated version-2 calls validate the final report strictly (JSON, role schema, consistency). A malformed report triggers exactly one controller-run repair in this same kept conversation — read-only tools (`read`, `grep`, `find`, `ls` plus the Pi memory baseline; jcode keeps the read/search mappings), a write boundary of the call scratch and the mandatory session/memory roots only, the original call id and deadline, one process launch, no new transient-retry or code-fix budget. The controller snapshots the source before and after; any difference blocks acceptance and preserves the work. The repair marker travels with the conversation, so a later `worker resume` (or a fix-loop continuation) never gains a second repair. Legacy and version-1 calls keep the strict failure instead. A missing or unusable kept session never fabricates one: the repair is refused and the failure stands.

A jcode call instead keeps its session file under its per-call `JCODE_HOME/sessions/`, and `worker resume` copies it into the new call's home before continuing with `--resume <session id>`. The runtime is retained: resuming a jcode call as Pi (or the reverse) is refused, because sessions are not portable between runtimes.

## Runtime

Call state lives under `manager/.runtime/calls/<call>/`:

| File | Contents |
| --- | --- |
| `call.json` | The call's specification |
| `status.json` | Live state, report, failure and snapshots; the durable `report_repair` marker (`attempted`, `succeeded`, `validation_error`, `session`, `before_tree`, `after_tree`) and `check_provenance` (the source tree the stage's check batch ran against) when they exist |
| `prompt.txt` | The prompt sent to the worker |
| `report-attempt-0.txt`, `report-attempt-1.txt` | The raw extracted responses of the original run and of the report repair (`response.txt` stays the successfully validated report only) |
| `report-repair-prompt.txt`, `report-repair.sb` | The repair's own prompt and reduced Seatbelt profile; `status.json` keeps its `repair_command` so the original launch evidence is never overwritten |
| `sandbox.sb` | The Seatbelt profile used |
| `stdout.log`, `stderr.log` | Pi's output, every retry included |
| `activity.json` | Tools running now, and when Pi last wrote anything |

Audit events go to `manager/.runtime/events.jsonl`.
