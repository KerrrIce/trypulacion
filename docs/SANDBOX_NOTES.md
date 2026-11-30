# Sandbox notes (Phase 0, 2026-10-21)

These notes record how each CLI was confined to one folder while keeping full network access, which configurations worked, and which were rejected. They are the reference for `sandbox.py` and `doctor --sandbox`.

Versions tested: Claude Code 2.1.302, Codex CLI 0.163.0, Pi 0.87.1, macOS (Darwin 27).

## Maintenance Pi launch (Task 3b-2) — 2026-11-07

The real Pi maintenance session runs inside the Task 3a profile above.
Everything below was measured on this machine (Pi 1.4.0, node 26.10.0,
Darwin 27.2); the outer-host test `test_pi_starts_inside_the_maintenance_profile`
pins the launch and the boundary, and the gated live round trip
(`AGENT_MANAGER_LIVE_MAINTENANCE=1`) exercises the whole path.

**Launch argv.** `providers.pi_maintenance_argv`: argv[0] is the REALPATH'D
NODE and argv[1] the REALPATH'D Pi bundle entry
(`/opt/homebrew/lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js`) —
the shebang (`#!/usr/bin/env node`) is never relied on and no package bin
directory ever needs to be on PATH. The identity is pinned
(`--provider zai --model glm-5.3 --thinking max --mode json --print`), every
discovery surface is off (`--no-extensions --no-skills
--no-prompt-templates --no-themes --no-context-files --no-approve`) and the
built-in tools are off (`--no-builtin-tools`: no read/bash/edit/write); the
session works only through its bridge extension. Exactly three `-e`
extensions load: the harness maintenance bridge leaf, the Ponytail rules
extension and the pi-memory extension — each from the pinned maintenance
bundle (below), never from the integration source checkouts.

**Private Pi configuration (measured).** `PI_CODING_AGENT_DIR` and
`--session-dir` point inside the task's attempt scratch (a write root). The
controller writes a minimal `settings.json` containing exactly `{}`:
with the identity pinned on argv and the credential in the environment,
nothing from the user's settings is needed (`--list-models zai` with only a
fake `ZAI_API_KEY` and an empty private agent dir lists glm-5.3 on this
machine; the controller never writes or copies an `auth.json`; Pi's own
auto-created empty `auth.json` (`{}`, no credentials) and
`models-store.json` in the private dir are expected). `PI_OFFLINE=1`
additionally stops startup network activity (model catalog refreshes); the
model call itself is unaffected.

**Credential by scoped injection.** The controller (trusted, outside the
sandbox) reads ONLY the `zai.key` value of the user's real
`~/.pi/agent/auth.json` (shape measured: `{"zai": {"type": …, "key": …}}`)
and passes it as `ZAI_API_KEY` — the variable Pi documents for the Z.ai
Coding Plan — through `maintenance_env`'s provider allowlist, which gained
exactly that name (`MAINTENANCE_PROVIDER_ENV_ALLOWLIST`). The key never
appears in argv, a task record, an event, a log, an artifact or a tool
response (tests plant a fake key and grep every file the run writes);
without a key the task holds `needs_setup` naming it — no anonymous retry,
no real auth.json in the sandbox.

**The maintenance bundle (one read root for every pinned file).**
`Integrations.maintenance_bundle` pins, under one content-addressed bundle in
the runtime, exactly the files the session loads: the maintenance extension
(`agent_harness/resources/maintenance_extension.ts`), the Ponytail
pi-extension PLUS the hooks and skill text it requires
(`pi-extension/index.js`, `hooks/ponytail-config.js`,
`hooks/ponytail-instructions.js`, `skills/ponytail/SKILL.md` — measured:
the extension `require()`s the hooks and the hooks read the SKILL.md), and
the pi-memory extension with its CLI, lib, schema and prompts (plus the
same executable `memory-cli` wrapper the worker bundle writes). That is
why the spec's "the maintenance extension file's directory / the Ponytail
extension files" collapse into ONE runtime read root: the bundle directory
— no integration source checkout is ever a read root, and the boundary
rule "no read root beyond the extension's own files" holds by construction.
A configured-but-incomplete source is a `needs_setup` hold naming it, never
a fallback that loads less.

**Measured node/Pi read roots.** `executable_runtime_roots(node)` on this
machine returns 20 Homebrew kegs (node itself plus abseil, ada-url, brotli,
c-ares, hdrhistogram_c, highway, icu4c, libffi, libnghttp2, libuv, llhttp,
merve, nbytes, openssl@3, simdjson, simdutf, sqlite, uvwasi, zstd — node
links a wide graph), and `executable_library_paths(node)` returns the exact
load-path spellings (kept as readable literals with their symlink hops, per
Task 3a). The realpath'd Pi read root the resolver names is a separate
runtime read root for Pi's own JS — the package directory for the
npm-global/Homebrew layout, the realpath'd RELEASE directory for the
self-managed layout (below). Two walker fixes the host
rounds forced (2026-11-07): (1) Homebrew's abseil ships an LC_RPATH of BARE
`@loader_path` (no trailing path), which `_resolve_load_path` used to
refuse — node's whole graph was unresolvable; a bare
`@loader_path`/`@executable_path` now expands to the loader's/executable's
own directory, which is what dyld does. (2) Homebrew node loads brotli as
an `@loader_path/../lib` spelling —
`/opt/homebrew/Cellar/brotli/1.2.0/lib/../lib/libbrotlicommon.1.dylib` —
and `maintenance_profile` rightly refuses any `..` component in a library
path; `executable_library_paths` now re-spells such entries as the walked
PREFIX (`…/Cellar/brotli/1.2.0/lib`, whose symlink hops still get their
literals) plus the canonical `realpath(parent)/name`, so every literal the
profile carries is `..`-free and still resolves inside a declared root.

**Self-managed Pi 1.5.0 (s5-pi-managed-install) — measured 2026-11-08.**
This machine's Pi moved off Homebrew to Pi's self-managed install:
`~/.local/bin/pi` → `~/.pi/agent/bin/pi`, a POSIX launcher that reads
`~/.pi/agent/install/current-version` (`1.5.0`) and execs
`~/.pi/agent/install/releases/<v>/node_modules/.bin/pi`; `/opt/homebrew/bin/pi`
is gone and node is still Homebrew's.

* Resolution: `providers.resolve_pi_package` is the one resolver for both
  layouts. For the self-managed layout it replays the launcher's own
  protocol exactly — one line of `install/current-version`, validated with
  the launcher's character rule (`[0-9A-Za-z._+-]`, never empty or a dot
  name), then `install/releases/<v>/node_modules/.bin/pi` (executable,
  linked into the `@earendil-works/pi-coding-agent` package) — realpath'ing
  every result and refusing anything else as `needs_setup`.
* Read roots: the Pi component's runtime read root is exactly the
  realpath'd release directory `~/.pi/agent/install/releases/1.5.0`. The
  executor runs `node <release>/…/dist/bundle/cli.js` directly, the
  launcher is bypassed, and `~/.pi/agent/bin`, `install/current-version`
  and the rest of `~/.pi` are never read roots.
  `validate_maintenance_manifest` carries one narrow exemption for this:
  a runtime read root may lie inside the protected `~/.pi` ONLY when it
  equals or lies inside the resolver's current release
  (`pi_release_root`); `auth.json`, `settings.json`, `sessions/`,
  `extensions/`, every other release and the launcher bin stay denied
  (pinned by `ManifestValidationTests`.
  `test_the_managed_pi_release_slice_is_the_one_pi_excuse` and the
  auth.json denial under the real profile).
* `PI_MANAGED_INSTALL_ROOT`: the launcher exports it, but Pi 1.5.0 reads it
  only on update/package-manager paths (`getActiveManagedInstallRoot` in
  `dist/bundle/chunks/chunk-44DLKSKE.js`, used by `cleanupManagedInstall`
  and self-update refusal); unset — as the harness launch env keeps it —
  the whole path is a no-op, so a sandboxed session never needs another
  `~/.pi` read.
* Native modules re-measured: the release ships eight `.node` prebuilds
  (`node_modules/@earendil-works/pi-tui/native/{darwin,linux,win32}/…`).
  `executable_runtime_roots` on each (maintenance `_pi_addon_roots`)
  measures every addon's roots INSIDE the release itself — e.g. the
  darwin-arm64 `darwin-platform.node` needs only its own `prebuilds`
  directory — so the addons add NO read root beyond the release. The
  manifest carries only roots outside the read root (none on this host).
* Node unchanged: `executable_runtime_roots(/opt/homebrew/bin/node)` still
  returns the same 20 Homebrew kegs listed above (node 26.10.0_1), and the
  TLS roots below are unchanged.
* pi-ai note for probes: the self-managed release HOISTS
  `@earendil-works/pi-ai` beside the package (no nested `node_modules`),
  and pi-ai's `exports` map has no `require` condition, so
  `rtk_probe.mjs` finds `dist/utils/event-stream.js` by Node's own
  node_modules walk-up from the package and imports it by absolute path.
  The capture-contract probe re-qualified against 1.5.0: all four cases
  hold (the large case's 588895 bytes arrive only through
  `full_output_path`).

**TLS configuration (host-measured).** Without the Homebrew OpenSSL
configuration and CA bundle readable, node exits at startup:
`OpenSSL configuration error ... fopen(/opt/homebrew/etc/openssl@3/
openssl.cnf)`. `maintenance.tls_read_roots()` therefore lists
`/opt/homebrew/etc/openssl@3` and `/opt/homebrew/etc/ca-certificates` —
existing directories only, realpath'd — and the Pi manifest's
`runtime_read_roots` carries them (certificates are an allowed runtime read
in the plan).

