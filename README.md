# trypulacion

A manager plans coding work and examines the results; a configured worker model does the implementation, directly in your folder, inside a macOS write sandbox. Run it as an interactive skill from the agent you already talk to (Claude Code or Codex CLI), or as a headless runner that takes a whole job unattended, waits out usage limits and fails over between your accounts. You keep the manager role: implementation and review are delegated to fresh, separately confined calls, and nothing is pushed, merged or published.

- [Requirements](#requirements)
- [Five-minute quickstart](#five-minute-quickstart)
- [What it costs](#what-it-costs)
- [Safety limits](#safety-limits)
- [Tests](#tests)
- [Licence](#licence)
- [Documentation](#documentation)

## Requirements

- **macOS only.** The worker sandbox is built on Apple's Seatbelt (`sandbox-exec`).
- **Python 3.12+ and Git.** Stock macOS `python3` may be 3.9; install a newer Python. The installed route also needs [pipx](https://pipx.pypa.io/stable/installation/). The harness itself has no Python dependencies; `pipx install .` installs just the `trypulacion` command (`agent-manager` stays installed beside it as a deprecated alias of the same command), and nothing else is ever `pip install`ed.
- **The CLIs for the roles you use, authenticated, installed by you:**
  - Install and authenticate at least one of Claude Code, Codex CLI, Pi or jcode. Unconfigured manager and worker roles use the first installed CLI in that order, with its own model and effort defaults; the reviewer follows the worker. jcode retains its fixed `glm-5.3-flash`/`max` identity.
  - Claude Code: run `claude` and follow its login prompts. Codex: run `codex login`. Pi: configure a provider using its [provider setup guide](https://github.com/badlogic/pi-mono/tree/main/packages/coding-agent#provider-setup) and log in with `/login` where supported. jcode: put `ZHIPU_API_KEY=...` in `~/.config/jcode/zai.env`; see [jcode setup](docs/DEVELOPMENT.md#the-optional-jcode-worker-runtime).
  - Optional, per feature: `ocr` (an independent review backend), and the integrations in [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md) (Superpowers, Ponytail, pi-memory, ECC, claude-mem, Graphify, Context Mode, RTK) — each installed separately, on your accounts; none of their code is distributed here (see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)).

The compatibility table mirrors the code; `doctor` reports it for your configured roles and fallbacks. Experimental adapters have no tested version promised. A newer patch or any other untested version of a tested adapter produces a warning, not a compatibility failure; jcode retains its separate hard pin.

<!-- compatibility table -->
| Runtime | Role | Tier | Tested versions |
| --- | --- | --- | --- |
| pi | manager | tested | 1.5.0 |
| pi | worker | tested | 1.5.0 |
| pi | reviewer | experimental | — |
| codex | manager | tested | 0.166.0 |
| codex | worker | tested | 0.171.0 |
| codex | reviewer | tested | 0.171.0 |
| claude | manager | tested | 2.1.331 |
| claude | worker | tested | 2.1.319 |
| claude | reviewer | tested | 2.1.319 |
| jcode | manager | tested | 0.99.1 |
| jcode | worker | tested | 0.99.1 |
| jcode | reviewer | experimental | — |
| ocr | reviewer | tested | 1.13.5 |
<!-- compatibility table -->

## Five-minute quickstart

Two ways to run it, sharing one code path:

- **Installed with pipx** — the profile and runtime state live under your home (`~/.config/trypulacion/config.json`, `~/.local/state/trypulacion/`; `init` creates them; later commands write runtime state there. The former `agent-manager` folders are still used while only they exist — `doctor` says so and how to rename them):

  ```sh
  git clone https://github.com/KerrrIce/trypulacion.git
  pipx install --python python3.12 ./trypulacion  # gives the `trypulacion` command
  trypulacion init
  trypulacion doctor --sandbox
  ```

- **Straight from the checkout** — create a local profile in the checkout's `manager/` directory, nothing installed:

  ```sh
  cd trypulacion
  cp manager/config.example.json manager/config.json
  # Edit manager/config.json: remove the example roles and integration_sources
  # (an empty object {} uses detected defaults), or replace their placeholders.
  python3.12 manager/run.py doctor --sandbox
  ```

Substitute your clone's URL above. In the examples below, `python3.12 manager/run.py COMMAND` is `trypulacion COMMAND` on the installed route; use the name of your Python 3.12+ interpreter if different. An explicit `--home` always wins over both, and `AGENT_MANAGER_HOME` names a profile directory outright. `doctor` reports which profile and state directory are in use and why.

`manager/config.example.json` illustrates an explicit Pi worker model, effort and Codex fallback. Replace its model names and source paths before using it; omit those settings to use detected defaults. A partially configured identity retains the legacy defaults for its omitted fields. `config show` labels unset model and effort values `CLI default`. OCR and fallbacks are used only when configured.

`doctor --sandbox` checks the CLIs, Python and Git, and proves the write boundary offline (it makes no model call; `doctor --sandbox --live` adds one cheap worker call). Its JSON is on stdout and a summary is on stderr; it does not verify login. Then pick one of the two doors:

- **Headless job** (unattended): hand it an objective and an approved spec, a short design and acceptance criteria you have reviewed and accepted. `--folder` must be inside a Git repository. For a first task, save these five lines as `/path/to/approved-spec.md`:

  ```text
  Objective: Create a greeting file.
  Scope: Add hello.txt at the project root.
  Content: The file contains Hello, world! followed by a newline.
  Acceptance: Reading hello.txt displays Hello, world!.
  Constraints: Leave existing files unchanged.
  ```

  From the harness checkout, submit it against your Git project. `submit` checks each selected supervisor with one small model call when a job is ready to queue (every legacy-mode submit; an integrated job once it has its spec). The expected result is a completed job with `hello.txt` in the project containing `Hello, world!`:

  ```sh
  python3.12 manager/run.py submit "Create a greeting file" \
      --folder /path/to/your/project --spec /path/to/approved-spec.md
  python3.12 manager/run.py start     # background runner; `stop` ends it
  python3.12 manager/run.py status    # jobs, timer, pending approvals
  ```

- **Interactive skill**: let the agent you already talk to manage the worker. Link the skill (one explicit, user-level setup action), then ask Claude Code or Codex to delegate work through it:

  ```sh
  python3.12 manager/run.py install-skill --scope global
  ```

  For a first install. If the skill is already linked globally from another checkout, unlink it from that checkout first (`uninstall-skill`), or this repoints those links.

  The agent then follows [`skills/trypulacion/SKILL.md`](skills/trypulacion/SKILL.md): stage files, detached worker calls, fresh read-only reviews, its own verification and acceptance.

For independent interactive stages, the manager can run parallel workers in separate worktrees, integrate their results and review the combined changes before delivery. See the [parallel worktree workflow](skills/trypulacion/parallel.md).

## What it costs

- **Your own model subscriptions.** Every token is spent through the CLIs and accounts you configured. No keys are bundled or distributed with this repository.
- **Unattended use: check your subscription terms.** The headless manager runs jobs without you, waits out usage limits and fails over between the accounts you configured. Whether that is allowed is between you and your providers; review the terms before you enable it.

## Safety limits

- **Write sandbox.** Sandboxed processes may write only inside the job folder, their scratch directory, the job's copies directory and paths you explicitly approved; `.git/hooks`, `.git/config` and the harness runtime stay read-only even inside it. Reads and the network stay open.
- **Edit and Git guards.** An optional host hook reports active calls, denies edit tools while a worker call runs in that repository, and denies accidental Git writes in any repository the harness manages (the opt-in prefix `AGENT_MANAGER_GIT_OK=1` exists only for Git writes you explicitly requested).
- **Nothing is pushed.** The harness never moves your HEAD, branch or index; each call records private snapshot commits under `refs/agent-manager/` for its diffs. Nothing is pushed, merged or published.
- **Honest scope.** This is an accident boundary on a trusted workstation, not protection from hostile code. How the boundary was verified is in [`docs/SANDBOX_NOTES.md`](docs/SANDBOX_NOTES.md).

## Tests

One command, on the outer host (never inside a worker or supervisor sandbox, where nested Seatbelt is denied and worker-boundary skips are expected):

```sh
mkdir -p .test-tmp
env -u AGENT_MANAGER_JOB PATH="$(dirname "$(python3.14 -c 'import sys; print(sys.executable)')"):$PATH" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 python3.14 -m unittest discover -s tests -v
```

Both `python3.14` occurrences pin the interpreter the suite is qualified on (and the one CI installs); if your 3.12+ Python has a different name, substitute it in both places.

The suite uses temporary Git repositories, fake model CLIs and real Seatbelt — no model calls, no tokens, no network. Continuous integration (`.github/workflows/test.yml`) runs the same command on `macos-latest` for every pull request and push to `main`. See [`CONTRIBUTING.md`](CONTRIBUTING.md) for how to contribute.

## Licence

Apache License 2.0 — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). No third-party code is bundled; the tools this harness works with are installed separately by each user ([`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)). Security reports go through GitHub security advisories ([`SECURITY.md`](SECURITY.md)).

## Documentation

- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — the full developer guide: modes, roles and fallbacks, the folder boundary, the jcode runtime, approvals, persistence.
- [`manager/README.md`](manager/README.md) — every headless and worker command with its output contract.
- [`skills/trypulacion/SKILL.md`](skills/trypulacion/SKILL.md) — the interactive skill the managing agent follows.
- [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md), [`docs/SANDBOX_NOTES.md`](docs/SANDBOX_NOTES.md), [`docs/JCODE_WORKER_NOTES.md`](docs/JCODE_WORKER_NOTES.md), [`docs/GRAPHIFY_COMPATIBILITY.md`](docs/GRAPHIFY_COMPATIBILITY.md) — integrations, the sandbox verification and the optional runtimes.
- [`CHANGELOG.md`](CHANGELOG.md) — what each public release does, newest first.
