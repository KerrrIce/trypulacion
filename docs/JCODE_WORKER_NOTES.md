# jcode worker qualification notes (B1)

Stage B1 of `.docs/plans/HARNESS_FIXES_ORCA_JCODE_PLAN.md` — investigation only, no
production changes. Everything below was measured on this machine with the
**installed jcode v0.99.1, build `7206efd0c`** (`jcode version --json` →
`"semver": "0.99.1"`, `"git_hash": "7206efd0c"`, `release_build: true`), the
binary resolved to `~/.jcode/builds/versions/0.99.1/jcode`.

All probes ran offline against a local scripted OpenAI-compatible fake server.
No Z.ai call was made, no real key was read (`HARNESS_ZAI_KEY=fake-key-b1-probe`
is a dummy in the environment; `~/.config/jcode/zai.env` was never opened), the
real `~/.jcode` and `~/.config/jcode` listings were byte-identical before/after
the runs, and no MCP server beyond the fixture's own `mcp_stdio.py` was started.

Probe artifacts live in `.test-tmp/b1/` (`runs/<label>/{out,err,exit}.txt`,
`srv/*.requests.ndjson`, fixture repo `proj_ctx/`). Runner:
`.test-tmp/b1/jrun.sh`; servers: `.test-tmp/b1/srv/`. Reproductions below are
the exact commands used.

---

## 0. Isolation runner (template for B2's `child_env`)

`jrun.sh` (adapted from `.test-tmp/jcode-probe/jrun.sh`) runs the resolved
binary under `env -i` with a fresh per-run fixture tree:

```
env -i HOME=$R/home XDG_CONFIG_HOME=$R/xdg XDG_CACHE_HOME=$R/home/.cache \
  XDG_DATA_HOME="$R/home"/.local/share CODEX_HOME=$R/codex CLAUDE_CONFIG_DIR=$R/claude \
  JCODE_HOME=$R/jcode-home JCODE_RUNTIME_DIR=$R/runtime TMPDIR=$R/tmp \
  PATH=/usr/bin:/bin:/usr/sbin:/sbin SHELL=/bin/bash TERM=dumb \
  NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost \
  HARNESS_ZAI_KEY=fake-key-b1-probe \
  JCODE_NO_TELEMETRY=1 DO_NOT_TRACK=1 JCODE_NO_AUTO_UPDATE=1 \
  JCODE_HOOKS_DISABLED=1 JCODE_NON_INTERACTIVE=1 JCODE_MEMORY_ENABLED=0 \
  JCODE_SWARM_ENABLED=0 JCODE_NO_BROWSER=1 JCODE_GATEWAY_ENABLED=0 \
  JCODE_AMBIENT_ENABLED=0 \
  perl -e "alarm <N>; exec @ARGV" ~/.jcode/builds/versions/0.99.1/jcode \
  run --ndjson --no-update -C <cwd> --provider-profile zai-harness \
  -m glm-5.3-flash --tools read,write,edit,bash,agentgrep <prompt>
```

