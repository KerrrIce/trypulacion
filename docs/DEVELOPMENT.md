# trypulacion — the developer guide

The repository README introduces the project for new users; this document is the full developer guide (it was the repository README before item 7a). See [the README](../README.md) for requirements and a quickstart.

A manager plans coding work and examines the results; the configured worker does the implementation, directly in your folder. There are two ways to run it, and both share one core:

| Mode | Who manages | How it runs |
| --- | --- | --- |
| **Interactive skill** (`skills/trypulacion/`) | The Claude Code or Codex agent you are talking to, for example in Orca, with the model and thinking level you set on it | While the session lives; each worker call runs detached and survives the session |
| **Headless manager** (`manager/`) | A supervisor model you choose per job: Claude or Codex, any model and effort your account accepts | Unattended; waits out usage limits and fails over to the other provider unless the job is pinned |

**The worker is the configured worker** (item 8b): the `roles` section of `manager/config.json` names the runtime, model and effort for each role — manager, worker and reviewer. Unconfigured manager and worker roles select the first installed CLI in the order Claude, Codex, Pi, jcode. The reviewer follows the worker. Model and effort are left to the CLI and recorded as null (CLI default); any accepted model and effort may be configured instead. OCR and fallbacks are opt-in. Efforts: the manager's is free-form (whatever the supervisor account accepts, like the old `supervisor` key); the worker's and reviewer's are the harness's preset thinking levels (`low`, `medium`, `high`, `xhigh`, `max`; OCR's presets are `low`/`medium`/`high`). A `fallback` may be configured for each role and must use a different account. Set `roles.worker.fallback` or `roles.reviewer.fallback` to an object with `runtime`, `model`, and `effort` (and `provider` when needed). While the primary account is drained, new calls use that role's fallback identity; review calls retain their read-only boundary. A drained fallback remains held. A resume keeps its recorded identity. A `--runtime` override selecting a different runtime uses its fixed identity when it has one (as jcode does); otherwise it requires that runtime as the role's fallback and uses its model and effort. The manager fallback is the headless failover. Old keys (`supervisor`, `failover`, `worker_*`, `worker_runtime`, `review_backend`, `ocr_*`) are still read and mapped; a `roles` key wins per key. `config show [--folder DIR]` prints each effective role value and the file it came from, and every call records the roles it resolved in its `call.json`.

Legacy `ocr_model` or `ocr_effort` settings select OCR when no `review_backend` is specified, preserving existing profiles.

**A project may configure its own roles** in `<project>/.trypulacion/config.json` (the former `.agent-manager/config.json` is read while only it exists) — a file that may set only `roles`, is read by the controller when a call starts, and is read-only for workers (the worker sandbox denies writes to it). Resolution order per role and per key: a command-line flag (for example `worker start --runtime`) > the project file > the global file > the built-in default, so a project that sets only `roles.worker.fallback` changes nothing else. Binary paths, grants, `memory_dir` and `notify_command` stay global-only.

**An optional second worker runtime exists: jcode** (pinned to the tested `0.99.1`). It is selected when it is the first installed CLI or when the profile or a call explicitly selects it. A jcode worker keeps its own fixed identity — `glm-5.3-flash` at `max` thinking — separate from the Pi worker's `glm-5.3`. See [the jcode runtime](#the-optional-jcode-worker-runtime) below and [`docs/JCODE_WORKER_NOTES.md`](JCODE_WORKER_NOTES.md).

The development profile integrates Superpowers across the main agent and Pi workers. Ponytail is required on both; Pi tasks also require pi-memory. The main agent assigns selected ECC/Superpowers task skills, then receives fresh task and final reviews before acceptance. See [integration configuration and workflow](INTEGRATIONS.md). Existing legacy jobs keep their recorded behavior.

New workers allow native extension discovery, including the installed pi-mcp-adapter, pi-memory and Ponytail. The main agent can select Ponytail helper skills alongside Superpowers/ECC. Implementation workers receive MCP's `mcp` proxy; read-only reviewers keep it disabled. Quota probes remain extension-free.

How the sandbox was verified on this machine is in [`docs/SANDBOX_NOTES.md`](SANDBOX_NOTES.md); the design history lives in the working checkout's private `.docs/` notes, which are not distributed with the repository.

## Setup

Requires:
- macOS (the sandbox uses Seatbelt), Python 3.12+ and Git;
- the `codex`, `claude` and `pi` CLIs, authenticated;
- optionally, `jcode` 0.99.1 (a tested-version pin, like Graphify) with a Z.ai key file — only when you select the jcode worker runtime.

No Python packages or API keys are needed. Authenticate with `codex login` and `claude auth login`, and configure Z.ai in Pi: `pi --list-models glm` must show `zai/glm-5.3`.

```sh
python3 manager/run.py doctor --sandbox        # dependencies and the write boundary
```

`doctor` also reports the configured worker runtime and, for jcode, its resolved binary, version, tested status and whether the key file exists — its contents are never read or printed. With `--sandbox` and jcode selected as the profile's default runtime, doctor additionally runs an offline jcode probe: a real jcode run against a scripted server on `127.0.0.1`, a dummy key only, outbound network denied except `localhost`, one permitted tool write checked byte-exactly. An unavailable optional jcode never fails an unchanged Pi-only profile; a selected-but-broken jcode fails doctor with instructions.

**Checkout setup.** Copy `manager/config.example.json` to `manager/config.json`, then replace its example model and source paths, or remove the example roles and sources to use detected defaults. The example is tracked; your profile is ignored.

**Profile resolution (item 7b).** One resolver (`agent_harness.paths`, used by `python -m agent_harness`, `manager/run.py`, the `trypulacion` console script (`agent-manager` is its deprecated alias) and the skill launcher) decides the profile directory when `--home` is not given: an explicit `--home` always wins; then `TRYPULACION_HOME` (the former `AGENT_MANAGER_HOME` while it is unset — `doctor` names which one was used); then this checkout's `manager/` when it holds a config.json; otherwise `~/.config/trypulacion/` (created by `init`) with runtime state under `~/.local/state/trypulacion/`, the `pipx install .` route. While a new folder does not exist and the former `agent-manager` one does, the former is used and `doctor` prints one line on how to rename it; nothing is moved automatically. Runtime state is resolved in the same one place (`paths.state_root`): `<home>/.runtime` for every profile, the XDG state root for the user-home profile. `doctor` reports which profile and state directory are in use and why (`profile_location`), and when the checkout profile is the one in use it names the move — copy `config.json` to `~/.config/trypulacion/` — doing nothing automatically; `manager/config.json` is local and ignored by Git. Detached runners, fix loops and resumed calls keep passing `--home` explicitly, so a job keeps the profile it started with. The standalone host hook (`skills/trypulacion/bin/trypulacion-hook`) resolves the profile and its state root the same way (duplicated in standard-library code because it may not import `agent_harness`; pinned against the resolver by `tests.test_hooks.HookProfileResolutionTests`), so its guards, SessionStart status, enrollment markers and prompt spool follow the resolved profile — never a pinned checkout.

Project setup and skill visibility in the original development environment belong to an external tool, `setup-dev-repo` — the maintainer's local provisioning setup, not part of this repository; the harness only reads the `.dev-repo.json` manifest it leaves beside a project, without changing setup. For a checkout cloned from GitHub, the explicit, user-level route is `install-skill --scope global`; it writes Claude/Codex global links. Configure the existing plugin source paths in `manager/config.json`; the profile's `memory_dir` is granted to workers automatically.

**Optional host hooks.** `install-hooks` writes this checkout's guard hook into `~/.claude/settings.json` and `~/.codex/hooks.json`; `uninstall-hooks` removes it (each takes `--claude`/`--codex` — the default is both — plus `--pi` to install the same guard as Pi's user extension (`~/.pi/agent/extensions/trypulacion.js`; a former `agent-manager.js` of this harness is replaced) and `--jcode` for jcode's pre-tool hook (`~/.jcode/config.toml`), and it needs your explicit authorization). Only the harness's own marked entries are ever touched — foreign hooks keep their order — every selected file is prevalidated before the first write (a symlinked or hardlinked file, an unparseable file, or another checkout's hook, refuses with nothing changed), a settings file that changed after the installer's preflight read is refused rather than overwritten, an existing file is backed up beside it, and `--dry-run` reports what would change; `uninstall-hooks` refuses — never silently skips — when it finds another checkout's marked hook, so you uninstall from that checkout first; with `HOME` set to a temporary directory the dry run touches nothing real. Codex applies new hooks only after you trust them with `/hooks`. The hook is a guard rail beside the sandbox, never a replacement for it: it reports active calls at session start, denies edit tools while a worker call or fix loop runs in that repository, denies accidental Git writes in any repository the harness manages, and its Git opt-in prefix `AGENT_MANAGER_GIT_OK=1 ` is only for Git writes you explicitly asked for. The hook script itself resolves the profile directory and its state root the same way `agent_harness.paths` does (item 7b) — AGENT_MANAGER_HOME, the checkout's `manager/` while it holds a config.json, then the user's home — so its guards, status, enrollment markers and prompt spool watch the launcher's profile when both resolve the same environment and checkout; an explicit `--home` on the launcher is not passed to the hook; `tests.test_hooks.HookProfileResolutionTests` pins that parity against the resolver itself.

## The folder and its boundary

Jobs edit the folder **in place**: the folder where the session started, or `--folder`, inside a Git repository.

- **Inside the folder,** the manager may read, run commands and tests, edit, commit, branch, and make copies to merge back.
- **Outside it,** any write and any tool install needs your explicit approval.
- **The harness never moves your HEAD, branch or index.** Every worker call records `base` and `after` snapshot commits under `refs/agent-manager/`, and diffs compare those snapshots. `worker prune` deletes old ones.

Sandboxed processes may write only inside the folder, their scratch directory, the job's copies directory and paths you approved. `.git/hooks`, `.git/config` and every harness runtime stay read-only, even inside the folder. Reads and the whole network stay open. Each process is confined like this:

| Process | Confinement |
| --- | --- |
| Worker (Pi) | macOS `sandbox-exec` |
| Worker (jcode, optional) | `sandbox-exec`; no `~/.pi` or `~/.jcode` write access — all state lives in the call's scratch |
| Claude supervisor | `sandbox-exec`, with `--restricted` file tools |
| Codex supervisor | Codex's native permission profile |

A supervisor whose `CODEX_HOME` or `CLAUDE_CONFIG_DIR` points inside Orca's private data folder is refused at launch with a message naming the variable and the path, because the sandbox makes that folder unreadable; `doctor` reports the same finding for both variables. See [`docs/SANDBOX_NOTES.md`](SANDBOX_NOTES.md).

Interactive managers are confined by their host's own permission surface. Orca starts Claude Code or Codex agents as a chat or a terminal (`orca agent launch --surface chat|terminal`); its CLI exposes no permission-mode flag, and permission or trust prompts appear in that surface, where the person answers them (Orca refuses a prompt with `agent_prompt_blocked` while such a menu is showing). A plain Claude Code or Codex terminal keeps its own asking modes; never choose a bypass mode anywhere.

This is an accident boundary on a trusted workstation, not protection from hostile code.

## The optional jcode worker runtime

jcode is a worker CLI selected when it is the first installed CLI or explicitly configured; `worker start --runtime jcode` selects it per call, and a resume keeps the original call's runtime (sessions are not portable between runtimes, so switching runtime on a resume is refused).

- **Fixed identity.** A jcode worker always runs `glm-5.3-flash` at `max` thinking through the generated `zai-harness` provider profile — separate from the Pi worker's `glm-5.3`/`max`, and not configurable per profile.
- **Version pin.** Only jcode `0.99.1` is a tested worker version. Worker launches use `--no-update`; a different installed version is refused with `needs_setup` until qualified.
- **Profile section** (`manager/config.json`, all four keys optional with documented defaults — binary `jcode`, key file `~/.config/jcode/zai.env`, variable `ZHIPU_API_KEY`, endpoint `https://api.z.ai/api/coding/paas/v4`):

  ```json
  "jcode": {"bin": "jcode", "env_file": "~/.config/jcode/zai.env",
             "api_key_env": "ZHIPU_API_KEY", "base_url": "https://api.z.ai/api/coding/paas/v4"}
  ```

- **Isolated scratch and key source.** Every call gets a fresh `JCODE_HOME`, `JCODE_RUNTIME_DIR` and `TMPDIR` inside the call's scratch, with a controller-generated `config.toml` whose hash is pinned in the call spec. The controller reads the key from the configured env file only when a call is about to start and passes it to the child under the fixed private variable `HARNESS_ZAI_KEY` (the configured variable name selects only the source entry); the controller does not serialize it into the config, call spec or launch command. The real `~/.jcode` is never written.
- **Tool mapping.** `read→read`, `write→write`, `edit→edit`, `bash→bash`, `grep→agentgrep`, and `find`/`ls→agentgrep`'s file-discovery mode; reviewers get `read,agentgrep`. No `mcp`, `swarm`, `browser`, `webfetch`, `memory` or similar tool is ever admitted on jcode.
- **Integrations.** Selected skills and the Ponytail baseline travel in the per-call `JCODE_HOME` (jcode's native skill and prompt-overlay formats). Pi-memory, `graph_query` and MCP are **not available** on jcode: pi-memory and graph tools are Pi extensions, and MCP exposure is deferred (a small harness MCP server is the optional B6 stage), so memory/graph selections are refused for jcode calls.
- **Project context caveat (verified offline, B1).** jcode reads project context files from the working directory — `AGENTS.md`, `.jcode/system-prompt.md`, `prompt-overlay.md`, `preferred-tools.md`, `.jcode/skills/` — and there is no switch that disables them. A repo's `.jcode/mcp.json` or `.mcp.json` servers **still start as local processes at launch** even with restricted `--tools`; the model just cannot call them. The write/network sandbox boundary is the containment — restricted tools do not prevent MCP process startup, and project context files cannot be turned off.
- **Doctor.** `doctor` reports the default runtime plus jcode's binary, version, tested status and key-file existence (stat only); `doctor --sandbox` with jcode selected adds the offline localhost-only probe described above.

See [`docs/JCODE_WORKER_NOTES.md`](JCODE_WORKER_NOTES.md) for the offline qualification evidence.

## Headless manager

```sh
python3 manager/run.py submit "Objective with acceptance criteria" --folder /path/to/folder \
    --spec approved-spec.md [--supervisor claude|codex --model M --effort E] \
    [--failover provider:model:effort | --pinned] [--plan stages.json]
python3 manager/run.py start                    # background runner; `stop` ends it
python3 manager/run.py status                   # jobs, timer, pending approvals
python3 manager/run.py logs --tail 30
python3 manager/run.py docs init [--folder DIR]  # .docs/<type>/ working documents with their own Git repository
python3 manager/run.py docs commit [--job ID]   # commit them; a finished job commits them itself
```

- **Working documents.** Plans, specs, debug notes, reports, reviews and handoffs live in the project's `.docs/<type>/`, versioned by a private Git repository inside `.docs` and ignored by the code repository (`.git/info/exclude`, never a tracked `.gitignore`). `docs commit` never pushes and never touches the code repository; a job's completion commits them with the job id, and a failed docs commit is only an event. Each document states the commit it was written against.

- **Supervisors and failover.** The default supervisor and failover come from the manager role of `manager/config.json` (the old `supervisor`/`failover` keys still map into it). Both are yours to choose, and nothing is pinned. `submit` greets each chosen model at its chosen effort, so an unusable model is refused before the job is queued.
- **Job lifecycle.** An integrated job moves through `plan → (worker → fresh task review → main decision)* → final review → final decision`.
  - The supervisor works in the folder with tools, and may make small fixes itself.
  - It can revise a stage or replan the rest.
  - After `max_revisions` the job holds at `paused_review`.
  - Without `--spec`, intake holds at `paused_input`; supply the user's approved design with `answer JOB --spec FILE`. Context holds use `answer JOB --text TEXT`.
  - Reviewers are read-only; main edits invalidate their review. Final findings get one correction wave.
  - **Strict reports, one repair.** Every role report is strictly validated; one malformed final report gets a single controller-run report-only repair in the original conversation (read-only tools, compared source tree, original deadline). An interrupted or already-spent repair, or a missing kept session, pauses the job for you; it is never retried or silently re-dispatched.
  - **Codex launch preflight.** A Codex supervisor launches only after an offline metadata check confirms its `code_mode_host` execution backend; a failure is a configuration error with no fallback provider, model or wider permissions. Metadata is not proof of live tool execution — that is the separately authorized live qualification.
- **One job per repository.** Each repository is claimed by at most one headless job. Interactive worker calls there get `folder_busy` until you `adopt` the job; `release` hands it back.
- **Operator commands.** `pause`, `retry`, `cancel`, `switch JOB --supervisor … --model … --effort …`, `adopt` and `release` apply at once when no runner is busy, or otherwise at the next scheduler boundary.

**Approvals.** The supervisor asks for writes outside the folder, and for installs, through `permission_requests`. A missing executable needed by a stage becomes a request too.
- The job waits in `paused_approval` until you decide:
  - `approvals` lists pending requests.
  - `approve ID [--remember]` approves one.
  - `deny ID --note "why"` refuses it.
- `--remember` adds the package or path to `standing_grants` for every job.
- Neither the worker nor a supervisor can decide approvals: the runtime is read-only to both, and `approve` refuses to run inside a job.
- Set `notify_command` (an argv list) to hear about jobs that wait for you.

**Usage gate.** A job runs only while the worker's account and at least one of its supervisors' accounts are usable.
- **On each wake,** the manager:
  1. greets the Pi worker identity's model on Z.ai (the only report of the account's window; the greeting always uses the Pi identity's model, and a jcode worker shares the same Z.ai account, so its window is reported the same way);
  2. reads the Codex account endpoint, and Claude's `rate_limit_event`;
  3. arms the timer at the earliest moment a held job could run.
- **Failover** moves a job's next decision to the other configured supervisor when its own account is drained.
- **Unknown resets.** A drained account whose reset is unknown gets a labelled metadata retry, never a fabricated reset.
- **Manual resets.** `set-reset --worker|--claude|--codex '…'` sets a reset by hand. Naive times use the configured timezone.

## Interactive skill

[`skills/trypulacion/SKILL.md`](../skills/trypulacion/SKILL.md) teaches the agent the manager workflow.

- **Workflow:** the agent writes role/skill stage files, starts and waits for implementation, runs `worker review CALL --spec FILE` in a fresh read-only conversation, then verifies and decides itself. Final cumulative review uses `--final --base-call FIRST_CALL`.
- **Presets and project checks:** a stage's `preset` field (`implementer`, `debugger`, `investigator`, `verifier`) fills role, skills and default tools at once; explicit `role`/`skills` fields win, and an explicit nonempty `--tools` list overrides the preset's tools — an empty Pi CLI `--tools` string is treated as omitted. A repository-root `.trypulacion/checks.json` (write-protected in the sandbox; the former `.agent-manager/checks.json` while only it exists) holds default checks that implement and verify stages run first, merged with the stage's own without duplicates — more than eight distinct merged commands refuses the launch instead of truncating. Project-only checks still start an automatic fix loop while fix rounds are positive; `--fix-rounds 0` keeps a plain checked call.
- **Revising and pausing:** `worker resume CALL --note "…"` continues the worker's own conversation, after a stop, a failure, or with revision feedback.
- **Hung commands:** a tool that runs too long is flagged in `worker wait`, so the agent can stop it.
- **Permissions:** it asks you before writing outside the folder or installing anything.
- **Handoff:** it can hand its plan to the headless manager with `submit --plan`.

Without the skill, the same commands are `python3 manager/run.py worker start|wait|show|diff|stop|resume|list|prune` plus `python3 manager/run.py cleanup ID... [--dry-run]` (removes the intermediate files the calls' reports declared, restorably, and their scratch). See [`manager/README.md`](../manager/README.md).

## Persistence

| Path | Purpose |
| --- | --- |
| `manager/.runtime/state.sqlite3` | Jobs, usage state, timer, approvals and audit events (WAL, `synchronous=FULL`) |
| `manager/.runtime/events.jsonl` | Audit export, repaired after an interrupted write |
| `manager/.runtime/calls/<id>/` | Every model call: prompt, command, sandbox profile, logs, raw report attempts and status (including any report-repair evidence) |
| `manager/.runtime/stages/<job>/` | Archived stages: report, review, snapshots |
| `~/.local/state/trypulacion/` | The same `.runtime` layout for an installed copy whose profile is `~/.config/trypulacion/` (item 7b; the former `agent-manager` folders while only they exist) |
| `~/Library/Caches/trypulacion/` | Scratch (`TMPDIR`) and copies directories, outside every repository (the former `agent-manager` folder while only it exists) |

Worker calls recover at least once:
- Partial work is snapshotted.
- A restarted runner keeps polling a call that is still running.
- A dropped connection is retried within the worker's own kept conversation (`worker_resume_delays`).
- A final report that fails strict validation gets exactly one report-only repair in the same conversation — read-only tools, scratch/session-only writes, the original deadline — with the raw responses (`report-attempt-0.txt`/`report-attempt-1.txt`), the repair prompt/profile/argv and a durable `report_repair` marker kept in the call directory. A missing session, an interrupted repair or an already-spent repair needs the manager: it is never retried and never becomes a new implementation run.

Review packages carry controller-run check evidence with provenance: each entry names the source tree its check batch ran against, and only a tree equal to the reviewed candidate counts as proof for that candidate — older-tree results stay historical, a batch that changed the source proves nothing, and absent provenance is unknown, never success. A plain-text `.patch` sibling beside each package keeps diff hunks readable.

Nothing is pushed, merged or published.

## Tests

One command, run on the outer host — never inside a worker or supervisor sandbox, where nested Seatbelt and process inspection are denied and worker-boundary skips are expected (recorded in a private `.docs/issues/004` note of the working checkout, not part of the repository). The same command works unchanged from the parent checkout and from an Orca worktree; every path is `$PWD`-relative:

```sh
mkdir -p .test-tmp
env -u AGENT_MANAGER_JOB PATH="$(dirname "$(python3.14 -c 'import sys; print(sys.executable)')"):$PATH" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 python3.14 -m unittest discover -s tests -v
```

- **Why each setting:** the qualified `python3.14` resolves its own real bin directory (through any pyenv shim) and puts it first on the **full** inherited `PATH`, so the suite and its `env python3` fixture children share one interpreter and neither a shim nor a system 3.9 can shadow it; `AGENT_MANAGER_JOB` is unset so the run sees the outer host, not a worker call; `GIT_CEILING_DIRECTORIES` points at `.test-tmp` (created by the `mkdir`) so Git never climbs out of a throwaway fixture repo into the enclosing checkout; `PYTHONDONTWRITEBYTECODE` keeps `__pycache__` out of the tree so byte-identical-file assertions hold. `TMPDIR` is never overridden: each call gets its own scratch, and a forced `TMPDIR` denied inside a worker boundary made tempfile fall back into the live checkout (recorded in the working checkout's private `.docs/debug` notes; Issue 4).
- **Python 3.12+:** the project declares `requires-python = ">=3.12"` (the code uses the 3.12-only `shutil.rmtree(onexc=)`); importing `agent_harness` refuses older interpreters with one message, and if your qualified Python is 3.12 or 3.13, replace both `python3.14` in the command above with it.

- **What the tests use:** temporary Git repositories, fake model CLIs and real Seatbelt, with no model tokens.
- **What they cover:**
  - the folder snapshots and the boundary;
  - detached worker calls;
  - the engine: failover, the gate, approvals and controls;
  - the skill installer and the runner commands.

Live checks are summarised per release in [`CHANGELOG.md`](../CHANGELOG.md); `doctor` reports the tested versions for your setup.
