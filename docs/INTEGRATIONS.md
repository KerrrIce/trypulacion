# Superpowers, Ponytail, memory and ECC

The development profile enables `integration_mode: "superpowers"`. New version-2 worker calls discover the enabled native Pi extensions, including the provided pi-mcp-adapter, pi-memory and Ponytail. The main agent assigns selected Ponytail, Superpowers and ECC skills; every delegated model remains Pi/Z.ai `glm-5.3`, `max`. The harness does not install or change plugin settings.

## Setup and configuration

`setup-dev-repo` owns native Claude/Codex Ponytail/Superpowers, project skill links, interactive Pi packages, trust and undo records. Agent-manager reads its version-1 `.dev-repo.json` worker projection without modifying it. The nearest manifest between the explicit job folder and Git root supplies **available** worker ECC directories and the Ponytail source. Worker CWD does not determine setup discovery. Unrelated setup/undo fields are accepted.

The harness profile supplies absolute operator-approved source roots and a separate memory store:

```json
{
  "integration_mode": "superpowers",
  "integration_sources": {
    "ecc": "/provided/ECC",
    "superpowers": "/provided/superpowers",
    "ponytail": "/provided/ponytail",
    "pi_memory": "/provided/pi-memory"
  },
  "memory_dir": "/approved/pi-memory-store"
}
```

The supplied dev profile points to this workstation's existing clones. Setting `memory_dir` authorizes exactly that directory: every integrated Pi start — interactive or headless, they share `WorkerCalls.start` — adds the resolved store to the call's write grants automatically for the worker roles, with no approval prompt, covering the database, WAL/SHM and other SQLite side files. The automatic grant runs the same checks as an explicit `--grant`, and the store still may not overlap the source repository or controller runtime; a store failing those checks stops the call with `needs_setup` (a headless job pauses at `paused_config`). Only the memory directory is automatic — every other write outside the repository still needs approval.

No project manifest means no project ECC choices. Required Ponytail/memory still apply in integrated mode. Malformed manifests and missing required resources fail explicitly. Missing unused optional ECC entries produce catalogue warnings; selecting one fails.

## Available expertise and selection

```sh
python3 manager/run.py skills list --folder /project --role worker
python3 manager/run.py skills list --folder /project --role manager
python3 manager/run.py skills inspect ecc:error-handling --folder /project
```

These commands inspect availability without activating or bundling skills. The main agent can read 13 admitted ECC candidates; workers get only the intersection of the manifest and the initial eight:

- `python-patterns`, `error-handling`, `content-hash-cache-pattern`, `regex-vs-llm-structured-text`
- `security-review`, `agent-security-hardening`, `coding-standards`, `change-impact`

Main-only: `agent-harness-construction`, `contract-first`, `agent-introspection-debugging`, `module-regression`, `ai-regression-testing`. See [admission review](ECC_ADMISSION_REVIEW.md) and the broader [expertise catalogue](ECC_EXPERTISE_CATALOG.md). The 311-skill research inventory is not a runtime allowlist.

All 15 Superpowers workflows are available to the main agent on demand. Pi can receive only `superpowers:test-driven-development`, `superpowers:systematic-debugging`, and `superpowers:verification-before-completion`. Debugging includes the other two as dependencies. Related-skill prose does not authorize expansion, extra model calls, installs or a different test framework.

The main agent may also assign `ponytail:ponytail-review`, `ponytail:ponytail-audit`, `ponytail:ponytail-debt`, `ponytail:ponytail-gain` and `ponytail:ponytail-help`. These helpers are separate from the always-on core rules. Their output belongs inside the role report; gain shows historical benchmark data, not measurements of this job. Task assignments carry through independent task/final reviews; interactive `worker review --skills ...` can override its inherited selection.

An integrated stage extends the old title/task/acceptance/context draft:

```json
{
  "title": "Handle invalid settings",
  "task": "Implement the approved configuration behavior.",
  "acceptance": "Run the existing configuration regression checks.",
  "role": "implement",
  "skills": ["ecc:error-handling", "superpowers:test-driven-development", "ponytail:ponytail-review"]
}
```

Task roles are `investigate`, `implement`, and `verify`; controller-created roles are `task_review` and `final_review`. Empty selections retain Ponytail and memory. `remember`/`recall`, the implementation worker's `mcp` proxy, and required `read` are normalized before the call is recorded. Stored tools, command tools, assignment and display use that effective list. Review roles omit `mcp` as well as write/edit/bash; the adapter may load, but reviewers cannot call its remote tools.

## Native extensions and selected skills