Per-run `config.toml` (the plan's provider profile, endpoint = fake server):

```toml
[providers.zai-harness]
type = "openai-compatible"
base_url = "http://127.0.0.1:<port>/v1"
api_key_env = "HARNESS_ZAI_KEY"
supports_reasoning_effort = true
extra_body = { thinking = { type = "enabled" } }

[[providers.zai-harness.models]]
id = "glm-5.3-flash"
reasoning = true
reasoning_effort = "max"
```

Verified switches (all present as strings in the v0.99.1 binary and exercised
here): `JCODE_HOME`, `JCODE_RUNTIME_DIR`, `JCODE_NO_TELEMETRY`+`DO_NOT_TRACK`,
`JCODE_NO_AUTO_UPDATE` (+`--no-update`), `JCODE_HOOKS_DISABLED`,
`JCODE_NON_INTERACTIVE`, `JCODE_MEMORY_ENABLED`, `JCODE_SWARM_ENABLED`,
`JCODE_NO_BROWSER`, `JCODE_GATEWAY_ENABLED`, `JCODE_AMBIENT_ENABLED`,
`JCODE_DISABLE_CLAUDE_MCP`, `JCODE_MAX_RETRIES`, `JCODE_RETRY_BACKOFF_CAP_SECS`,
`JCODE_STREAM_IDLE_TIMEOUT_SECS`, `JCODE_TOOLS`, `JCODE_DISABLED_TOOLS`,
`JCODE_DISABLE_BASE_TOOLS`, `JCODE_TOOL_PROFILE`, `JCODE_MCP_TOOLS`,
`JCODE_MCP_TOOLS_TOKEN_THRESHOLD`, `JCODE_REQUEST_COMPRESSION`,
`JCODE_RESUME_PROJECT_SCOPE`. `JCODE_RUNTIME_DIR` falls back to
`XDG_RUNTIME_DIR` then `TMPDIR` (binary strings).

State written during a run stays inside the fixture `JCODE_HOME`
(`sessions/`, `sessions/*.bak`, `session-metadata-v1.sqlite3*`, `logs/`,
`telemetry_id`, `migrations/`) and `JCODE_RUNTIME_DIR`. `jcode run` hosts the
agent in-process; **no daemon/socket survives the run** (checked with `pgrep`
after runs: zero jcode processes; only my fixture servers were listed).
The macOS sleep-prevention assertion is created and released per stream.

---

## 1. Request parity and ndjson boundaries (§4 items 9/11 offline part)

**Reproduction** (`p01_baseline`): start
`srv/fake_openai.py` with script `[bash tool call, text]`, then
`B1_FAKE_PORT=$(cat srv/main.port) ./jrun.sh p01_baseline 60 -- run --ndjson
--no-update -C …/work --provider-profile zai-harness -m glm-5.3-flash --tools
read,write,edit,bash,agentgrep "<prompt>"`. Exit 0; `work/hello.txt` created.

Captured request (`srv/main.requests.ndjson`, both requests):

- `model: "glm-5.3-flash"`, `reasoning_effort: "max"`,
  `thinking: {"type": "enabled"}`, `stream: true`,
  `stream_options: {"include_usage": true}`, `tool_choice: "auto"`.
- Tools exactly `agentgrep,bash,edit,read,write` (5; nothing else, no MCP
  tools) — **the allow-list is passed through verbatim**.
- Messages request 1: `system`, `user` (a `<system-reminder>` session context:
  date/time/timezone/OS/arch/jcode version/working dir + **git branch and
  modified-file list of the enclosing repo**), `user` (prompt prefixed with an
  ISO timestamp). Request 2 adds `assistant` (tool_calls) + `tool` (result
  content prefixed `[tool timing: start=… finish=… duration=…]`).

`jcode_answer` input — full ndjson event sequence (p01/p02/p15):

```
{"model","provider","session_id","type":"start"}
{"connection":"https/sse","type":"connection_type"}
{"phase":"sending request"|"waiting for response","type":"connection_phase"}
{"id","name","type":"tool_start"}
{"delta","type":"tool_input"}              # partial JSON args deltas
{"id","name","type":"tool_exec"}           # execution starts
{"stop_reason":"tool_calls","type":"message_end"}
{"cache_creation_input","cache_read_input","input","output","type":"tokens"}
{"error","id","name","output","type":"tool_done"}
{"text","type":"text_delta"}               # repeats per chunk
{"stop_reason":"stop","type":"message_end"}
{... "type":"done", text, usage, session_id, provider, model, stop fields}
```

- `done` carries the full final text and usage: concatenating `text_delta` of
  the last assistant turn and normalising one ```json fence (as `pi_answer`)
  is right; `message_end.stop_reason` must be `"stop"` (see §5: a torn stream
  ends with `stop_reason: null` and **exit code 0**, so the parser must not
  trust the exit code alone).
- `--json` success output (p20): `{session_id, provider:"zai-harness",
  model:"glm-5.3-flash", text, usage:{input_tokens,output_tokens,
  cache_read_input_tokens,cache_creation_input_tokens}}`.
- `provider` in `start` is the profile name (`zai-harness`), so the planned
  `provider == "zai-harness" && model == "glm-5.3-flash"` guard is checkable.
- Trace mapping: `tool_start`(name) → `tool_input` deltas (args) →
  `tool_exec` (running) → `tool_done`(`output`, `error`). `tool_done.error`
  is a string inside `output` too (`"Error: agentgrep find failed …"`), and a
  failed tool does NOT fail the run.

---

## 2. Tools: exact schemas, find/ls, apply_patch (§4 item 9)

From the captured `tools[].function` (full JSON in
`.test-tmp/b1/srv/main.requests.ndjson` / `tools.requests.ndjson`):

- **read**: `file_path`, `start_line` (1-based), `limit` (max lines, default
  5000), `accept_large_output`; required `file_path`, `intent`. Reads text,
  images, PDFs. Executed (p02): returns numbered lines (`    1\talpha …`).
- **write**: `file_path`, `content`, `intent` (all required). Executed (p02):
  creates file, returns diff-style summary.
- **edit**: `file_path` + either single (`old_string`,`new_string`,`replace_all`)
  or `edits:[{old_string,new_string,replace_all}]` (atomic: "All edits apply or
  none do"). Executed (p02): exact-match replace works.
- **bash**: `command`, `intent` required; `timeout` **in milliseconds**,
  `run_in_background`, `wake/notify`, `stall_wake_seconds`, `justification`
  (destructive gate). Executed (p01): output + `--- Command finished with exit
  code: 0 ---`.
- **agentgrep**: `mode: grep(default)|find|outline|trace`, `query`, `path`,
  `glob`, `type`, `regex`, `paths_only`, `max_files`, `max_regions`, `file`
  (required for outline), `terms` (trace DSL); required `intent`.
  - **find/ls answer**: `mode:"find"` lists file names — verified (p04) with
    `glob:"**/*.md"` → ranked list `sub/b.md`. A broad `glob:"**/*"` with empty
    query is refused ("find requires 'query' unless path, glob, or type
    narrows the search"), so a reviewer with `read,agentgrep` can discover
    files by name pattern/path but has no `ls -la` (sizes/mtimes) and no
    recursive *content* listing without narrowing. Recommendation for B2:
    map harness `find`/`ls` to `agentgrep mode=find` guidance in
    `harness_mapping.md` (query required unless narrowed), keep `bash`
    available for full listings on worker roles.
  - grep mode is literal by default (`regex:true` for regex), `paths_only`
    for file-only results — covers harness `grep`.
- **apply_patch** (p05 schema): single `patch_text` (Codex `*** Begin Patch`
  or unified diff) + `intent`. **Decision for B2**: keep `edit` as the mapping
  and do NOT admit `apply_patch` (a second unrestricted write path with
  multi-file reach; `edit` covers the harness contract and is atomic).

All tools share `intent` (required, short UI label) and `accept_large_output`
(re-run accepting a withheld large result) — prompts should tell the model to
set `intent` or calls fail schema validation.

`--disable-base-tools` (p22): request has **no `tools` key at all** — an
"escape hatch" if a no-tool reviewer call is ever needed. `--tools read,agentgrep`
(p21) sends exactly those two. Env equivalents exist (`JCODE_TOOLS`,
`JCODE_DISABLED_TOOLS`, `JCODE_DISABLE_BASE_TOOLS`; a config reload log line
showed `--tools` is internally `JCODE_TOOLS`), but B2 should prefer the flags
(explicit, no env-order hazards).

---

## 3. Project context auto-loading and switches (§4 item 7)

Embedded docs in the binary (`docs/SYSTEM_PROMPT_CONFIG.md`, extracted with
`strings`) + marker probes in the fixture repo `proj_ctx/`:

- System prompt layers: base (built-in; replaced by the **first non-empty** of
  `./.jcode/system-prompt.md` then `~/.jcode/system-prompt.md`), capability
  modules (Mermaid), self-dev guidance, `AGENTS.md`, prompt overlay
  (`./.jcode/prompt-overlay.md` and `~/.jcode/prompt-overlay.md` — **both**
  included when present), preferred tools (`./.jcode/preferred-tools.md`,
  `~/.jcode/preferred-tools.md`), memory + active skills. "The global `.jcode`
  directory respects `JCODE_HOME` when set."
- Verified by markers (p06, cwd = `proj_ctx`): project
  `system-prompt.md`/`prompt-overlay.md`/`preferred-tools.md`/`AGENTS.md`/
  `.jcode/skills/<name>/SKILL.md` all appear in the system prompt with
  section headers (`# Project Instructions (AGENTS.md)`, `# Project Prompt
  Overlay (…)`, `# Project Preferred Tools (…)`, `# Available Skills` with
  `/proj-skill` invocable). Verified home-side (p11): `JCODE_HOME/system-prompt.md`,
  `JCODE_HOME/prompt-overlay.md`, `JCODE_HOME/skills/…/SKILL.md` all load
  ("Global …" headings).