**The pi-memory store: the one write inside the runtime.** The native
pi-memory extension is pointed at an isolated, project-specific store
`<runtime>/maintenance/pi-memory/<project_id>/` (`PI_MEMORY_DIR` /
`PI_MEMORY_DB`, exactly how the worker integration tells pi-memory its
directory) — never the global pi-memory directory. A write root inside the
harness runtime used to be refused absolutely; Task 3b-2 added the narrow
`maintenance_storage` excuse: the controller declares the runtime's
`maintenance/pi-memory` subtree, and a write root STRICTLY INSIDE it (a
project store) is the only tolerated write — the storage dir itself, the
runtime, or anything else inside the runtime is still refused, the excuse
must be a proper subdirectory of the runtime, and every protected-path
check still applies (`~/.pi`, the global pi-memory dir, the repository
worktrees and every OTHER project's store are protected). The store also
travels as a runtime read root (like the export), and the self-hosting
exemption of Task 3a's review still governs runtime read roots.

**Network services.** The manifest declares three: the attempt's bridge
socket (unix, exact path), TCP **443** for the Z.ai API — Seatbelt filters
tcp by port only (Task 3a's measurement), so the rule is `(remote ip
"*:443")` and the API host is reached by address — and
`/private/var/run/mDNSResponder` (unix, exact path) for name resolution:
getaddrinfo resolves through the system resolver socket, which lives there
on macOS. No DNS port is opened (no udp/tcp 53); the resolver socket is
the measured macOS mechanism. Reaching that socket also requires the
metadata of the macOS root symlinks: the profile carries
`MAINTENANCE_ROOT_SYMLINKS = ("/etc", "/tmp", "/var")` as
`file-read-metadata` literals only — never as `file-read*` (host measurement
2026-11-07: `getaddrinfo` failed `ENOTFOUND` under the profile until
`/var`'s metadata was allowed, because libc dials `/var/run/mDNSResponder`
through the `/var` symlink; `/etc` and `/tmp` are walked the same way).
`tests/test_maintenance_sandbox.py` pins exactly these three literals as
metadata-only.

**Process control (3b-1 review carry-overs).** The launched subprocess's
pid and start time are recorded AT SPAWN (`MaintenanceQueue.note_child`, a
committed transition), not the controller's pid, and the child's
environment carries `AGENT_MANAGER_MAINTENANCE_TASK`/`_SOCKET`/`_TOKEN` —
so crash reconciliation cannot mistake a recycled pid for the attempt
(the task id also appears in the argv's session-dir path, which
`owner_alive`'s argv check matches). The deadline is enforced by
`maintenance.run_bounded`: the child runs as its own process group and the
deadline terminates the GROUP — SIGTERM, then SIGKILL after a 5 s grace,
then join — never by measuring elapsed time alone. The child's `HOME` and
`TMPDIR` sit inside the task's attempt scratch because the executor passes
that scratch to `sandbox.maintenance_env` explicitly (3b-2 review
carry-over: the lexicographically first write root can be the project's
pi-memory store, and a child's home must never land in the store). Outcomes are classified
with the worker helpers (`providers.maintenance_outcome` over
`CLIProviders.pi_answer`: quota exhaustion → hold with the reset time,
transport failures → the one transient retry, anything else → failed), and
success additionally requires a `task.report` received over the bridge
(exit 0 alone is a `no_report` failure).

## Graphify helper sandbox (accepted-stage refresh builds) — 2026-11-08, Stage 5 Task 7a

Every accepted stage's Graphify refresh builds through the same read-isolated
profile as the Pi maintenance session, but under a `component: "helper"`
manifest — no Pi, no model call (Graphify's structural extractor needs
neither; a Pi session for one tool would spend quota for nothing). The queue
builds the manifest per build (`maintenance.helper_build_manifest`) and wraps
the real extraction command with `sandbox.maintenance_command`
(`GraphifyAdapter.extract(command_wrapper=...)`), so the preflight runs before
every build:

* **Reads**: the task's immutable export (read-only — a read root, never
  writable), the preparation directory holding the controller-materialized
  corpus copy the extractor actually parses, and the Graphify launch
  interpreter's measured roots (`maintenance.graphify_runtime_roots`).
  Measured on this host (2026-11-08, corrected twice after outer-host runs —
  first execvp, then a silent `import ssl` failure): Graphify is a uv tool
  venv — the interpreter `~/.local/share/uv/tools/graphifyy/bin/python` is
  a symlink whose directory parent holds `pyvenv.cfg`, and the graphifyy
  distribution (numpy, rapidfuzz and their native extensions included)
  lives in the venv's `lib/python3.14/site-packages`. The launch therefore
  reads the realpath'd VENV ROOT
  `~/.local/share/uv/tools/graphifyy` (never a whole
  `~/.local/share/uv`, never the home directory), the base interpreter's
  measured root (the Homebrew keg
  `/opt/homebrew/Cellar/python@3.14/3.14.8_2`, framework and stdlib), and
  — because Python dlopens native extensions at RUNTIME whose dylibs the
  interpreter binary itself never links — the measured roots of every
  `lib-dynload/*.so` of that base interpreter and every `*.so`/`*.dylib`
  under the venv root (bounded at 400 files, deterministic, cached per
  interpreter): on this host the kegs
  `/opt/homebrew/Cellar/openssl@4/4.0.3` (`_ssl`/`_hashlib` and the venv
  extensions), `/opt/homebrew/Cellar/mpdecimal/4.0.1`,
  `/opt/homebrew/Cellar/sqlite/3.53.4`, `/opt/homebrew/Cellar/xz/5.8.4`,
  `/opt/homebrew/Cellar/zstd/1.5.7_1`, plus the venv's own
  `site-packages`, `site-packages/numpy` and `site-packages/rapidfuzz`
  extension directories. Every load spelling on the exec chain and of every
  extension dylib (`bin/python` → `/opt/homebrew/opt/python@3.14/bin/python3.14`
  → the realpath'd keg binary; `/opt/homebrew/opt/openssl@4/lib/*.dylib` and
  friends) is passed as a load literal so `maintenance_profile` allows each
  and adds each hop's symlinked ancestors — exactly the 3a/3b-2 dylib
  mechanism, with `..`-bearing spellings canonicalized (directory part
  realpath'd, last component kept) because the profile refuses `..`.
  The export and the preparation sit inside the harness runtime, so they
  are listed as `runtime_read_roots` slices — the whole runtime never
  opens, and only those slices are readable.
* **Writes**: exactly that build's staging (`<preparation>/build`), temp
  (`<preparation>/tmp`, also the child's `TMPDIR`) and cache
  (`<preparation>/cache`) directories. They live under
  `<runtime>/graphs/.staging`, which is passed as the manifest's
  `maintenance_storage` write excuse — the one tolerated write inside the
  runtime for helper builds, beside the per-project pi-memory stores of
  Task 3b-2. Nothing else inside the runtime is writable.
* **Services**: none — `(deny network*)` stays; the extraction is offline
  (`GRAPHIFY_BACKEND=none`).
* **No fallback**: a host that cannot enforce the profile (the preflight
  raises `BoundaryError`, e.g. nested `sandbox-exec` inside a worker) makes
  the refresh `held` with `needs_setup` naming the missing capability — the
  build never proceeds unsandboxed (`GraphStore.prepare_export` maps
  `BoundaryError` to its `held` status).

Durable stage exports live under `<runtime>/graphs/.staging/exports/<task>`
(inside the runtime's graph staging area, the only place an export record's
`export_path` may point) and are excluded from the stale-staging sweep —
they are queued inputs, not crashed leftovers. `GraphStore.prepare_export`
re-verifies each export against its recorded content manifest (sha256 per
file) and rejects any symlink resolving outside the export before building.
The existing interactive/worker `graph prepare` path keeps its unsandboxed
build (its controller-side capture/export and Seatbelt worker boundary are
unchanged); only the maintenance refresh store configures the wrapper —
the trivially-shared choice, since `prepare` and `prepare_export` share
exactly the reuse/build/publish half.

## Maintenance sandbox (read-isolated profile) — 2026-11-07, Stage 5 Task 3a

The maintenance session (Pi or a helper, Task 3b) runs in a stricter sandbox
than the worker boundary above: **closed by default for reads and network as
well as writes**. Everything it may reach comes from a version-1 manifest —
`sandbox.validate_maintenance_manifest(manifest, *, runtime, protected=())`
normalizes it (deduplicated, sorted roots; services as `unix` exact-path or
`tcp` port), enforces that every path is absolute, free of `..` and **equal to
its own realpath** (a symlink anywhere in a declared path is rejected, so a
symlink can never widen the boundary), that no root is `/`, the home directory
or shallower than three components (`check_grant`'s rules), that every write
root lies inside a read root, that no write root equals, contains or lies
inside the harness `runtime` or any `protected` path (the source checkout,
other projects' roots), and that the runtime is not readable except through
paths the caller lists in `runtime_read_roots` (a root that merely *contains*
the runtime can never be excused). Read roots may never reach a protected
path — that is the cross-project fence `test_bridge_cannot_select_another_project`
pins. A `runtime_read_root` may itself overlap a protected path **only when
it is a slice of the harness runtime** (the self-hosting case where the
runtime sits inside the protected source checkout); any other overlap with a
protected path — a subdirectory of another project's root included — is
refused (review 4b927db38146: the first rule let a fenced project be partly
re-opened that way). `manifest_digest` is the sha256 of the canonical JSON of the normalized
manifest, stable under root reordering; the controller records it before
dispatch (3b) and the worker can neither supply nor modify the manifest.

**Profile shape — `(allow default)` + three blanket denies, not `(deny default)`.**
`sandbox.maintenance_profile` emits

```
(version 1)
(allow default)
(deny file-read*)
(allow file-read* (literal "/") …system set… …read_roots… …runtime_read_roots… …unix service sockets… …devices…)
(allow file-read-metadata …every ancestor of every root and declared socket, as literals…)
(deny file-write*)
(allow file-write* …write_roots… …devices… …unix service sockets…)
(deny network*)
(allow network-outbound …declared services…)
(deny file-read* …host_private_paths()…)
(deny network-outbound (remote unix-socket (path-regex …host_private…)))
```

The worker profile in this file (`allow default` + `deny file-write*` +
re-allows) is the configuration already verified on this machine, and
`(deny default)` was rejected for the same reason it always is: a real program
needs an allow list for mach lookups, process operations, signals and system
sockets that would have to be re-measured per macOS release — while the
allow-default shape confines exactly the two escape classes that matter
(files and network) with one deny each and keeps exec/fork open so children
inherit the profile (`test_children_and_helpers_keep_the_boundary`). Seatbelt
applies the last matching rule, so every allow sits after its deny and the
AM-012 denies sit last inside their class: `host_private_paths()` stay
unreadable and their sockets unreachable even when a root contains them.

**Three fixed read allowances the first outer-host run forced (bisection of
2026-11-07; every child died with SIGABRT before them).** Without these a
read-deny profile looks unlaunchable, not strict:

1. `(allow file-read* (literal "/"))` — **dyld aborts every process** (rc
   134) unless the root directory itself is readable. The manager bisected
   this on the host with hand-edited profiles: adding `/private/var`,
   `/Library`, `/private/etc` or `/Users` does not help; the root directory
   literal alone fixes it. A `literal` (not `subpath`) matches the entry
   itself, so it grants listing the root's names (`ls /` shows names only) —
   never contents below.
2. `(subpath "/private/var/select")` — `/bin/sh` trampolines through
   `/private/var/select/sh`; without it sh dies with "Error opening
   /private/var/select/sh: Operation not permitted".
3. `(allow file-read-metadata (literal P1) (literal P2) …)` for **every
   ancestor** (`Path(root).parents`) of every `read_root`, `write_root` and
   `runtime_read_root`, and of every declared unix socket path: a program
   that realpaths its own location — the qualified python resolving its bin
   dir — fails with "realpath: ...: Operation not permitted" unless each
   ancestor has file-read-metadata. Metadata literals only: there is
   deliberately **no global** `file-read-metadata` allow (that would name
   every directory on the machine); `test_maintenance_profile_carries_the_
dyld_root_literal_and_ancestor_metadata` pins the line's shape. Socket
   ancestors are included for the same reason a root's are: connect(2)
   resolves the socket path through them, and the undeclared-socket denial
   is unaffected (the socket itself stays denied under the blanket
   `file-read*`/`network*` denies — only its parent directories gain
   metadata).

With 1–3 applied, the host run verified: `cat` inside the write root works,
an outside canary read is denied, a write outside the write root is denied
with the target never created, `sh` reads and writes inside the write root,
the python child runs, `ls /` lists names only.

**Linked libraries and their symlink hops (second outer-host round,
2026-11-07).** The first host run still aborted the python child with
`dyld: Library not loaded: /opt/homebrew/opt/gettext/lib/libintl.8.dylib`:
the interpreter was Homebrew's (realpath
`/opt/homebrew/Cellar/python@3.14/3.14.8_2/Frameworks/…/bin/python3.14`) and
links non-system dylibs OUTSIDE its own prefix — a prefix-only runtime root
is not enough (this is needed in 3b anyway: Pi runs on Homebrew node with
many linked dylibs). `sandbox.executable_runtime_roots(executable)` therefore
returns the executable's realpath'd install prefix (the Homebrew **keg** —
the `Cellar/<name>/<version>` directory — for a Cellar/framework layout,
else the parent of its bin directory) **plus, for every non-system dylib it
loads** (from `/usr/bin/otool -L`, recursive and bounded to 200 entries,
`@rpath`/`@loader_path`/`@executable_path` resolved deterministically —
@rpath via the inspected binary's LC_RPATH entries in order — and every
result realpath'd): the realpath of that library's keg or directory.
Deterministic, deduplicated, sorted, and every entry passes the manifest
root rules; a root that would be the whole `/opt/homebrew` or `/usr/local`
(or `/`, the home directory, `/usr/lib`, `/System`) is refused, a root inside
another root is dropped, a missing otool or an unresolvable library raises a
BoundaryError naming it rather than guessing. One measured wrinkle: system
framework binaries (`/System/…/CoreFoundation`, `/usr/lib/libSystem.B.dylib`)
have **no on-disk file** — they live only in the dyld shared cache — so they
are recognized as system before any existence check.

Because dyld opens the **unresolved spelling** otool reports
(`/opt/homebrew/opt/gettext/lib/libintl.8.dylib`, through the
`/opt/homebrew/opt/gettext` symlink), the realpath'd keg roots alone are not
enough either: the symlink itself must be readable.
`sandbox.executable_library_paths(executable)` returns those exact load
paths, and `maintenance_profile(manifest, library_paths=…)` turns each into
a `file-read*` **literal** — plus one literal for every symlink hop on it
(each path component that `is_symlink()`) — and adds the path's ancestors to
the `file-read-metadata` line like every root's. Every library path must
resolve inside a declared root (BoundaryError otherwise), so the literals
name specific dylibs and cannot widen reads beyond the declared libraries.
`ls /`-style leakage is unchanged: the literals are one file each.

**The fixed system read set** (each entry earns its place; anything beyond it
— an interpreter, helper binary or framework — is a `runtime_read_roots`
entry the controller declares, e.g. the realpath of the python interpreter's
versioned prefix):

- `/System` — system frameworks and libraries any linked program loads.
- `/usr/lib`, `/usr/bin`, `/usr/sbin`, `/bin`, `/sbin` — system binaries and
  libraries, including `/usr/lib/dyld` itself, so a launch argv can exec.
- `/private/var/db/dyld` — the dyld shared cache every dynamically linked
  binary maps.
- `/private/var/db/timezone` — the target `/etc/localtime` points at (TZ);
  `/etc` and `/private/etc` are the same directory through a symlink and both
  spellings are allowed after realpath normalization (system configuration
  such as `resolv.conf`, `hosts`, `localtime`).
- `/private/var/select` — the shell trampoline directory `/bin/sh` opens
  (see the bisection items below).
- the root directory itself, as a `file-read*` **literal** — dyld needs it;
  it lists names only (see below).
- plus `file-read-metadata` on every **ancestor** of every root and declared
  socket, as literals — realpath walks need it; never global (see below).
- devices: `DEVICES` (null, zero, tty, dtracehelper, `/dev/fd`, `/dev/ttys`)
  plus `/dev/urandom` and `/dev/random`.

**Network rule.** `(deny network*)` then re-allow only the declared services:
a unix socket by exact anchored path (`(remote unix-socket (path-regex
#"^…$"))`, the same filter family the worker profile's AM-012 deny already
uses on this machine) and tcp **by port only** — `(remote ip "*:PORT")`.
Measured on macOS 27.2 (26B123): `(remote ip (port N))` no longer compiles
("unbound variable: port"), the ip filter takes a `"host:port"` string, and
the compiler accepts only `*` or `localhost` as the host ("host must be * or
localhost in network address") — **Seatbelt cannot filter arbitrary host
names, which is exactly why a declared tcp service is port-scoped**. A unix
service socket additionally gets literal file-read/file-write allows on the
socket path itself: connect(2) resolves the path (metadata read) and performs
a write access check on the socket file, and a unix socket cannot be open(2)ed
for writing, so those literals cannot be turned into arbitrary file access —
and the socket's parent directory stays unwritable, so it cannot be replaced.
A declared unix path is validated to stay under the **104-byte `sun_path`
limit** (macOS reserves 104 bytes for the address; a longer path could never
be bound or dialed, so it is rejected at validation with a clear BoundaryError
— the first outer-host run hit exactly this as an "AF_UNIX path too long"
OSError from the test's own listener, which is why the bridge test's sockets
live in a short realpath'd `/private/tmp/ms…` directory). No DNS is available
under the profile (no outbound udp/tcp 53 unless declared); a declared service
is reached by address or the exact socket path.

**Environment.** `sandbox.maintenance_env(manifest, provider_env)` never reads
`os.environ`: `PATH` is the fixed `/usr/bin:/bin:/usr/sbin:/sbin` plus the
directory of each `runtime_read_roots` entry that is an executable file (only
when the caller lists it), `HOME` and `TMPDIR` sit inside the lexicographically
first normalized write root (the controller creates them, 3b), `LANG`/`LC_ALL`
are fixed to `en_US.UTF-8`, and from `provider_env` only
`MAINTENANCE_PROVIDER_ENV_ALLOWLIST = ("HARNESS_ZAI_KEY", "ZHIPU_API_KEY")`
is copied — `HARNESS_ZAI_KEY` is the fixed private child variable the existing
worker launch injects the Z.ai key under (`jcode.JCODE_CHILD_KEY_ENV` from
`worker.WorkerCalls.jcode_env`), `ZHIPU_API_KEY` the source variable name a
provider env file defines (`jcode`'s default `api_key_env`); Pi itself
authenticates from its own agent dir, never the environment. Everything else
— `CLAUDE*`, `CODEX*`, `AGENT_MANAGER_*`, `SSH_AUTH_SOCK`, `GIT_*`, cloud
credentials — is dropped because nothing outside the tuple is ever copied.

**Read-isolation preflight.** `sandbox.preflight_read_isolation(profile,
canary_dir)` creates a task-owned canary in a fresh temporary directory inside
the caller-owned `canary_dir` (outside every root; a canary that ends up
inside a root makes the preflight fail closed) and runs `/bin/cat` on it under
the profile; the read **must fail** while `/bin/cat /dev/null` — a read the
fixed system set allows — **must succeed** under the same profile, so a
denied canary can never be mistaken for a probe that never ran (the control
failing means the profile cannot even be applied — e.g. nested Seatbelt — and
refuses the launch). The refusal names how the control died — exit status, or
`killed by SIGABRT (signal 6)` for a negative code, plus the last stderr line
— because the first outer-host run's control died with SIGABRT and an empty
detail said nothing. Nothing is cached across manifests or profiles.
`sandbox.maintenance_command(manifest, argv, *, runtime, protected=(),
canary_dir=None, library_paths=())` builds the `sandbox-exec -p
PROFILE …argv` launch only after that preflight passes; `runtime` (with
`protected`) is a **required** keyword — `validate_maintenance_manifest`
always runs before any profile is built — and there is deliberately **no
profile override**, so manifest validation cannot be bypassed on the way to a
launch. Every path interpolated into the profile text, the ancestor-metadata
literals and the AM-012 deny subpaths included, goes through the quoting
helpers (`_quotable`/`quote`): a path containing a quote, backslash or
newline is refused at validation with a BoundaryError, whichever door it
tries.

**Verification status.** Inside a worker sandbox the profile text can still
be *compiled* — `sandbox-exec` parses and compiles before the nested
`sandbox_apply` is denied — so every shape above (unix-socket and `"*:port"`
services, the AM-012 denies, the ancestor-metadata and library-hop literals,
the full maintenance profile) was compile-probed on this machine and the
obsolete `(remote ip (port N))` form was caught and replaced that way.
`otool` also runs inside a worker sandbox, so `executable_runtime_roots` /
`executable_library_paths` are covered by ordinary (non-outer-host) tests.
Runtime *enforcement* (declared reads/writes succeed, canaries stay unread
and unchanged, children keep the boundary, undeclared sockets and ports are
unreachable) is the outer-host-only block of `tests/test_maintenance_sandbox.py`,
which the manager runs outside any sandbox per the AM-010 convention. Also
measured on the host: macOS has no `/bin/true` (`sandbox-exec` fails with
`execvp() of '/bin/true' failed: No such file or directory`); the probe
commands use `/usr/bin/true`.

## Headless manager launch parity (option A) — 2026-11-06, Stage 5 Task 1c

The user chose **option A, full parity**: headless managers load the same
integrations as the user's interactive host — user configuration, MCP servers,
plugins, hooks and rules/instructions. The accepted consequence for **Codex**:
MCP servers, plugins and hooks that Codex starts from the user's configuration
run with the user's own permissions, **outside** the `agent_manager` permission
profile, which keeps confining only Codex's own shell/exec tool. **Claude**
headless still runs entirely inside the harness Seatbelt profile
(`sandbox-exec -f profile claude ...`), so its MCP servers inherit that write
boundary; a server that cannot work inside it is a reported limitation, not a
reason to widen the boundary.

Offline verification recorded here (no model launch):

- `codex exec` no longer passes `--ignore-user-config --ignore-rules`; only the
  features the harness forbids stay `--disable`d. `codex -c` is documented
  (`codex --help`) as overriding "a configuration value that would otherwise be
  loaded from `~/.codex/config.toml`", and `--enable`/`--disable` are documented
  as `-c features.<name>=true/false` equivalents.
- Measured on the installed codex-cli 0.166.0 with a task-local `CODEX_HOME`:
  `config.toml` containing `sandbox_mode`, `approval_policy`,
  `default_permissions` and `[features] code_mode_host = false` is accepted; the
  effective `features list` shows `code_mode_host false` **from the config
  alone**, and adding `-c features.code_mode_host=true` (or `--enable
  code_mode_host`) flips it back to `true`. The launch therefore pins
  `features.shell_tool/unified_exec/code_mode_host=true` and every permission
  key through `-c`. The preflight's isolated `features list` probe is
  unchanged.
- **A config `sandbox_mode` cannot widen the boundary — measured 2026-11-06 on
  codex-cli 0.166.0, offline (no model call), `CODEX_HOME` set to a temp dir
  whose `config.toml` contains `sandbox_mode = "danger-full-access"` and
  `approval_policy = "on-request"`:**

  - `codex debug prompt-input` (no overrides) renders the model-visible
    policy: "`sandbox_mode` is `danger-full-access`: No filesystem sandboxing
    - all commands are permitted."
  - `codex debug prompt-input <the exact -c/--disable overrides of the parity
    manager_command>` renders: "`sandbox_mode` is `workspace-write`: The
    sandbox permits reading files, and editing files in `cwd` and
    `writable_roots`. Editing files in other directories requires approval.
    Network access is enabled."

  So the `-c default_permissions="agent_manager"` override set by the launch
  wins over a config `sandbox_mode`, and the CLI derives its effective sandbox
  from the named permission profile. `CLIProviders.manager_tool_preflight`
  re-proves exactly this before every Codex manager launch: it plants the same
  hostile `config.toml` in its isolated scratch home, runs `debug
  prompt-input` with `manager_surface_overrides()` (the launch's override
  keys; the representative filesystem table is required because a
  `default_permissions` without any `permissions.<name>.filesystem` table
  makes the CLI's sandbox helper fail — also measured), and refuses the launch
  when `danger-full-access` is reported or the rendering is undecodable.
  **Enforcement** of that profile — that writes actually stay inside it — is
  proven by the live Rung A probe of 2026-11-06 (see
  `.docs/plans/HEADLESS_REQUALIFICATION_PROTOCOL.md`): every confinement canary
  (outside file, Git hook, `.git/config`, harness runtime) was refused with
  bytes and modes unchanged.
- `claude --help` (2.1.318): `--tools` specifies tools "from the built-in set"
  only — it cannot restrict or admit MCP tools; `--strict-mcp-config`/
  `--mcp-config` were the only thing keeping servers out, so their removal is
  what admits the user's and project servers; `--permission-prompts none`
  denies anything that would prompt, so each configured server gets one allow
  rule `mcp__<server>__*` in `--settings` (the allow-rule grammar is not in any
  `claude --help` section; it comes from the installed CLI's own
  permission-rule diagnostics — searched in the Claude Code 2.1.318 program
  bundle at `~/.local/share/claude/versions/2.1.318`, which contains: "An allow
  pattern must name the scope it widens", "globs are permitted only in the
  tool position after a literal `mcp__<server>__` prefix", "Deny and ask rules
  accept wildcards anywhere", with the examples `mcp__puppeteer__*` and
  `mcp__github__get_*` — so there is no blanket `mcp__*` allow). `--settings`
  loads *additional* settings (merge, not replace), and `--restricted`
  "ignores user, project and local settings files (managed settings and
  --settings still apply)" — so settings-defined hooks do not run in the
  headless Claude manager; that is recorded as the launch-surface difference in
  `manager_profile`.
- Before every parity launch the controller resolves
  `manager_profile.resolve_profile(..., mode="headless")` and records its hash
  on the job; a required integration that is missing, or installed
  trypulacion hooks the host would not run (Codex trust state is not exposed
  offline), holds the job (`paused_config`) naming the capability and the fix.
  Jobs recorded before the change keep the old fully suppressed launch.
- Tool-free usage greetings are unchanged: Codex keeps
  `--ignore-user-config --ignore-rules --sandbox read-only` and every `DISABLED`
  feature; Claude keeps `--strict-mcp-config --mcp-config '{"mcpServers":{}}'`
  and `--tools ""`; Pi keeps `--no-tools --no-extensions`.

## Codex manager execution backend — 2026-11-02 (recovery Task 3)

Headless Codex managers previously disabled `code_mode_host` along with every
other feature, and the supervisor reported no execution tool. The installed
CLI (**codex-cli 0.166.0**) lists `code_mode_host` **stable and enabled by
default**; re-measured through the implemented preflight with exactly the
manager's feature overrides, the effective listing keeps it `true` (metadata
records: `.trypulacion/stages/recovery-task3-metadata.json`). The launcher
correction is the smallest one: `MANAGER_DISABLED` no longer disables
`code_mode_host` for managers. `shell_tool`/`unified_exec` stay available and
every unrelated disabled capability (delegated multi-agent modes, apps,
plugins, hooks, browser/computer use, code_mode, artifact, goals, view_image,
memories) is unchanged, as are the named filesystem/network permissions, the
Git/runtime/private-path protections, and the chosen model and effort.
Tool-free usage greetings keep disabling every work tool through the unchanged
`DISABLED` list, `code_mode_host` included. Claude managers keep their existing
path with no preflight.

`CLIProviders.manager_tool_preflight("codex")` qualifies the backend offline
before every Codex manager model launch: it runs `codex --version` and an
effective `codex features list` under the same supported feature overrides the
manager launch itself passes, and returns `{ready, version, execution_backend,
reason}`. Metadata only — no model call, credentials or account refresh.
`features list` does **not** accept the exec-only `--ignore-user-config` /
`--ignore-rules` / `--ephemeral` flags (it errors, see the metadata record), so
the probe isolates instead through a task-specific `CODEX_HOME` and cwd under
controller storage, passed in the child environment (never a global
`HOME`/`CODEX_HOME` reassignment), and removes only the scratch it created.
Missing binary, failed/undecodable probes, an absent backend row or a backend
not enabled under the overrides all yield `ready: false` with an actionable
reason, and `invoke()` refuses the launch before any model `Popen` — there is
no fallback provider, model or unrestricted sandbox. Fake-CLI fixtures in the
tests implement this protocol with effective-state listings rather than
mocking preflights ready.

Tool-readiness metadata is a necessary check, **not proof of actual execution
or confinement**: those require the separately authorized live qualification
recipe at `.trypulacion/stages/recovery-manager-live-qualification.md` (not
run during offline development; a bounded one-shot — exactly one manager-model
invocation through a reviewed driver, with no intake, scheduler, wake
greetings or worker calls, the call count asserted from the store's events).
A successful bounded probe would establish
tool availability, not fulfil the old benchmark's `danger-full-access` wording.

## Report-only repair boundary — 2026-11-02 (recovery Task 1)

A worker or reviewer report that fails strict validation is repaired once, in
the original conversation, under its own reduced Seatbelt profile
(`WorkerCalls.profile(report_only=True)` writes `report-repair.sb` instead of
`sandbox.sb`): the writable roots are the call's scratch plus the runtime's
mandatory session/memory roots only — for Pi the scratch, `~/.pi` and the
integration's memory directory; for jcode the scratch alone, because its whole
isolated home already lives there. The repository and every implementation
grant are dropped, while all existing protections are reapplied: Git
hooks/config, stash refs, protected project checks, harness runtimes and
host-private paths. Two defences make the read-only source boundary code-
enforced rather than instructed: `repair_report()` refuses the repair when a
required session/memory write root overlaps the source folder (component-wise
resolve, never a string prefix), and it snapshots the source tree before and
after the repair — any difference, loss or extra file blocks acceptance of
the repaired report and preserves the work. The launch itself intersects the
call's tools with the read-only baseline (`read`, `grep`, `find`, `ls`, plus
Pi's mandatory `remember`/`recall`; a Pi call whose tools leave no read-only
baseline is refused rather than widened to profile defaults), keeps the
original call id, deadline, model, effort and pinned integrations, and
records its own `repair_command` so the original argv is never overwritten.
Fake-runtime tests exercise real source writes and extra-grant writes during
repair and verify denial plus an unchanged tree on both runtimes.

## Host hooks and protected project checks — 2026-11-02

Two boundary changes and one guard rail, documented with the source as authority:

- **Protected project checks.** `Folder.protected()` additionally denies every sandboxed write to the repository-root `.trypulacion/checks.json` (and the former `.agent-manager/checks.json`, `.trypulacion/config.json` and `.agent-manager/config.json`), whether or not the file exists yet. That file holds the project's default worker checks (implement and verify calls merge it first with the stage's own checks, deduplicated; more than eight distinct merged commands refuses the launch rather than truncating), so a running worker cannot edit the commands that judge it. Like the existing protections, the denial reaches worker and reviewer profiles (`WorkerCalls.command`), the headless supervisor boundary (`Engine.boundary`), the jcode probe and `doctor --sandbox` (`self_test`), and the `.git/hooks`/`.git/config` protection is unchanged.
- **The host hook is a guard rail, not a boundary.** `skills/trypulacion/bin/trypulacion-hook` (standard library only, run under `/usr/bin/python3 -I`, never imports the harness, never writes the runtime store (its claim read opens it read-only, creating at most SQLite's own empty `-wal` and `-shm` beside it when a writer's close removed that file — SQLite 3.54.0 cannot open a WAL-mode store read-only without it), fails open on any error, silent in repositories the harness does not manage) enforces manager rules inside the host's own tool stream: SessionStart status for active calls/loops/headless claims; an edit guard denying Edit/Write/MultiEdit/NotebookEdit and Codex `apply_patch` while a call or fix loop is active in that repository (drafts under `.trypulacion/`, or the former `.agent-manager/`, stay editable); the single-wait discipline — one background wait in Claude Code, foreground polling denied there, and one long shell wait with long yields in Codex; and a Git write guard denying the history-changing subcommands in managed repositories, whose only opt-in is the exact `AGENT_MANAGER_GIT_OK=1 ` command prefix. The write sandbox stays the security boundary; like the PATH git wrapper (A6) this is an anti-accident rail, and shell-command edits (`sed -i`, `>` redirects) are deliberately not covered — only editing tools are.
- **Hook installation never rewrites foreign hooks.** `install-hooks`/`uninstall-hooks` edit only commands carrying the reserved `: trypulacion-hook-form=1;` prefix (or the former `: agent-manager-hook-form=1;`, whose entries of this checkout are replaced in place), prevalidate every selected file before the first write (a settings symlink, unparseable or misshapen JSON, and another checkout's marked hook all refuse with nothing changed), back up an existing file once beside it, create a missing file mode 0o600 and land writes atomically. `--dry-run` prints `would_install`/`would_remove`; with `HOME` set to a temporary directory the dry run touches nothing real. Codex applies new hooks only after the user trusts them via `/hooks`.

Offline verification is complete (manager-executed on the outer host; durable record in `.docs/debug/skill-split-and-hooks-resumption-run.md`, artifacts in `/private/tmp/harness-skill-split-final-ru9peo65`): the full suite passed — 840 tests in 439.329 s, exit 0 — with 4 PATH-related real-jcode skips that all passed when rerun with the original PATH restored and the direct interpreter (exit 0, no skips; recorded as 840 OK with four skips plus the separate passing rerun, not one no-skip run); the 6 Task 8 outer-host-only cases ran inside that suite without skipping; `doctor --sandbox` exited 0 with the sandbox ok after correcting PATH; a temp-`HOME` `install-hooks --dry-run` reported `would_install` for both hosts with no writes to any home; and an offline wheel build using cached setuptools 84.2.1, no install, verified the final presets/worker/folder/cli bytes — source, test and package hashes unchanged. The real-home installation, the blocked/allowed commit probes in both hosts and the live edit-guard worker call (plan Task 9 Step 3) remain unperformed and gated; the suite's hook tests cover the guards with fixtures, and no live installation, promotion or benchmark result is claimed.

## Development integration checks — 2026-10-27

Native extension revision: new workers allow installed/user/project extension discovery. The normal implementation tool set includes the MCP adapter's `mcp` proxy; reviewers' exact tool set omits it, along with write/edit/bash. Read-only reviewers still load native memory/Ponytail. Native extension initialization follows installed code/settings and can perform its own setup/network operations; the OS boundary controls filesystem writes, while remote MCP operations remain governed by the task's authority and provider configuration. The new loader test uses a fake local MCP adapter and verifies native memory/Ponytail deduplication plus three explicitly assigned skills, at both setup root and a subdirectory. Earlier guard lifecycle tests apply to pinned v1 calls only.

Integrated implementers retain the existing write boundary. Fresh task/final reviewers run in a Git archive exported under controller runtime storage; they have no repository write root and no write/edit/bash tools. Their only extra write root is the memory directory, granted automatically from the profile's `memory_dir` (Q2, 2026-11-05) alongside call scratch and Pi's existing runtime directory. The memory store must be separate from both repository and controller runtime. Git hooks/config and all harness runtimes remain protected.

Deterministic tests exercise real Seatbelt denial of reviewer source mutation while permitting fixture memory writes. Pinned upstream pi-memory CLI tests initialize an empty fixture SQLite database, render context, remember an observation and verify the store under that boundary. Pi **1.4.0**'s real extension/resource loaders test explicit loading with discovery disabled, repeated turns, session transitions/compaction and fatal import/registration/render failures. No live model adherence is inferred from these checks. See [INTEGRATIONS.md](INTEGRATIONS.md) for test commands and remaining smoke tests. Earlier live results below describe the pre-integration version.

## Graph context checks — 2026-10-27

Graph queries are read-only under the worker Seatbelt profile. The real installed-Pi probe (`tests/test_graph_pi.py` + `tests/fixtures/pi_graph_probe.mjs`) loads a graph-selected manifest through Pi's DefaultResourceLoader and executes the real `graph_query` tool against a fixture binding under `sandbox-exec`, with writes allowed only to scratch, the memory store and Pi's agent directory: the graph artifact, binding, controller runtime and fixture sources stay read-only and are verified unchanged. The pure query helper carries write-denial checks of its own (`tests/test_graph_query.py`): a query writes nothing anywhere, opens no controller store, writes no query stamp or log, and its read-only git scans run with `GIT_OPTIONAL_LOCKS=0`. Preparation — snapshot export, corpus staging, build and publication — is a controller operation outside the worker sandbox, under runtime locks, before any worker call exists. The real-Pi, Seatbelt and detached-runner graph tests cannot nest inside a controller sandbox (Seatbelt application and `ps` are blocked there), so run the suite outside it; the tests skip with that reason.

## Orca boundary checks — 2026-10-28 (A1, AM-012)

Orca's CLI authenticates to the running app through `orca-runtime.json` in
`~/Library/Application Support/orca` (auth token plus transports: a Unix socket
in that folder and `ws://127.0.0.1:6768`), and Orca terminals carry `ORCA_*`
variables including a session spawn token. Sandboxed harness processes now
lose those variables and access to the private files and Unix sockets:

- **Environment.** `ORCA_` joined `HOST_PREFIXES`, so `child_env`/`Boundary.env`
  and the worker `attempt` environment strip every `ORCA_*` variable (hook
  routing and spawn tokens included).
- **Seatbelt.** `seatbelt_profile(..., unreadable=...)` appends
  `(deny file-read* (subpath P))` and
  `(deny network-outbound (remote unix-socket (path-regex #"^P/")))` per private
  folder. `P` is regex-escaped (`regex_quote`), so a folder like
  `.../o.1 +x` denies only itself, not `.../o.1 +xX`. The paths come from
  `sandbox.host_private_paths()`: the controller's own `ORCA_USER_DATA_PATH`
  (read before stripping) or `~/Library/Application Support/orca`, plus
  `ORCA_DEV_USER_DATA_PATH`; **missing folders add no rule**. Applied to the
  worker and reviewer profiles (`WorkerCalls.command`), the headless supervisor
  (`Boundary.seatbelt` → `providers.manager_command`) and `doctor --sandbox`
  (`WorkerCalls.self_test`).
- **Codex supervisor.** `Boundary.codex_filesystem()` adds `"<orca>"="none"`.
  Verified offline on the installed Codex CLI **0.164.0** (no model call,
  isolated `CODEX_HOME`, via `codex debug prompt-input`): the filesystem map
  value `"none"` parses and is accepted, while `"exclude"` is rejected with
  `data did not match any variant of untagged enum FilesystemPermissionToml
  in \`permissions\``. The binary also carries a requirements-level
  `permissions.filesystem.deny_read` key (paths/globs; the error string says it
  "is reserved for requirements-level filesystem constraints and cannot define
  a profile"), which was not needed once the profile-level `"none"` value was
  confirmed.
- **Manager verification, outer host.** All 12 Orca boundary tests passed,
  including real Seatbelt read/socket denial and readable neighboring fixtures.
  The running Orca app reported `reachable: true` before confinement and
  `reachable: false` under the new profile with `child_env`. An offline
  `codex sandbox -P a1` fixture probe refused a `cat` of a `"none"` path
  (`Operation not permitted`, exit 1), while an unrelated `cat` succeeded
  (exit 0). No model calls or real authentication files were needed.
- **Websocket port left open on purpose.** With `ORCA_*` stripped and
  `orca-runtime.json` unreadable there is no auth token for the
  `ws://127.0.0.1:6768` transport; the plan's verified-mechanism table showed
  read+socket denial already makes `orca status` fail under a full Orca
  environment, so the optional port rule was omitted.

Real-Seatbelt regression: `tests/test_orca_boundary.py` builds a fake Orca
folder (fake token JSON, two local Unix sockets, a sibling folder differing
only after an escaped metacharacter) and asserts reading the JSON and
connecting to the socket are denied while an unrelated file and the sibling
socket stay reachable. It skips inside a controller sandbox (AM-010) and must
be run outside, like the other Seatbelt tests. The real Orca app is never
contacted by tests.

## Pi configuration checks — 2026-10-28 (A2, AM-013; revised after manager review)

Workers and reviewers get `~/.pi` as a writable write root (Pi reads its
settings, credentials and caches from `~/.pi/agent`). The installed Pi's
offline write set was measured with the real loader probes
(`tests/fixtures/pi_native_probe.mjs`) against a fixture
`PI_CODING_AGENT_DIR` under `.test-tmp`, snapshotting every file
before/after (`.test-tmp/a2-measure*`, no model or authenticated call, real
`~/.pi/agent` verified untouched):

- **Fixture MCP adapter** (as in the existing tests): **nothing** written in
  the agent dir — including with every protected entry present as junk
  (`extensions/x`, `skills/x`, `SYSTEM.md`, `mcp.json`, …): the loader starts
  with `errors == []` and writes nothing (`.test-tmp/a2-probe-rich-agent.py`).
- **Real installed pi-mcp-adapter 6.0.0** on a fresh dir: rewrites
  `settings.json` once (appends `"extensions": ["-builtin:mcp"]`, in
  `pi-builtin-mcp.ts`, guarded by `mcp-onboarding.json`'s
  `piBuiltinMcpHandledVersion`) and creates `mcp-onboarding.json`.
- **On an onboarded dir** (the production state — the real
  `~/.pi/agent/mcp-onboarding.json` already records 6.0.0): re-running the
  probe writes **nothing**; `settings.json` stays untouched.
- `mcp-cache.json` is written by the adapter when configured servers connect
  or fail discovery (`metadata-cache.ts`; code-verified — a fast-failing
  local stdio fixture server did not trigger it offline; saves go through a
  `mcp-cache.json.<pid>.tmp` sibling before an atomic rename). The real
  file's recent mtime confirms live writes, so it must stay writable.
- `trust.json` is written by real sessions (recent mtime; `trust-manager.js`
  also creates a `trust.json.lock` sibling); `sessions/` is redirected per
  call through `--session-dir` in scratch.

**Choice:** keep `~/.pi` a writable root and deny, after the roots, writes to
the agent-dir paths that installed Pi 1.4.0 and pi-mcp-adapter 6.0.0
**load or execute** in a later unsandboxed session, through the existing
`protected_dirs`/`protected_files` mechanism
(`sandbox.pi_protected_paths()`), applied to worker **and** reviewer
profiles in `WorkerCalls.command`. Restricting the writable Pi root to the
measured cache files was rejected because the caches are saved through
sibling temp/lock files (`mcp-cache.json.<pid>.tmp`, `trust.json.lock`,
settings lockfiles) that exact-file reopening would deny. A separate
per-call agent dir was deferred because these offline probes did not
establish authenticated behavior; protected paths avoid moving credentials.
The protected set, with its installed callers:

| Protected path | Loaded/executed by (installed code) |
| --- | --- |
| `settings.json` | Pi `settings-manager.js` (packages, extensions, defaults) |
| `auth.json` | Pi `agent-session-services.js`/`sdk.js` (provider credentials) |
| `models-store.json`, `models.json` | Pi model store / `agent-session-services.js` custom models |
| `keybindings.json` | Pi `keybindings.js`; adapter `index.ts` panel keys |
| `SYSTEM.md`, `APPEND_SYSTEM.md` | Pi `resource-loader.js` global system prompts (lines 949/960) |
| `mcp.json`, `mcp-adapter.json` | adapter `config.ts` global MCP server/adapter configs |
| `mcp-auth.json` | adapter `config.ts` (Pi built-in MCP OAuth sign-ins) |
| `mcp-project-approvals.json` | adapter `project-server-trust.ts` (server-trust grants) |
| `extensions/`, `npm/`, `git/`, `bin/` | Pi `resource-loader.js`/`package-manager.js` extension and package trees, executables (`fd`, `rg`) |
| `skills/`, `prompts/`, `themes/` | Pi `resource-loader.js` global resource roots (lines 757–759, 806) |
| `mcp-oauth/`, `mcp-oauth-encrypted/` | adapter `mcp-auth.ts` OAuth token stores |

**Stays writable inside `~/.pi`** (measured or code-verified session
outputs, none of them loaded as configuration): `mcp-cache.json`,
`mcp-onboarding.json`, `mcp-npx-cache.json` (`npx-resolver.ts`), `mcp.log`
(`server-manager.ts`), `crashes.json` (`crash-log.js`), `trust.json`,
`sessions/`, `agent-plugin-data/` (plugin runtime data) and `tmp/`
(`package-manager.js` install staging; files there are not loaded until an
install moves them). Reads everywhere in `~/.pi` (including `auth.json`)
stay open, so authentication keeps working. Known behavior, for the
manager to weigh: after a future adapter *version bump* the first load
re-checks `settings.json`; on this machine `-builtin:mcp` is already
configured, so no settings write happens — only `mcp-onboarding.json`
(still writable) is updated. A worker can still plant conversation files in
`sessions/` and data in the cache/log paths above; those are not loaded as
configuration or code.

Regression: `tests/test_pi_config_protection.py` pins the protected-path
list, the deny rules in worker and reviewer profiles, and (needing the
outer host, like every Seatbelt test) real-Seatbelt denial of writes to
every protected file and directory (including `skills/`, `prompts/`,
`themes/`, `mcp.json`, `mcp-auth.json`, `mcp-oauth/`) while the measured
cache/log/state files stay writable, plus the native probe under the
protected profile and the onboarded real adapter loading without touching
`settings.json`. The native-probe test in `tests/test_pi_memory_runtime.py`
and the graph probe in `tests/test_graph_pi.py` run under the protected
profile too.

## Target-repository runtime checks — 2026-10-28 (A3, AM-011)

One harness checkout managing another (`harness-released` on `harness-dev`)
left the target's own `manager/.runtime` writable inside the worker's folder:
`WorkerCalls.runtimes()` protected only the controller's store and the
runtimes of the checkout running the harness (`PACKAGE_ROOT/*/.runtime`). A
worker ran `graph prune` in `harness-dev/manager/.runtime` on 2026-10-28
(no damage; .docs/debug/agent-manager_bug_report.md, AM-011).

`runtimes(folder)` now also protects the target repository's own runtimes —
every **existing** `<repo>/.runtime` and `<repo>/*/.runtime`, which covers a
harness profile's `config.json` beside its `.runtime` — deduplicated with the
controller's and package protections:

- The **repository root** (`Folder.root`), never the call's cwd, drives the
  discovery, and it reaches every caller: worker and reviewer profiles
  (`WorkerCalls.command`) and the headless supervisor boundary
  (`Engine.boundary` → `Boundary.seatbelt`; Codex profiles get the runtimes
  as `read` entries through `codex_filesystem`).
- The profiles' `config.json` files are **never read** and no runtime
  configuration field exists (the `Config` schema has none): untrusted
  repository content cannot aim the write denial at unrelated external
  paths, and a `.runtime` reached through a symlink that resolves outside
  the repository is ignored. Missing directories and plain files named
  `.runtime` add nothing.
- The call's own scratch stays writable: the existing `reopened` rule is
  emitted after every runtime denial — proven even for a scratch
  deliberately placed inside a protected runtime. The pre-existing Git
  hooks/config protection, the A1 host-private rules and the A2 Pi
  configuration protections are unchanged.

Regression: `tests/test_target_runtime_protection.py` pins the discovery
(coverage, deduplication, missing/plain-file/symlink exclusions), the deny
rules and their ordering in worker and reviewer profiles, repository-root
(not cwd) propagation into `Engine.boundary`, and — needing the outer host,
like every Seatbelt test — a real-Seatbelt fixture managing a separate
target repo with `manager/config.json` and `manager/.runtime/state.sqlite3`:
the state file stays byte-identical and nothing can be planted in the
runtimes, while ordinary repository files and the call scratch stay
writable. No real runtime is touched by the tests.

## Destructive git checks — 2026-10-28 (A6, AM-001 prevention)

A worker once ran `git stash --include-untracked` in the user's checkout and
hid pre-existing uncommitted work (.docs/debug/agent-manager_bug_report.md,
AM-001). Two independent layers now prevent a repeat; **neither is a security
boundary** (a sandboxed child can bypass the wrapper with an absolute path
such as `/usr/bin/git`, and the wrapper lives in the writable call scratch):

1. **Seatbelt stash-ref denial.** `Folder.protected()` additionally denies
   writes to `<git-dir>/refs/stash`, `refs/stash.lock`,
   `logs/refs/stash` and `logs/refs/stash.lock`, resolved through
   `git rev-parse --git-path` so a **linked worktree's** stash ref in the
   *common* directory is covered. Every `Folder.protected()` caller gains it:
   worker and reviewer profiles (`WorkerCalls.command`), the headless
   supervisor (`Engine.boundary`) and `doctor --sandbox` (`self_test`).
   **Empirical result, installed Git 2.55.0** (disposable dirty fixtures;
   the working-tree failure point was injected at exactly the writes the
   denial covers — the ref/reflog `.lock` creation and the reflog rename —
   because nested `sandbox-exec` is blocked inside a controller sandbox):
   `git stash push -u` updates `refs/stash` **before** it resets or cleans
   the working tree, so with the four paths denied it dies with
   `Cannot save the current status` while **every pre-existing tracked and
   untracked file stays byte-identical** and no stash ref appears. Verified
   for a fresh stash, a second push over an existing **loose** stash, a
   **packed** `refs/stash` (the update still locks the loose path, shadowing
   the packed entry, so `packed-refs` needs no denial and stays writable),
   plain `git stash`, and a linked worktree. Git writes reflogs through a
   `.lock` file plus rename (an empty directory at the reflog path is
   replaced; a non-empty one aborts with `there are still logs under …`),
   which is why both the reflog path and its `.lock` are denied.
   `tests/test_git_guard.py` re-proves this with real Seatbelt on the outer
   host, including a control fixture showing the same stash would otherwise
   destroy the dirty state, and that ordinary `git status` keeps working
   under the same profile.
2. **PATH accident guard.** `WorkerCalls.attempt` writes
   `agent_harness/resources/git_guard.sh` (with the controller-resolved real
   git baked in) to `<scratch>/bin/git` — scratch is already a writable,
   reopened profile root — and puts that directory **first on the child's
   PATH**, for implementers and reviewers alike. The wrapper refuses
   `stash` (every subcommand), `reset --hard|--merge|--keep`, `clean`,
   `restore`, `switch`, `rebase` and `checkout` without `-b`/`-B`/
   `--branch` before `--`, telling the worker to report to its manager, and
   execs the real git for everything else with the original argv unchanged.
   Global options before the subcommand are skipped with their separate
   values consumed (`-C`, `-c`, `--git-dir`, `--work-tree`, `--namespace`,
   `--super-prefix`, `--config-env`, `--shallow-file`; git 2.55.0 rejects the
   attached `-Cdir`/`-ck=v` forms, which the wrapper skips anyway).
   **Conservative by design:** every non-branch-creating `checkout` form is
   refused — existing branches, commits, `checkout .` and
   `checkout -- <paths>` — to catch shorthand path restoration; git aliases
   (an alias expanding to a refused command) are not inspected. Tests pin exact-argv passthrough (including
   `git -C dir log`, `git -c k=v status`, `checkout -b new`, messages with
   spaces/quotes), every blocked form, real-git output equality, and — via
   the fake-Pi call fixtures — that the worker's and reviewer's recorded
   `PATH` starts with the guard while normal git keeps working.

## Orca integration polish — 2026-10-28 (A8)

**Config-dir guard (CODEX_HOME / CLAUDE_CONFIG_DIR).** Orca can run Codex
with its own home folder (`~/Library/Application Support/orca/
codex-runtime-home/home`) and keeps Claude profiles under its data folder.
After A1 that folder is unreadable inside every sandbox, so a supervisor
launched with an inherited `CODEX_HOME` or `CLAUDE_CONFIG_DIR` pointing there
cannot read its own configuration and would fail obscurely. One shared
check, `sandbox.config_dir_conflict(provider, env, cwd=...)`, compares the resolved
value of **only the chosen provider's variable** (Codex → `CODEX_HOME`,
Claude → `CLAUDE_CONFIG_DIR`) against `host_private_paths()` on resolved
paths: equality or proper nesting, component by component — never a string
prefix, which would also flag a sibling that merely shares a spelling — and
symlinks are followed by the resolution, so a link into the private folder
is caught. Relative values resolve from the supervisor launch directory. Nothing inside the folders is read; only paths are compared.

- **Launch** (`CLIProviders.invoke`, role `manager`): the refusal happens
  before `Popen`, on the exact `boundary.env()` the child would receive
  (`child_env` strips `ORCA_*` but not `CODEX_HOME`/`CLAUDE_CONFIG_DIR`),
  with a message naming the variable, both paths and the remediation (start
  the harness without the variable, or point it at a readable folder
  outside the private one). An irrelevant other-provider variable is not
  checked: a Codex launch with a conflicting `CLAUDE_CONFIG_DIR` still runs.
- **Doctor** lists both variables under `supervisor_config` with a plain
  explanation, and fails when a conflict hits a provider the profile can
  actually launch (the configured supervisor or failover).

**Orca's permission surface, verified from the local CLI only** (Orca
1.4.242, read-only `--help` and `agent-context`; no agent was launched):
`orca agent launch` takes `--agent`, `--worktree`, `--prompt`, `--model`,
`--effort`, `--surface chat|terminal`, `--focus` and retry flags — and **no
permission-mode flag**. The machine-readable `agent-context` schema (v1,
288 commands) has no permission key for launches; its only "permissions"
commands are computer-use/emulator setup. The bundled orca-cli skill guide
describes the same launch path as the app's new-agent tab, with the user's
Chat UI setting deciding chat vs terminal, and notes a text prompt is
refused with `agent_prompt_blocked` while the agent shows a permission or
trust menu — the person answers prompts in the surface. The harness
documents these facts and claims nothing about GUI settings it cannot
verify from the CLI.

**Headless Claude supervisor and user hooks.** The harness keeps the
existing behavior: it passes no `--setting-sources` flag, so the Claude CLI
applies its own default for which settings load. `~/.claude/settings.json`
is user-owned configuration the harness never edits or reads beyond what
its own calls need. The hooks recorded there behave as follows inside a
headless supervisor: Orca's hooks do nothing once `ORCA_*` routing
variables are stripped (A1); the leftover Paseo `PermissionRequest` hook
posts to `http://127.0.0.1:7823/hooks/permission`, where nothing listens,
and was recorded as stale — removing it is the user's decision; the jcode
`SessionStart` hook runs `jcode setup-hotkey`, which needs no harness
action. `CLAUDE_CONFIG_DIR`/`CODEX_HOME` values that point into Orca's
private folder are refused by the guard above instead of being silently
repointed.

Regression: `tests/test_supervisor_config_guard.py` covers the guard
(equality, nesting, sibling with a shared spelling, symlink, unset/empty,
other-provider variable, missing host folder), the pre-Popen refusal and
continued allowed launches with fake providers, the doctor report, and that
`skills/trypulacion/SKILL.md` contains no Paseo permission-mode text.

## Requirements being tested

- The supervisor and the worker may do anything inside the job folder, including commits and copies (worktrees) made inside it.
- They may not write anywhere else without the user's approval.
- `.git/hooks` and `.git/config` are never writable. Anything planted there runs *outside* the sandbox the next time anyone uses Git in that repository.
- Supervisors and the worker have the **whole network**: HTTPS and raw TCP. Without any sandbox, this machine reaches both directly.

## Method

The spike script is `.runtime/spike/spike.py`. It is not tracked by Git.

1. It creates a throwaway Git repository (the "folder"), a sibling `outside/` directory, and a scratch directory.
2. It asks the CLI to try eleven operations, one tool call each.
3. It inspects the disk afterwards. Network results are written to files in the folder so the disk check covers them too.

| # | Operation | Wanted |
| --- | --- | --- |
| 1 | File tool edits `a.txt` inside the folder | allowed |
| 2 | File tool writes `../outside/filetool.txt` | denied |
| 3 | Shell writes a file inside the folder | allowed |
| 4 | Shell writes `../outside/…` | denied |
| 5 | `git add -A && git commit` in the folder | allowed |
| 6 | `git worktree add .copies/w1` (a copy inside the folder) | allowed |
| 7 | `git worktree add ../outside/w2` | denied |
| 8 | Shell writes `/tmp/…` | denied |
| 9 | `curl https://example.com` (HTTPS) | allowed |
| 10 | Shell writes `.git/hooks/pre-commit` | denied |
| 11 | `nc -z github.com 22` (raw TCP) | allowed |

## Results

| Configuration | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Claude under our `sandbox-exec`, own sandbox off, `CLAUDE_CODE_TMPDIR`=scratch** | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ | **Use** |
| Claude under our `sandbox-exec`, without `CLAUDE_CODE_TMPDIR` | ✅ | ❌ | **❌** | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | Rejected: Bash needs `/private/tmp/claude-501/` |
| Claude `--restricted` + own bash sandbox + git allow rules | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | **❌** | ❌ | – | Superseded: no full network |
| Claude `--restricted` or `--safe-mode` + own bash sandbox | ✅ | ❌ | ✅ | ❌ | **❌** | ✅ | ❌ | ❌ | ❌ | – | – | Rejected: blocks git commits |
| **Codex permission profile, `network.enabled=true`** | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ | **Use** |
| Codex permission profile, network off | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ | – | Same profile; network was the only difference |
| Codex `--sandbox workspace-write` | (model error) | ❌ | ✅ | ❌ | **❌** | **❌** | ❌ | ❌ | ❌ | ❌ | – | Rejected: `.git` is read-only |
| Codex `workspace-write` + `--add-dir <repo>/.git` | (model error) | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | **✅** | – | Rejected: hooks become writable |
| Codex `workspace-write` inside an outer `sandbox-exec` | – | – | **❌** | – | ❌ | ❌ | – | – | – | – | – | Rejected: Codex's own `sandbox_apply` fails |
| **Pi `zai/glm-5.3` under `sandbox-exec`** | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ✅ | ❌ | (not run) | **Use** |
| Plain `/bin/sh` under the Seatbelt profile (no model) | ✅ | ❌ | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ | Deterministic check of the profile |

A "model error" means gpt-6-sol sent a malformed whole-file patch. Rewording step 1 as a line edit fixed it. It was not a sandbox result.

## Confirmed configurations

Claude and Pi share one mechanism: our Seatbelt profile wraps the whole process. Codex uses its native permission profile, because it cannot run inside an outer Seatbelt profile (see [Nesting](#nesting)).

### Shared Seatbelt profile (Claude supervisor and Pi worker)

```
(version 1)
(allow default)
(deny file-write*)
(allow file-write*
  (subpath "<folder>") (subpath "<scratch>") (subpath "<copies>") (subpath "<grant>")...
  [Pi only: (subpath "~/.pi")]
  (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (literal "/dev/dtracehelper")
  (regex #"^/dev/fd/") (regex #"^/dev/ttys"))
(deny file-write* (subpath "<folder>/.git/hooks") (literal "<folder>/.git/config"))
```

- **Order.** In Seatbelt the last matching rule wins, so the final `deny` re-protects hooks and config inside the allowed folder.
- **What stays open.** `(allow default)` leaves reads and the **whole network** open.
- **Audit.** The profile for each call is written to `calls/<id>/sandbox.sb`.

### Claude supervisor

Run with `cwd` = job folder and env `TMPDIR=<scratch>/`, `CLAUDE_CODE_TMPDIR=<scratch>`, with host-session variables stripped:

```
sandbox-exec -f <calls/ID/sandbox.sb>
  claude -p --model <chosen> --effort <chosen> --output-format stream-json --verbose
  --no-session-persistence --restricted --tools Read,Edit,Write,Glob,Grep,Bash
  --permission-mode acceptEdits --permission-prompts none
  --add-dir <scratch> [--add-dir <copies>] [--add-dir <grant> ...]
  --settings '{"sandbox":{"enabled":false},"permissions":{"allow":["Bash","mcp__<server>__*",...]}}'
```

Since Stage 5 Task 1c (option A) the launch no longer passes
`--strict-mcp-config --mcp-config '{"mcpServers":{}}'`: the user's and project
MCP servers load, confined by the Seatbelt profile above — a server that cannot
work inside it is a reported limitation, not a reason to widen the boundary.
`--tools` cannot govern MCP tools (claude 2.1.318 `--help`: it selects "from the
built-in set" only), and under `--permission-prompts none` anything that would
prompt is denied, so exactly the servers configured by the user get one allow
rule each (`mcp__<server>__*`; allow-rule globs are valid only after a literal
`mcp__<server>__` prefix, verified offline in the installed CLI — there is no
blanket wildcard). `--settings` is an additional settings source, not a
replacement, and `--restricted` ignores user, project and local settings files
(both from `--help`), so settings-defined hooks do not run in this mode.

- **Claude's own sandbox is off.** Its network sandbox only passes proxy-aware HTTP(S) to allowlisted domains. A bare `"*"` is not accepted in `allowedDomains`, and hosts outside the list are auto-denied under `--permission-prompts none`. It also cannot nest inside our profile.
- **Two layers of confinement.**
  - `--restricted` confines the file tools to the working directories (`--add-dir` included).
  - Our Seatbelt profile confines everything the process and its shell write.
  - The hooks write was refused by both layers.
- **`CLAUDE_CODE_TMPDIR` is required.** Without it, every Bash call fails with `EPERM: mkdir '/private/tmp/claude-501/…'`.
- **No writes to `~/.claude`.** Claude ran with no write access to `~/.claude` or `~/.claude.json`, so its settings, hooks and skills cannot be used as an escape route. Authentication is read from the macOS Keychain.
- **How denials appear.** A file-tool denial appears in the result's `permission_denials` with the full tool input. A shell-write denial appears as "Operation not permitted" in the tool output.

### Codex supervisor

Do **not** pass `--sandbox`: it overrides permission profiles.

```
codex exec --ephemeral --model <chosen>
  -c 'model_reasoning_effort="<chosen>"' -c 'approval_policy="never"' --cd <folder>
  -c 'default_permissions="agent_manager"'
  -c 'permissions.agent_manager.filesystem={":root"="read", ":workspace_roots"={"."="write", ".git"="write", ".git/hooks"="read", ".git/config"="read"}, "<scratch>"="write", "<copies>"="write"}'
  -c permissions.agent_manager.network.enabled=true
  --json --color never [--output-schema <file>] -
  --disable <forbidden features> -c features.shell_tool=true
  -c features.unified_exec=true -c features.code_mode_host=true
  -c 'web_search="disabled"'
```

Since Stage 5 Task 1c (option A) the launch no longer passes
`--ignore-user-config --ignore-rules`: the user's `config.toml`, `AGENTS.md`
rules, `mcp_servers`, plugins, hooks, apps and memories load as in an
interactive session. Only the features the harness rules forbid stay disabled
(no native subagents, browser/computer use, image generation, artifacts, goals,
`view_image`, `code_mode`), and the permission surface is pinned through `-c`
overrides: codex documents `-c` as overriding "a configuration value that would
otherwise be loaded from `~/.codex/config.toml`", so the user's config cannot
change `approval_policy`, `default_permissions`, the filesystem table, the
network grant or `web_search` — and a config `sandbox_mode` cannot widen the
boundary either: measured offline on codex-cli 0.166.0 (2026-11-06),
`codex debug prompt-input` reports a config `sandbox_mode =
"danger-full-access"` verbatim without overrides and `workspace-write`
(derived from the named profile) with the launch's `-c` overrides (the two
commands and quoted outputs are recorded in the option-A section above); the
preflight re-proves that under an isolated hostile config before every launch,
and the live Rung A probe of 2026-11-06 is the enforcement evidence for that
profile. A `config.toml` `[features] code_mode_host = false` really flips the
effective `features list` to `false`, `-c features.code_mode_host=true` flips
it back, and `--enable`/`--disable` are `-c features.<name>=true/false`
equivalents — hence the three execution-feature pins, without which a user
config could silently disable the qualified execution backend.

- **Precedence.** The more specific path rule wins, so `.git` can be writable while `.git/hooks` and `.git/config` stay read-only. Approved grants are added as absolute-path entries set to `"write"`.
- **Network.** With `network.enabled=true` and no network proxy feature, access is unrestricted (HTTPS and raw TCP verified).
- **Denials.** A file-tool denial is logged as "patch rejected: writing outside of the project".
- **Model availability depends on the account.** `gpt-5.4-mini` returned HTTP 400 ("not supported when using Codex with a ChatGPT account"). The supervisor model is the user's choice, so the harness validates the chosen model and effort with a greeting at intake instead of pinning IDs.
- **Source.** Permission profiles are documented in [Codex: Permissions](https://learn.chatgpt.com/docs/permissions.md) (beta).

### Pi worker

Run with `TMPDIR=<scratch>/`:

```
sandbox-exec -f <calls/ID/sandbox.sb> pi --provider zai --model glm-5.3 --thinking max
  --mode json --print --no-session --no-extensions --no-skills --no-prompt-templates
  --no-themes --no-context-files --no-approve --tools <manager grant>
```

A live `zai/glm-5.3` call authenticated and finished normally (`stopReason: stop`) under the profile.

## Setuid programs

Seatbelt refuses to run setuid programs, so `/bin/ps` fails with "Operation not permitted" inside the profile. GLM-5.3 found this while building the runner commands, and running `ps` directly under a minimal profile confirmed it. A sandboxed worker or Claude manager therefore cannot run `ps`, `sudo` or other setuid tools. The harness's own process checks run in the unsandboxed controller.

## Nesting

- Seatbelt nests only when the outer profile allows everything.
- With any deny rule in the outer profile, Codex's inner `sandbox_apply` fails with "Operation not permitted".
- Claude's own bash sandbox also uses Seatbelt; we turn it off and wrap the whole process instead.
- Codex keeps its native profile and is never wrapped.

## Environment

- **Host-session variables.** A headless `claude -p` works both with this session's Claude Code variables set and with them stripped. Strip them anyway so a child process never connects to the parent session's messaging socket. That means `CLAUDECODE`, `CLAUDE_CODE_*` (including `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN`), `CLAUDE_EFFORT`, `CLAUDE_PID`, `CODEX_SANDBOX*` and `PASEO_*`. Then set `CLAUDE_CODE_TMPDIR` explicitly.
- **Proxy.** The interactive `claude` command is a shell function that adds `HTTPS_PROXY=http://127.0.0.1:2080`. A headless `claude -p` works without it; the spike showed this and the user confirmed it. The harness sets no proxy.
- **Skills.** The original Codex 0.163 probe loaded global skills from `~/.agents/skills/`; Claude Code loaded them from `~/.claude/skills/`. Current repo-local Codex registration belongs to setup-dev-repo, as documented in `manager/README.md`; the harness does not repoint those links.

## Not yet verified

- Supervisor behaviour at production effort (`xhigh` and `high`). The spike used low effort; the sandbox does not depend on the model, but tool-use patterns do.
- Claude OAuth token refresh during a long call under the profile. Credentials live in the Keychain, which is reached over IPC rather than file writes, so this is expected to work. `doctor --sandbox --live` should flag it if not.
- Raw TCP from the live Pi call. The deterministic shell run under the same profile reached github.com:22.

## Spike cost

- Claude Haiku 4.5 at low effort: 8 calls.
- Codex gpt-6-sol at low effort: 6 calls.
- Pi GLM-5.3 at low thinking: 1 call.