New workers omit `--no-extensions`, so Pi discovers enabled global/user and trusted current-folder extensions. This includes the already-installed pi-mcp-adapter. The harness also supplies the native memory/Ponytail extension leaf paths so they work from a subdirectory or immutable review snapshot. When the project already declares those same paths, Pi deduplicates them. It does not load a second memory implementation or append a second copy of Ponytail's core rules. `PONYTAIL_DEFAULT_MODE=full` sets the native default; normal native session/lifecycle behavior applies.

Workers retain `--no-skills --no-prompt-templates --no-themes --no-context-files --no-approve`. Only selected skill directories are supplied with `--skill`. Explicit extension **files**, rather than entire packages through `-e`, avoid importing their whole skill suites as explicit resources. Keep the Superpowers Pi extension disabled in setup: its `resources_discover` hook can add all its skills despite `--no-skills`. The native Ponytail extension injects its core rules independently; its companion skill files remain selected. Other enabled extensions may contribute their own resources according to Pi's behavior.

Before snapshot/launch, the resolver copies complete skill directories and memory CLI resources into controller-owned `integration-bundles/<hash>/`. `calls/<id>/integrations.json` records source revisions/local-change state, bundle hashes and executable modes, project path/projection/hash, native extension paths, role, available/selected skills, effective tools and store identity. It does not copy database contents or credentials. Relative skill support references remain intact; source symlink escapes and skill-name collisions fail. Native extensions use their installed sources and enabled configuration; they are not frozen inside the skill bundle.

Transient attempts and unchanged resumes reuse pinned skill/CLI bytes. `worker resume CALL --skills ponytail:ponytail-review,ecc:change-impact --tools read,edit,bash` records a changed selection in a new call. A resumed conversation cannot change roles. Source drift in a pinned bundle is a setup failure; changing project links or a source clone does not rewrite an existing bundle. Installed extension changes can affect native calls independently of that bundle.

Version-2 calls use native extension initialization, prompt injection and error behavior; they do not require the old harness-private memory readiness marker. The old memory guard and isolated command policy remain only for already-recorded version-1 calls. Quota greetings still retain `--no-extensions` and remain tool/skill/memory-free. No real MCP server or account is accessed by the fixture tests.

## Interactive and headless orchestration

Native main sessions reuse setup's plugins once and add the [harness action mapping](../agent_harness/resources/harness_mapping.md). Restricted headless Claude/Codex prompts receive pinned full Ponytail, the Superpowers bootstrap, workflow metadata, main ECC metadata and that mapping on every decision/failover. Since Stage 5 Task 1c (option A) the headless supervisor launch itself carries full configuration parity: the user's configuration, rules and MCP servers load as in an interactive session (Codex also loads plugins, hooks, apps and memories; Claude admits one allow rule per configured MCP server), the permission surface stays pinned through `-c` overrides that beat the user's config, and a required integration that is missing or an untrusted installed hook holds the job before launch instead of silently launching less. Skill bodies are read on demand. Neither path uses native child agents.

For interactive review:

```sh
python3 manager/run.py worker review IMPLEMENTER_CALL --spec approved-spec.md
python3 manager/run.py worker review LAST_IMPLEMENTER_CALL --final --base-call FIRST_IMPLEMENTER_CALL --spec approved-spec.md
```

The controller builds a complete bounded evidence package and exports a source snapshot under protected runtime storage. Reviewers get read/grep/find/ls and memory; no write/edit/bash/MCP proxy. Native extensions still load, including memory and Ponytail even when snapshot folders have no setup files. Their source repository and other external write grants are excluded from writable roots. Necessary executable checks and remote MCP work belong to the main agent or an assigned verifier. After waiting, compare the report's exact base/head to the returned evidence range and verify the acceptance checks yourself. Fresh calls include main edits made before review. Further edits require another review.

For headless work:

```sh
python3 manager/run.py submit "Objective" --folder /project --spec approved-spec.md
python3 manager/run.py answer JOB --spec approved-spec.md
python3 manager/run.py answer JOB --text "The user's answer"
```

Intake without an approved specification creates `paused_input` without task calls. `answer --spec` identifies the user's approved design; later context holds accept text. Only user input can clear these holds. `retry` cannot supply an answer. Scheduler quota greetings remain separate metadata operations.

The durable phases are:

```text
plan → worker → task_review → review/main decision → next task
                    ↑                ↓ revise
                    └──── original implementer resume
last accepted task → final_review → final_decision → completed
                                      ↓ findings
                                  final_fix → final_review
```