- **There is no `--no-context-files` switch.** Mitigation for B2: the per-call
  `JCODE_HOME` is controller-generated (so home-side layers are exactly what
  the harness pins), and the work dir is the user's folder — its `AGENTS.md`/
  `.jcode/*` load by design (same as Pi reading repo instructions; the wake
  prompt and report schema come from the harness prompt itself).
- **`~/AGENTS.md` did not load** (p11, fixture `$HOME/AGENTS.md` present, no
  `# Global Instructions` section). No real `~/AGENTS.md` exists on this
  machine, so `$HOME`-vs-passwd resolution is indistinguishable here.
  Unresolved (outer-host, user-approved): create a marker `~/AGENTS.md`
  temporarily and check whether a JCODE_HOME-isolated run embeds it. Today:
  no leak observed (nothing to leak); note as residual risk if the user ever
  adds one.
- **MCP auto-loading**: sources that actually load in v0.99.1 (markers prove
  spawn): `<cwd>/.jcode/mcp.json` **and** `<cwd>/.mcp.json` (p06), plus
  `$JCODE_HOME/mcp.json` (strings: "Add servers to ~/.jcode/mcp.json or
  .jcode/mcp.json"). NOT loaded in our fixtures: `~/.claude.json`,
  `~/.claude/mcp.json` (legacy), project `.claude.json`, `.codex/config.toml`
  `mcp_servers` (p08/p09/p10 — no markers, no MCP log lines), despite all
  being referenced in the binary; Claude/Codex MCP import evidently needs
  more than the files alone (likely a configured provider/login).
  `JCODE_DISABLE_CLAUDE_MCP=1` (p09) made no observable difference because
  nothing was loaded in the first place — set it anyway in B2 (cheap, and the
  binary honours it for the claude paths).
  - **Spawn still happens under `--tools` restriction** (p07): with
    `--tools read,write,edit,bash,agentgrep` the project's two MCP servers
    still started (marker files written) but were NOT announced to the model
    and NOT callable (no `mcp` tool in `tools[]`). With the default toolset
    (p06) MCP tools are announced in a `<system-reminder>` user message
    ("call them with mcp action=call …") and reachable via the `mcp`
    meta-tool. **There is no CLI switch that prevents project MCP spawn** in
    v0.99.1 (`--mcp-tools` only changes exposure mode; per-server
    `disabled=true` lives inside the json itself). Consequence for B2/B5:
    a repo can make a worker *execute* arbitrary local commands at startup
    via `.jcode/mcp.json`; the Seatbelt boundary (write/network denials) is
    the containment, and restricted `--tools` prevents the model from driving
    them. Document this in the security notes.
- **Project files resolve from the CWD only** (p23): running with
  `-C proj_ctx/subdir` loaded nothing from `proj_ctx` (no upward walk for
  `.jcode`, `.mcp.json`, `AGENTS.md`). The session-context `<system-reminder>`
  *does* walk up to the enclosing git repo for branch/status (it reported this
  worktree's branch and 61 modified files when cwd was a scratch dir inside
  it) — informational only, but note that repo state leaks into prompts.
- MCP servers were reaped when the run ended (stdin EOF; no leftover
  processes).

---

## 4. Skills and overlay discovery for the per-call home (§4 item 10)

- Format (binary docs): `SKILL.md` with YAML frontmatter
  `name:`, `description:`, optional `allowed-tools:` (comma list); body is the
  skill prompt. Sources: `~/.jcode/skills/<name>/SKILL.md` (global; honours
  `JCODE_HOME`), `./.jcode/skills/<name>/SKILL.md` (project), and
  `./.claude/skills/<name>/SKILL.md` (compatibility). Loaded skills are listed
  in the system prompt (`# Available Skills`, `/name` slash commands) and are
  activated via `skill_manage (action=load)` or the slash command; the model
  sees name+description until activated.
- Verified: `JCODE_HOME/skills/home-skill/SKILL.md` and project
  `.jcode/skills/proj-skill/SKILL.md` both appear (p06/p11). **B4 can copy the
  harness's admitted skills (same SKILL.md layout as Pi) into the per-call
  `JCODE_HOME/skills/` and the Ponytail baseline into
  `JCODE_HOME/prompt-overlay.md`** — both mechanisms proven.
- Skills are prompt-level: no tool admission beyond `allowed-tools` metadata;
  `skill_manage` stays off the allowed list (not in `--tools`), so activation
  happens only if the model types the slash-command text — fine.

---

## 5. Errors, disconnects, SIGTERM, resume (§4 items 12/13 offline part)

- **429 (p13)**, scripted body
  `{"error":{"code":"1310","message":"Weekly/Monthly Limit Exhausted. Your
  limit will reset at 2026-11-01 00:00:00"}}`: jcode retried the request
  **8 times** ("API stream attempt 1/8" is the cap), then exit code **1**,
  `--json` stdout **empty**, stderr:
    ```
    Error: OpenAI-compatible chat request failed
      endpoint: http://127.0.0.1:<port>/v1/chat/completions
      model: glm-5.3-flash
      auth: HARNESS_ZAI_KEY
      status: 429 Too Many Requests
      response: {"error": {"code": "1310", "message": "…reset at 2026-11-01 00:00:00"}}
    Local endpoint hint: …
    ```
  `error_from` classification: `LIMIT_RE` matches ("Too Many Requests"); the
  reset time is **not** an epoch, so `RESET_RE` misses it — A5's date parsing
  is required (the raw body rides in stderr's `response:` line; the env-var
  *name* appears in `auth:`, never the key).
- **Mid-stream disconnect (p14/p15)**, server sends one chunk then closes the
  socket: exit code **0**, the partial text is returned as the answer
  (`--json`: `text` set, usage 0/0). In `--ndjson` the final
  `message_end` has `"stop_reason":null` (no `"stop"`), and the trailing
  `done` event still fires. No retry happened for this shape (1 request).
  **B3 must reject `stop_reason != "stop"` as incomplete/transient** and
  should treat `usage.input_tokens == 0` as a corroborating signal.
- **SIGTERM mid-response (p16)**, SIGTERM after the first `text_delta` of a
  30 s-gap scripted stream: process dies by signal (shell reports 143), stderr
  empty, no final `message_end`/`done`; **the session file is already saved**
  (`sessions/<sid>.json`, status `Active`) containing the user turn(s) but NOT
  the partial assistant text (messages: context-reminder, prompt). Resume
  afterwards works (p24: same session id, history resent without a phantom
  assistant turn). So `worker stop` + `resume` is safe; a killed call loses
  only the in-flight turn.
- **Resume (p17)**: `--resume <sid>` in the same `JCODE_HOME` continues the
  session (same id, full history resent: system, both user messages, assistant
  tool_call, tool result, prior assistant text, new user message). **Copying
  `sessions/<sid>.json` (+ `.bak`) into a different, freshly generated
  `JCODE_HOME` and resuming there works** — B3's planned copy design is
  validated. Resume without the session file in the home: exit 1,
  `Error: No session found matching '<sid>'` (caught accidentally in p17
  first attempt) — B3 must copy before resume and treat this message as a
  hard error, not transient.
- Session files: `sessions/<sid>.json` (+ `.bak`, + `edit-stats/`). Content is
  JSON with `messages` (content = typed blocks `[{"type":"text","text":…}]`),
  `status`, `working_dir`, `provider_key`, `model`, `env_snapshots`.

---

## 6. 200 KB prompt delivery

p12: a 215,222-byte prompt (markers at head and tail, random filler lines)
passed as the `run` positional argument arrived **complete** in the request
(`user` message 215,249 chars incl. timestamp prefix; request body 275 KB),
run finished exit 0 with the scripted answer. No CLI arg-length problem at
this size, no truncation, no compression surprises (`JCODE_REQUEST_COMPRESSION`
left default). Evidence: `srv/big.requests.ndjson`.

## 7. Network dependencies (§4 item 8) — proxy probe here, Seatbelt NOT RUN here

- Done in this worker (p18): ran a full baseline call with
  `HTTP_PROXY=HTTPS_PROXY=ALL_PROXY=http://127.0.0.1:<proxy>` (model endpoint
  in `NO_PROXY`) against a local logging proxy that answers 502/closed-tunnel
  and records every target. **Zero non-localhost attempts were made during the
  run** with the isolation switches on (log contained only my manual probe
  request). This covers proxy-honoring HTTP(S) traffic (jcode's client honors
  proxies — the machine's system proxy is why `NO_PROXY` is required for
  localhost fakes).
- **NOT RUN here** (nested Seatbelt is impossible inside this worker:
  `sandbox-exec: sandbox_apply: Operation not permitted`): the authoritative
  network-denied Seatbelt run. Reproducible script left at
  `.test-tmp/b1/outer/network_denied_seatbelt.sh` (denies all
  `network-outbound`, re-allows `(remote ip "localhost:*")` (the manager corrected the original unsupported `ip-loopback` filter), writes confined to the
  run dir; expects exit 0 + `hello.txt`). Manager acceptance checklist:
  `.test-tmp/b1/outer/acceptance.sh` (re-checks the recorded artifacts and
  runs the Seatbelt item).

## 8. Reviewers

- `--tools read,agentgrep` sends exactly those two tools (p21) — the reviewer
  toolset works; `agentgrep` covers name-find and literal/regex content search
  with `paths_only`. Folder non-writability is a Seatbelt property (outer-host
  item, same script pattern with writable roots = scratch only). Nothing in
  the restricted runs attempted a write outside `work/`.

## 9. Version pin (B2)

`jcode version --json` → `{"version":"v0.99.1 (7206efd0c)","semver":"0.99.1",
"base_semver":"0.99.1","update_semver":"0.99.1","git_hash":"7206efd0c",…}`.
Compare `semver` against `SUPPORTED_JCODE_VERSIONS = ("0.99.1",)`.

## 10. Surprises that shape B2–B5

1. **Fake SSE servers must speak HTTP/1.0** (connection close after the
   response). With keep-alive HTTP/1.1 + `[DONE]`, a `jcode run` never
   terminates (first probe hung until SIGALRM). The fixture
   (`tests/fixtures/jcode_fake_openai.py`) keeps HTTP/1.0 semantics; this is
   documented in its docstring.
2. **Exit code 0 on torn streams** (§5): parse `stop_reason`, not the exit
   code.
3. **MCP spawn is not switchable off** (§3): rely on `--tools` restriction +
   Seatbelt; document the startup-command-execution vector.
4. The session-context `<system-reminder>` embeds the enclosing repo's git
   status and a timestamped prompt; answer parsing must not confuse it with
   the answer (it is a separate `user` message before the prompt).
5. `intent` is required on every tool schema — `harness_mapping.md` (B4) must
   instruct the model to always pass a short `intent`.
6. `--resume` requires the session file in the active `JCODE_HOME` (copy
   first), and `edit`/`write`/`read`/`agentgrep`/`bash` all verified executing
   locally (p01–p04), including under `--tools` restriction.
7. `apply_patch` exists but stays off the admitted list (§2).
8. Retry cap is 8 attempts for HTTP errors (429 probe saw exactly 8); torn
   streams are not retried. `JCODE_MAX_RETRIES` overrides.

## 11. Files added by B1

- `docs/JCODE_WORKER_NOTES.md` (this file).
- `tests/fixtures/jcode_fake_openai.py` — reusable scripted fake server (B
  tests), HTTP/1.0 semantics, abort/delay/status steps, request logging.
- `tests/test_jcode_fixture_selfcheck.py` — offline self-check (4 tests,
  in-process, localhost only): scripted text+tool replies, auth-header
  stripping in logs, 429 step, torn stream without `[DONE]`. Passes:
  `Ran 4 tests ... OK`.
- `.test-tmp/b1/**` — probes, fixtures, runner, outer-host scripts (gitignored
  scratch; kept for manager verification).

Full-suite note: `python3 -m unittest discover -s tests` in this sandboxed
worker shows the pre-existing AM-010 pattern (Seatbelt/`ps`/graphify/pi-memory
tests fail or error by design; 403 tests, 18 skipped); the 4 new self-check
tests pass and nothing outside the two new files was modified
(`git diff --check` clean).

## Manager outer-host verification

The manager reran the real jcode tool call under Seatbelt with outbound network denied except `(remote ip "localhost:*")`: exit 0, hello.txt contains netdenied, final message_end.stop_reason is stop. The worker fixture initially used an unsupported ip-loopback filter; that fixture was corrected before this passing run. The four fake-server self-checks also passed on the outer host. Reviewer confinement, full harness resume and error integration remain acceptance work for B2–B5; proxy observations alone are not the network proof. No real-home instruction file was created and no live model check was run.