The reviewer is a fresh conversation on every review. Main-agent acceptance requires both review verdicts passing, passed review checks, no critical/important findings and a substantive handoff. The main agent must run its own acceptance checks. Main edits invalidate review. The first job snapshot precedes planning, so the final cumulative diff also includes planning-time main edits. Final findings get one correction wave; residual findings hold at `paused_review`. Completion releases the repository claim only after the final main decision. Restart and failover retain role, evidence and phase.

Reports are strict version 2 (`report_version: "2"`, role, status, questions, summary, complete, checks, risks; reviews add verdicts, evidence range and findings). Print the exact schema with `worker schema --role task_review`. Malformed reports do not advance a job. `worker show --json` and `worker list` expose role/tools/skills/snapshots.

## Manager-side output routing (Context Mode)

Context Mode ([mksglu/context-mode](https://github.com/mksglu/context-mode), Elastic License 2.0) is the **manager-side** context tool, installed and enabled as a plugin from the local checkout on both manager hosts (Claude `enabledPlugins["context-mode@context-mode"]`, Codex `[plugins."context-mode@context-mode"] enabled = true`; the checkout also backs both marketplaces). Workers keep RTK output filtering (Stage 5 Task 6a): managers get Context Mode and workers get RTK — no output is filtered by both.

**Qualification (all verified offline, no network).** The plugin's MCP server is `context-mode` and its tool inventory (`ctx_execute`, `ctx_batch`, `ctx_index`, `ctx_search`, `ctx_resume`, `ctx_stats`, `ctx_doctor`, `ctx_upgrade`, `ctx_purge`) comes from the checkout's bundled server at commit `157464a3`. The per-host spelling follows each host's naming rule, read from the installed binaries: Claude Code prefixes plugin MCP tools `mcp__plugin_<plugin>_<server>__<tool>` (e.g. `mcp__plugin_context-mode_context-mode__ctx_execute` — the claude binary's own plugin allow rules spell them that way), and codex-cli 0.166.0 keeps standard `mcp__<server>__<tool>` ids for plugin-provided MCP tools (its own usage text). `manager_profile.resolve_profile` reports the component per host and mode — enabled/disabled/missing (a visible line, never an error), plugin source path and commit, the exact tool names, and headless availability: the Codex headless parity launch loads the user's plugins (option A); Claude headless keeps `--restricted`, which ignores the settings files that carry `enabledPlugins`, so the plugin is not available there.

**Guards.** Context Mode's command runners run shell commands the `Bash` matcher never sees, so the installer registers one extra PreToolUse group per host (`hook_install.HOOK_GROUPS`) covering `ctx_execute`/`ctx_batch` under both spellings, and the standalone hook extracts the shell command (`code` for any shell-reaching language; each command of a `commands` batch) and applies the same Git-write and wait guards, exactly as for `Bash`. `ctx_execute`'s language schema is open-ended (`z.enum(EXEC_LANGUAGES).or(z.string())` — any PATH runtime — and a runtime language runs `[runtime, "-c", code]`; src/core/tools/execute.ts at `157464a3`), so the rule is conservative (review 59821c5c09f5): every language except the known non-shell interpreters `javascript`, `typescript` and `python` (case-insensitive, whitespace-trimmed) is treated as shell-reaching — `shell`, the shell family (`sh`, `bash`, `zsh`, `dash`, `ksh`, `fish`), `powershell`, any unknown runtime name, and a missing or non-string language alike. A `ctx_execute` payload in javascript/typescript/python passes the hooks: there the guards are guard rails only, not a boundary — the write sandbox is the boundary. The wait guard exempts a background wait through the tool's own field (Bash's `run_in_background`, Context Mode's `background` boolean, which its schema does carry).

**Boundary unchanged.** Context Mode's tools run in their MCP server process (node), so a host's `Bash` permission/sandbox settings do not apply to them the same way. The harness's own security boundary is unchanged: workers are sandboxed by Seatbelt; a headless Claude supervisor runs under `sandbox-exec -f <profile>` wrapping the whole `claude` process (`providers.CLIProviders.manager_command`), so its whole process tree — including plugin MCP servers — is inside the profile; a headless Codex supervisor's plugin MCP servers run with the user's own permissions, the documented option-A consequence (`agent_manager` confines Codex's own shell/exec tool only). No new approvals, no settings edits.

**Evidence keeps its source.** Harness digests a manager may index (`worker show`, `interactive state`, `maintenance status`) carry a source reference on every evidence line (`[call <id>]`, file path, log path), so a Context Mode search snippet of a single line still names its source; routing rules for managers live in `skills/trypulacion/context.md`.

## Memory (claude-mem, read-only)

**Attribution.** The persistent cross-session memory backend is [claude-mem](https://github.com/thedotmack/claude-mem) by thedotmack, **Apache License 2.0**, installed at version **15.11.1** (Claude Code project plugin `claude-mem@thedotmack`, the Codex plugin enablement in this worktree's `.codex/config.toml`, and the discovered Pi extension `~/.pi/agent/extensions/claude-mem` for implementer/verify workers). It captures and summarizes on its own — its hooks, its observer model on the user's own provider key, its local store under `~/.claude-mem`, cloud sync off.

**Boundary: loopback HTTP from the controller only, reads only.** The harness's entire access surface is `agent_harness/memory.ClaudeMemAdapter`: stdlib-urllib HTTP to loopback only, on the worker port found by claude-mem's own rule (environment `CLAUDE_MEM_WORKER_PORT`, then that one key in `~/.claude-mem/settings.json`, then `37700 + (uid % 100)`). A non-loopback host — claude-mem's own `CLAUDE_MEM_WORKER_HOST` remote-worker setting included — is refused in the one place every default URL is built, before any connection: the adapter refuses to construct, and the health/refusal paths that cannot raise answer `{"status": "unavailable"}` naming the host; HTTP redirects are never followed. Exactly three endpoints are ever called (`GET /api/health`, `GET /api/search`, `POST /api/observations/batch` — an allowlist pinned by test), responses are bounded (64 KiB) and redacted, a zero-result search is a valid empty result (claude-mem answers it with a `{"content": …}` text object), every result is tagged `"source": "claude-mem", "authority": "none"`, timeouts are ≤ 3 s, and a down worker answers `{"status": "unavailable"}` instead of raising. `write` is refused without a single request — the harness never writes claude-mem and never treats its content as authority over controller state. The maintenance sandbox manifest is unchanged: a sandboxed Pi session never gets the worker socket, the port or `~/.claude-mem`; all access goes through the controller-owned bridge, with the project bound from the task (claude-mem's own name for the worktree, so two worktrees stay separate). `manager_profile` reports a `claude_mem` component per host and mode (plugin enablement in the hosts' own configurations, what Pi workers load — implementers yes, reviewers `extension_discovery: false` — worker health and version). One gated read-only live check (`AGENT_MANAGER_LIVE_CLAUDE_MEM=1`, outer host) exercises health and one scoped search against the real worker.

## The optional jcode worker runtime and integrations

The optional jcode runtime (`worker start --runtime jcode`, a profile that selects it, or detection when it is the first installed CLI) runs the fixed `glm-5.3-flash`/`max` identity through the controller-generated `zai-harness` provider profile, with the harness→jcode tool mapping `read→read`, `write→write`, `edit→edit`, `bash→bash` and `grep`/`find`/`ls`→`agentgrep` (reviewers: `read,agentgrep`). Only tested jcode versions (currently `0.99.1`) run; its whole state — `JCODE_HOME`, `JCODE_RUNTIME_DIR`, `TMPDIR`, the pinned `config.toml` — is generated per call inside the call's scratch, the Z.ai key is read from the configured env file only at call start and injected under its configured variable name (never into any artifact), and the real `~/.jcode` is never a writable root. A resume keeps the original runtime; switching runtimes on a resume is refused.

On jcode, selected skills and the Ponytail baseline travel natively in the per-call home (stage B4): the same `SKILL.md` layout is copied into `JCODE_HOME/skills/`, and the Ponytail baseline plus the harness mapping become `JCODE_HOME/prompt-overlay.md` — both mechanisms verified offline in B1. **Pi-memory, `graph_query` and MCP are not available on jcode**: pi-memory and the graph tools are Pi extensions, and MCP exposure to jcode is deferred (the optional B6 stage), so memory or `harness:graphify-query` selections are refused for jcode calls instead of silently degrading.

**Project context caveat (verified offline, B1).** jcode loads project context files from the working directory — `AGENTS.md`, `.jcode/system-prompt.md`, `prompt-overlay.md`, `preferred-tools.md` and `.jcode/skills/` — and there is no switch that disables them; the per-call home is controller-generated, so home-side layers are exactly what the harness pins, while the work directory's own files load by design (as Pi reads repo instructions). A repository's `.jcode/mcp.json` or `.mcp.json` servers still **start as local processes at launch** even with restricted `--tools`; the restricted tool list only keeps the model from calling them. Never claim restricted tools prevent MCP process startup, or that project context files can be disabled: the Seatbelt write/network boundary is the containment.

`doctor` reports the configured default runtime and jcode's binary, version, tested status and key-file existence (stat only — key contents are never read or printed); `doctor --sandbox` with jcode selected adds an offline probe that runs the real jcode against a scripted `127.0.0.1` server with a dummy key and outbound network denied except `localhost`, requiring exit 0, a parsed final answer and one byte-exact permitted tool write.

## Graph context (Graphify)

One controller-built, code-only, local graph per repository scope and indexed corpus. The controller prepares and publishes graphs; agents only query them. Extraction runs offline through the operator-configured interpreter with `GRAPHIFY_BACKEND=none` and provider credentials scrubbed from the child environment, so a build can never become a model call. Tested adapter targets are graphifyy **0.9.92**, **0.9.96** and **0.9.97** (the operator's chosen runtime is 0.9.97; the harness does not manage that installation); any other installed version fails closed with `unsupported_version`, and that allowlist is implementation state, never configuration. A relevant admission difference: 0.9.96 also indexes YAML config files (`.yaml`/`.yml` moved into the parser's code-extension set), so scopes containing YAML get new, larger graphs after an upgrade — graph identity records the admitted extension set, so this never reuses a 0.9.92 artifact. 0.9.97 preserves the admission and record-shape contracts, with per-language extractor fixes; its query-side delta is four new filler stop-words (`get`/`gets`/`got`/`getting`) in question-term filtering (audit: `docs/GRAPHIFY_COMPATIBILITY.md`).

### Configuration and caps

An optional top-level `graphify` profile section; omitted means disabled:

```json
{
  "graphify": {
    "enabled": true,
    "python": "~/.local/share/uv/tools/graphifyy/bin/python"
  }
}
```

`query_budget_tokens` (default 1500, 128–32000), `query_max_bytes` (default 12288, 1024–262144), `build_timeout_seconds` (default 120, 1–3600) and `query_timeout_seconds` (default 10, 1–600) keep their code defaults when omitted. `python` must be an absolute interpreter path; unknown keys and out-of-range caps are configuration errors. Enabling makes graph context available to the manager; worker access stays an explicit skill selection.

### Storage, scope and identity

Published artifacts are immutable once written and live outside every source tree:

```text
<runtime>/graphs/<repository-id>/<scope-id>/<graph-id>/   manifest.json, graph.json, vocabulary.json
<runtime>/graphs/bindings/<binding-id>.json               one binding per preparation/query context
<runtime>/graphs/.staging/                                snapshot exports and build intermediates
<runtime>/graphs/.locks/                                  per-artifact build locks and the prune lock
<runtime>/graphs/.usage/<graph-id>                        last-use stamp of every prepared or reused graph
<runtime>/graphs/.trash/                                  where a prune renames artifacts before removing them
```

Repository locks share the runtime `locks/` directory, so preparation serializes against every other harness call. The graph id hashes the repository id (the Git common dir, so worktrees share artifacts), the scope path, the sorted admitted input manifest, the exclusion policy and the toolchain identity. Two snapshots whose indexed corpus is identical — for example a docs-only change — reuse one artifact while keeping their own exact snapshot/tree bindings.

### What is indexed

Extraction never sees the export itself: it receives a fresh staging copy of exactly the admitted files at their scope-relative paths, so ignore files and exclude configuration cannot influence it. A file is admitted only with a code extension the installed parser indexes (its own `CODE_EXTENSIONS` set, recorded per artifact). Excluded directories (version control, dependency/vendor trees, caches, build output, controller state, generated graphs, `.venv`/`node_modules` and the like), the `.dev-repo.json` setup bookkeeping file, oversized files (over 1 MiB) and symlinks are reported as skipped coverage, never silently dropped. An empty `.svn` marker beside the corpus stops Graphify's ancestor ignore-file walk, so controller staging cannot contribute extraction inputs. Citations stay scope-relative, and code-only builds record zero model usage.

### Main-agent commands

```sh
python3 manager/run.py graph status [--folder DIR]     # read-only availability, scope, bindings, artifacts
python3 manager/run.py graph prepare [--folder DIR] [--scope REL]
python3 manager/run.py graph query --binding FILE (--question TEXT | --seed SYMBOL) [--mode bfs|dfs] [--depth N]
python3 manager/run.py graph prune [--older-than DAYS] [--dry-run]
```

`status` and `query` never create or open the runtime store, and `query` uses the profile's interpreter, never one named in a binding file. `prepare` is the controller operation (claims and locks). `prune` applies the retention rules and deletes without `--dry-run`; the preview and the real run share one decision function, so `--dry-run` prints exactly the deletion list a real run executes.

**Retention rules (expire finished history).** A published graph is protected while any of these hold: a headless job that uses it (its planning `graph` or a pinned `review_retry_graph`) is neither completed nor cancelled; a stage archive naming it belongs to a job that is neither completed nor cancelled (an unknown job is history); a worker call that pinned it is active or ended less than `--older-than` days ago; a binding file for it is newer than the cutoff; or it was prepared or reused within `max(older-than, 1 hour)` — the usage stamp every ready preparation records under its build lock covers the window where `prepare` has released the lock before the caller writes the binding. Everything else older than `--older-than` days (default 7) is deleted. Finished jobs keep their graph ids and digests as an audit record; a query against a deleted graph returns `corrupt_graph` saying the graph was pruned or is missing and should be prepared again, and the next `prepare` rebuilds the identical graph id.

**What a real prune deletes — and how.** Deletable graph artifacts; binding files older than the cutoff that no protecting call/job names (and old bindings whose artifact is already gone); build staging under `graphs/.staging/` older than twice the build timeout; leftover `graphs/.trash/` entries, usage stamps and lock files of vanished graphs (crash recovery); and empty scope/repository directories. Each artifact is renamed into `graphs/.trash/<graph-id>-<uuid>` under its own build lock after re-reading its usage stamp and binding files, re-checked once more after the rename (and restored in place if a new protecting reference appeared), and only then removed with its usage stamp. A prune-wide flock (`graphs/.locks/prune.lock`) makes a concurrent prune report `busy` and delete nothing; lock files are removed only while not held; a per-item `OSError` is reported and the rest continue; symlinks are never followed and every path must resolve inside `<runtime>/graphs/` — nothing outside it is touched. The output lists `status` (`pruned`, `dry_run` or `busy`), what was deleted with the bytes freed, what was kept with the reason, and per-item errors.

### Headless payload behaviour

With graphify enabled, the engine prepares the scope's graph once before initial planning in both workflows and never pauses a job for unavailable graph context: an unavailable status is recorded and reported. Every manager decision payload then carries a compact reference — graph id, snapshot/tree, scope, coverage, the binding and a fixed `query_command` naming the pinned helper `agent_harness/resources/graph_query_helper.py`, runnable from any working directory — or the unavailable status and reason. The graph body and vocabulary never enter the payload, and payloads stay byte-for-byte unchanged when graphify is disabled.

### Selected worker access: `harness:graphify-query`

The harness-owned `harness:graphify-query` skill appears in the worker catalogue only while the profile section is enabled, never for the manager. Selecting it pins the skill, the fixed helper with its exact `agent_harness` module copy and one Pi extension leaf into the integration bundle, and admits exactly one new tool, `graph_query`: bounded neighbourhood queries that accept only a question, seeds, mode, depth and budget — no graph paths, executables or build operations — bound to the call's exact base snapshot before launch. Unselected and legacy calls keep exactly their previous bundle bytes, ids, flags and environment, with no graph tool or prompt. Task/final reviewers keep their read-only surface (read/grep/find/ls plus memory; no write/edit/bash/MCP proxy) plus `graph_query`. A selected call whose graph cannot be prepared is held with `needs_setup` instead of launching without the capability.

### Freshness, pinning and archives

Query results carry `freshness.state`: `matches_working_tree`, `stale_for_working_tree` (the checkout drifted after indexing; results describe the indexed snapshot as baseline navigation), `uncertain`, or `matches_reviewed_snapshot` (an immutable review export). An unchanged resume keeps the original binding, with drift disclosed at query time; a transient review retry reuses its pinned binding while the immutable candidate is unchanged, and a changed candidate gets a fresh binding at the new head. A fresh review always binds its own exact review head. Stage archives keep per-call graph references under `graphs` (plus `job_graph` for the planning graph), and a main decision carries `review_graph` only when the reviewer's binding tree still equals the reviewed candidate.

### Limits

The first release has no incremental extraction (a changed corpus rebuilds), no semantic or document indexing, no watcher, and no performance or token-savings claim. Queries are bounded — question up to 2000 characters, at most 8 seeds, depth 1–4, a hard serialized-response byte cap with truncation at record boundaries and an estimated token budget — and results are navigation hints with source paths and hashes: they never replace source verification, tests or review approval.

### Adding a Graphify version

The tested-version allowlist (`SUPPORTED_GRAPHIFY_VERSIONS` in `agent_harness/graph_adapter.py`) is implementation state: a new graphifyy release joins it only through this checklist, in order.

1. **Get the candidate from a release tag only.** Install the exact released version into a separate throwaway venv under `.test-tmp/` (for example `.test-tmp/graphify-0.9.97/`), never replacing the operator's uv tool install. Never test an `--editable` checkout or an untagged commit: the allowlist matches the distribution's version string, so an untagged build would claim a version it does not have.
2. **Keep the previous version testable.** If the currently supported interpreter may be upgraded in place, build the previous version in its own throwaway venv under `.test-tmp/` from the release tag of the clone, so both can be tested side by side.
3. **Audit the six dependency areas** listed in `docs/GRAPHIFY_COMPATIBILITY.md` (extract CLI path, graph JSON shape, `graphify.serve`/`graphify.affected` privates, ignore-file discovery, `CODE_EXTENSIONS`/admission, side effects and new network/model paths) against the previous version, and record the result there. An unchanged surface needs no adapter branch; a changed one gets an explicit, version-checked branch — never a silent fallback.
4. **Run the real graph tests against every interpreter** with `GRAPHIFY_TEST_PYTHONS` naming each one, for example:

   ```sh
   GRAPHIFY_TEST_PYTHONS="$HOME/.local/share/uv/tools/graphifyy/bin/python:$PWD/.test-tmp/graphify-0.9.92/bin/python" \
     TMPDIR="$PWD/.test-tmp" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 \
     python3 -m unittest tests.test_graph_adapter tests.test_graph_storage tests.test_graph_query \
       tests.test_graph_headless tests.test_graph_pi tests.test_graph_review -v
   ```

   so the real adapter, storage, query, headless and Pi-probe tests each run once per version (as `RealBuildTests_0_9_96`-style classes) — including the ancestor-ignore guard and the no-model-call guard. An untested version must still be refused with `unsupported_version`.
5. **Add the version to `SUPPORTED_GRAPHIFY_VERSIONS`** and update the pinned allowlist test and the docs (this file and the changelog).

0.9.97 was admitted through this checklist in place: the operator's installed uv-tool build was qualified directly (no throwaway venv, nothing installed or changed), with provenance established by byte-identity between the installed package and the clean local checkout plus the upstream `v0.9.97` tag peeling to that exact commit — see `docs/GRAPHIFY_COMPATIBILITY.md`. 0.9.96 was not re-run for that audit (no interpreter remains); its prior audited support stands. Freshly prepared graph bundles carry the current adapter module and hash; existing calls retain their earlier adapter; if its interpreter was upgraded, prepare a fresh binding/call rather than mutating that bundle. No automatic migration exists.

Graphs rebuild automatically after an upgrade: graph identity fingerprints the installed package (version, extension set, dependencies, source digest), so a new version never reuses an old artifact — it builds fresh graphs, and `graph prune` later cleans up the old ones. Upgrading the operator's real install stays a separate, operator-owned step: check out the release tag in the local clone and run `uv tool install --reinstall --python 3.14 ~/Harness/GhClonedTools/graphify` (not `--editable`).

## Independent review backend (Open Code Review, offline core)

The reviewer follows the worker unless configured. `review_backend` can select `"pi"` or `"ocr"` — Open Code Review, when chosen (installed `ocr` v1.13.6, its own provider `z-ai-coding`/`glm-5.3`/`high` configured in `~/.opencodereview/config.json`; its key is separate from the Pi worker account and is never read, printed or recorded — referenced only as "the user's OCR configuration"). Task 8a ships the offline core in `agent_harness/reviewers.py`; Task 8b wires task review, bounded correction and cumulative review to it, and a bounded live canary is separately authorized by the manager.

**Backend selection (Task 8b):** every new review — a fix loop's task review, `worker review [--final]`, and the headless task and cumulative reviews — reads `cfg.review_backend` once at creation and records it (`backend: "pi"|"ocr"` on the loop record, `review_backend` on the job record and the review call's spec). Resumed, retried and repaired work keeps its recorded backend even if the profile flips; a fresh stage's next review reads the setting again. With `ocr` no Pi reviewer call is created: `worker review` runs the OCR review synchronously under the controller deadline and records the result as a review record under `calls/` (its `report` is the version-1 result itself), so `worker show` and `interactive accept --review` read it like any review. The controller deadline wraps OCR's own `--timeout` with a grace (a binary that ignores its budget still cannot hang the controller), and the declared `ocr_token_budget` is passed as `--max-tokens-budget` — a token cap, never a guaranteed dollar cap. The raw run record and the normalized result are stored beside the evidence package as `<ident>.ocr-run.json` / `<ident>.ocr-result.json`. Credentials stay by reference: the user's OCR configuration is byte-copied into the scratch home for the binary and never read, printed or recorded. Gate semantics: complete + full coverage + passing quality + no critical/important finding passes; blocking findings feed back to the implementer exactly like Pi findings under the same round limits; an incomplete result is a hold (the loop ends `needs_manager`, the headless decision cannot approve). Specification acceptance is never synthesized from OCR — interactive managers record it with `interactive accept --stage ID --review CALL` (tied to the reviewed tree, refused on a mismatch), headless jobs record it in the main decision. `contract.read_review_result` is the one backend-dispatched adapter both readers use; legacy Pi version-2 reports stay readable unchanged.

`prepare_ocr_review` builds a scratch Git repository whose synthetic parent chain carries exactly the evidence package's base and head trees (OCR's `--from/--to` uses merge-base semantics, so it is never pointed at the user's repository, whose HEAD/index/refs are never touched), records the scratch-commit → snapshot mapping, writes the approved spec, task and controller check evidence as the background file, pins a sanitized effective identity (binary realpath + version, provider/model/effort, the merged rule file's hash, tools hash or embedded) and proves the reviewed file set with `ocr review --preview` — a missing, excluded or extra changed file blocks the run with a reason. Every run carries a scratch rule file whose `include` covers every path (`{"include": ["**/*"]}`, merged with a configured `ocr_rule_file` — its content kept, its `include` extended; the user's file never modified) passed with `--rule` to both the preview and the run: OCR's default path exclusions otherwise drop changed test files (`default_path`), which with TDD would block nearly every review; only a file still excluded after that rule (an explicit user `exclude`, a binary OCR cannot review) blocks, with its reason. `run_ocr_review` executes the pinned review with `--format json --audience agent`, session storage inside the scratch (OCR resolves its state from `$HOME` — there is no flag or dedicated environment variable — so `HOME` points at the scratch; the user's `~/.opencodereview/sessions` is never used), the user's configuration byte-copied into that scratch home for the binary, no `OCR_LLM_*` overrides or telemetry, under a controller deadline (`--max-tokens-budget` caps tokens, never dollars). The embedded review toolset is read-only (`code_search`, `file_read`, `file_read_diff`, `file_find`, plus `code_comment`/`task_done` reporting), so the review cannot edit sources or post remotely; `ocr delegate` is never used for reviewing.

`normalize_ocr_result` produces the version-1 OCR review result — exactly `backend`, `model`, `reviewed_base`, `reviewed_head`, `reviewed_tree`, `complete`, `coverage`, `findings`, `quality_verdict`, `artifacts`, `failure` — mapping OCR's `critical/high/medium/low` onto `critical/important/minor/minor`, rejecting malformed findings and line ranges, holding unknown completeness (exit zero with an empty comment list proves nothing), recording budget/timeout/run failures per file, and invalidating a review whose tree differs from the current package head. There is no specification verdict: OCR findings never fabricate spec acceptance, which stays a separate manager acceptance record tied to the reviewed tree. Legacy Pi version-2 reports stay readable unchanged. The qualified OCR shapes (preview JSON, result fields, comment schema, severities, toolset, the `$HOME` session rule) are recorded in `tests/fixtures/ocr/QUALIFICATION.md`.

## Compatibility and validation

Profiles without `integration_mode` remain legacy. Jobs/calls without a workflow/policy field remain legacy even after a profile changes. Old stage drafts normalize with default `role=implement`, `skills=[]` for new integrated jobs. `worker start --mode legacy` is an intentional compatibility option, not an automatic fallback for missing baselines. Existing running calls are not rewritten. Global Codex installation requires explicit `install-skill --codex --scope global`; normal project skill visibility belongs to setup.

The deterministic tests use fake provider CLIs, actual Seatbelt, the supplied Pi loader, and pinned upstream memory against fixture stores. Keep all fixtures in dev and run the suite with the one documented command from the README Tests section (outer host only; `TMPDIR` is never overridden):

```sh
mkdir -p .test-tmp
env -u AGENT_MANAGER_JOB PATH="$(dirname "$(python3.14 -c 'import sys; print(sys.executable)')"):$PATH" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 python3.14 -m unittest discover -s tests -v
```

Native-host plugin behavior and real model adherence still need a separately authorized live smoke test. No promotion, global link change, project setup edit or real memory-store write is part of these tests. The sandbox keeps reads/network open and assumes a trusted workstation; skill text does not add external tools or new authority.
