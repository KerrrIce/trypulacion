# Graphify 0.9.92 → 0.9.96 compatibility audit (stage B1)

Status: accepted; 0.9.96 added to the allowlist.

Compared the installed sources of `graphifyy` **0.9.92** (`.test-tmp/graphify-src/0.9.92/`,
interpreter `.test-tmp/graphify-0.9.92/bin/python`) against **0.9.96**
(`.test-tmp/graphify-src/0.9.96/`, interpreter
`~/.local/share/uv/tools/graphifyy/bin/python`, the operator's uv tool
install). Method: `diff -ru` over the `graphify/` package plus `pyproject.toml`
(8,244-line diff; one new module `extractors/yaml_config.py`), full read of every
hunk touching the six dependency areas, plus empirical probes on **both**
interpreters through `agent_harness.graph_adapter.GraphifyAdapter` with fixtures
under `.test-tmp/b1-probes/` (probe script `probe.py`, results `results.json`;
all 39 checks passed on both versions). The harness `.svn` ceiling layout
(`<prep>/.svn` + `<prep>/corpus`, ancestor `.gitignore`/`.graphifyignore`
containing `tools/`, `GIT_CEILING_DIRECTORIES` set by the adapter) was reproduced
exactly.

## Audited areas

| Area | Verdict | Evidence | Adapter change needed |
| --- | --- | --- | --- |
| (a) `extract` CLI path: `--code-only`, `--no-cluster`, `--out`, output at `graphify-out/graph.json` | unchanged | `cli.py` extract flag parsing identical (no new/removed flags); `paths.py` only gains a Windows long-path helper; `.graphify_root` next to graph.json already written by 0.9.92. Probe: 3-file corpus extracts on both, `nodes=10 edges=15`, identical file layout under `--out` (`graph.json`, `manifest.json`, `.graphify_root`, `cache/ast/`), nothing written outside `--out` (tree hash before/after) | none |
| (b) graph JSON shape: `nodes`/`edges` (no `links`), `id`/`label`/`source_file`/`source_location`, `relation`/`confidence`, `input_tokens`/`output_tokens` | unchanged | Top-level keys `nodes, edges, hyperedges, input_tokens, output_tokens` identical in both probe graphs; node/edge record key sets byte-identical; tokens `0/0`. `build.py` changes (`_alias_index` shared with the raw write path, `_fold_confidence` extended to nodes) are deterministic and shape-preserving | none |
| (c) `graphify.serve` privates `_read_graph`, `_score_query`, `_pick_seeds`, `_bfs`, `_dfs`, `_traversal_view`, `_query_terms`, `find_node_ambiguity`, and `graphify.affected.resolve_seed` | unchanged (signatures, kwargs, return shapes) | All definitions byte-identical in the diff except `find_node_ambiguity`'s helper `_rivals_across_files`, which now groups by `(repo, source_file)` — single-repo graphs (the harness's) group by `source_file` exactly as before. `resolve_seed` unchanged; `_prefer_file_node` gained a `path_file_nodes` pass (same signature/return). `serve.py` additions (`_query_name_refusal`, `_near_miss_message`) live in the CLI query path, not the bootstrap. Probe: `check_api_surface` passes; question query `ok` (same seeds/ids/calls-edge `EXTRACTED` + `L6`), duplicate symbol `ambiguous` (candidates `lib/core.py`, `tools/dup.py`), unknown seed `no_match`, symbol seed `ok`, on both versions | none |
| (d) ignore-file discovery: `_find_vcs_root`, `_VCS_MARKERS`, `_load_graphifyignore`, `.graphifyrc`, git global excludes / `info/exclude` / `ls-files` | unchanged | None of these functions appear in the diff; `rcfile.py` only switches to `utf-8-sig` (BOM) — no new config file, no new home-directory input. New env var `GRAPHIFY_REBUILD_TIMEOUT` is read only in `hooks.py`/`watch.py`, and the adapter scrubs all `GRAPHIFY_*` anyway. Probe: with `<prep>/.svn` both versions keep `tools/cli.py`; without the marker both drop `tools/` (ancestor ignores apply) — the AM-008 mitigation still works and the probe is meaningful | none |
| (e) `CODE_EXTENSIONS`, admission/skip logic (`_SKIP_FILES`, `_SKIP_DIRS`, `_is_sensitive`) | **changed-compatible** | `.yaml`/`.yml` moved from `DOC_EXTENSIONS` to `CODE_EXTENSIONS` (#2214): 112 → 114 extensions, new deterministic `extractors/yaml_config.py` (PyYAML `safe_load_all`, config-vs-data gated, ≤1 MiB, ≤500 pairs). `_is_noise_dir` additionally prunes `obj`/`bin` only when MSBuild markers are present. `_SKIP_FILES`/`_SKIP_DIRS`/`_is_sensitive` identical. Probe: same Python fixture → identical node ids and counts on both; a `config.yaml` fixture yields zero nodes on 0.9.92 but a file node + 7 key nodes on 0.9.96 | none mechanically: the harness reads the admitted extension set from the toolchain probe (`code_extensions`) and hashes it into graph identity, so YAML-containing scopes automatically get new (larger, correct) graphs. B2 tests that assert exact source lists may need YAML awareness |
| (f) direct-query side effects; new network/LLM paths from code-only extract with `GRAPHIFY_BACKEND=none`; new dependencies | unchanged (one new hard dep, already installed) | `_touch_query_stamp` and `querylog.py` byte-identical, and the bootstrap never runs the CLI query path. Probe: queries write nothing next to the graph (tree hash before/after). `llm.py` changes are model-backend-only (Ollama/OpenAI request sizing); `ingest.py` network capture is not reachable from `extract`. Probe: extract with `ANTHROPIC_API_KEY=fake`, `OPENAI_API_KEY=fake`, `GEMINI_API_KEY=fake`, `GRAPHIFY_BACKEND=anthropic` in the parent env still yields `tokens 0/0` and all sources; a direct CLI extract with fake keys, `GRAPHIFY_BACKEND=none` and `socket.connect`/`socket.create_connection` monkey-patched to raise completes normally (exit 0, graph written) on both versions — no network attempt. New `cost.json` ledger (`_record_extract_cost`) is written only when token counts are non-zero, i.e. never in code-only mode. `pyproject.toml` adds one runtime dependency `pyyaml>=6.0` (present in the 0.9.96 env: 6.0.3); optional-extra pins only otherwise | none |

## Cross-version fixture comparison

Same 3-file corpus (`lib/core.py`, `tools/cli.py`, `tools/dup.py`): identical
node id sets (10 nodes), identical edge counts (15) and relation histogram
(`contains` 5, `calls` 4, `imports` 2, `method`/`imports_from`/`rationale_for`/
`uses` 1 each) on both versions. The YAML fixture (`config.yaml` + `app.py`)
differs exactly as area (e) predicts: 0.9.96 adds `config.yaml` to `sources`
with 8 structural nodes. The toolchain fingerprint differs (package digest
`f2616a27…` vs `91aafbbe…`, code_extensions 112 vs 114, `pyyaml` in the
dependency list), so graph ids change and 0.9.96 graphs are rebuilt, never
reused — the upgrade path the plan expects.

Other differences outside the adapter surface (for the record): AST cache
schema bumped 17 → 27 (irrelevant: each harness build gets fresh staging under
`--out`); extractor improvements (C# delegate/Kotlin typealias/Swift macro/SQL
dispatch/Rust crate scoping); labels now pass `redact_secrets` before
truncation; manifest gains an `ast_empty` marker; CLI `query` exit codes
distinguish ambiguity (`EXIT_AMBIGUOUS`). None touch the six dependency areas.

## Verdict

**0.9.96 can be added to `SUPPORTED_GRAPHIFY_VERSIONS` as is.** All six
audited surfaces are unchanged or changed-compatible; no adapter,
bootstrap-branch or ignore-mitigation change is required. The expected stage-B2
work is exactly the plan's items 4–5: version-parametrize the ~9 hard-coded
`"0.9.92"` test assertions, run the real adapter/storage/query/Pi-probe suites
against both interpreters, and keep the ancestor-ignore and no-model-call
guards per version. The only behavioural difference operators will notice is
that YAML config files in indexed scopes now contribute nodes (area e).

---

# Graphify 0.9.96 → 0.9.97 compatibility audit (fixed-version support)

Status: accepted; 0.9.97 added to the allowlist (Task 1 of
`.docs/plans/2026-10-28-graphify-0.9.97-compatibility.md`).

The operator keeps the installed Graphify at **0.9.97** and the harness now
supports it alongside 0.9.92/0.9.96. The harness never manages that
installation: upgrading or changing it stays an operator-owned manual step.

Compared the **0.9.96** source snapshot
(`harness-dev/.test-tmp/graphify-src/0.9.96/`, read-only; no 0.9.96
interpreter exists anymore, so 0.9.96 is *not* re-run here — its prior audited
support stands unchanged) against the **0.9.97** build actually installed:
`~/.local/share/uv/tools/graphifyy/bin/python`. Method: `diff -ru`
over `graphify/` plus `pyproject.toml` (24 files, 1,484-line diff), full read
of every hunk touching the six dependency areas, plus empirical probes through
`GraphifyAdapter` (fixture corpus of `tests/test_graph_adapter.py`, scratch
under `.test-tmp/graphify-0.9.97-qualification/`, probe script `probe.py`,
results `results.json`; **32/32 checks passed** — including the same probes
re-run on the existing 0.9.92 interpreter as a behavioral cross-check).

## Build provenance (the exact tested build)

- Installed distribution: `graphifyy 0.9.97` under
  `.../uv/tools/graphifyy/lib/python3.14/site-packages/graphify/` (96 `.py`
  files), `direct_url.json` = `file://<home>/Harness/GhClonedTools/graphify`
  with `dir_info: {}` — a **non-editable** local install, so the tool env holds
  a copy, not a link to the checkout.
- Source checkout `~/Harness/GhClonedTools/graphify`: clean at
  `0a8cd4e1e342235fe53e881fb5d591bf0460071f` (`chore: bump version to 0.9.97`);
  read-only here, unchanged by this work.
- Byte-identity: the same path/name+sha256 digest scheme the adapter's
  toolchain probe uses hashes both the installed package and the checkout's
  tracked `graphify/**/*.py` to the identical
  `053a6d96123fedc1ef0c3df8d1be9a551271af7c67fc8f3a7eec3d8523f75e4e`
  (96 files each) — the installed build is byte-identical to that commit.
- Release-tag evidence (read-only `git ls-remote`): upstream
  `refs/tags/v0.9.97` (tag object `a26a9410`) peels to **exactly
  `0a8cd4e1e342235fe53e881fb5d591bf0460071f`**. The earlier concern — no local
  tag matching `*0.9.97*` — is resolved: the tag exists upstream; the clone
  simply had not fetched it. The tested build therefore **is** the published
  `v0.9.97` release content, not an untagged stray build.
- Toolchain fingerprint (0.9.97): python 3.14.8, 114 code extensions, package
  digest `053a6d96…` (0.9.92: `f2616a27…`), dependency set identical to 0.9.96
  (0.9.92's set plus `pyyaml` 6.0.3); `pyproject.toml` only floors `anyio` in
  the optional `mcp` extra. Graph identity changes with the fingerprint, so
  0.9.97 graphs build fresh and never reuse 0.9.92/0.9.96 artifacts.

## Audited areas (0.9.96 → 0.9.97)

| Area | Verdict | Evidence | Adapter change needed |
| --- | --- | --- | --- |
| (a) `extract` CLI path: `--code-only`, `--no-cluster`, `--out`, output at `graphify-out/graph.json` | unchanged | `cli.py` diff touches only the `query`/`explain` help intercepts (adapter never runs those); `paths.py` not in the diff. Probe: extract works, layout `graph.json`, `manifest.json`, `.graphify_root`, `cache/ast/v0.9.97-s29-g7154a062ba57/` | none |
| (b) graph JSON shape: `nodes`/`edges` records, tokens fields | unchanged | `build.py`: `_lost_saved_nodes` gains an optional `folded` kwarg (not consumed by the bootstrap); raw-write path only *drops* edges missing `relation` (extractor edges always carry one — none dropped in probes) and folds aliases on JSON-loaded graphs (not the fresh code-only path). `extract.py` redacts rationale labels (shape-preserving). Probe: top-level keys and node/edge record key sets byte-identical to 0.9.92; identical node ids (7) and edge count (13) on the 2-file corpus | none |
| (c) `graphify.serve` privates + `graphify.affected.resolve_seed` | **changed-compatible** (one helper behavior) | `serve.py` diff is exactly four new English stop-words (`get/gets/got/getting`) in `_query_terms`' filler filter; `_read_graph`, `_score_query`, `_pick_seeds`, `_bfs`, `_dfs`, `_traversal_view`, `find_node_ambiguity` untouched; `affected.py` not in the diff at all. Probe: `check_api_surface` passes; question BFS `ok` with identical seeds/nodes/edges/counts to 0.9.92 on the same question; symbol/file/DFS seeds, duplicate-symbol `ambiguous` (candidates `lib/core.py`, `tools/dup.py`), unknown `no_match` all as before. The stop-word delta is real but filter-only: `"how does main get helper value"` seeds `get` on ≤0.9.96 and drops it on 0.9.97 — query rankings can change for questions containing those words; explicit seed resolution and response shapes remain unchanged | none |
| (d) ignore-file discovery / ancestor-ignore ceiling | unchanged | `_find_vcs_root`, `_VCS_MARKERS`, `_load_graphifyignore`, `.graphifyrc`, git excludes unchanged; `detect.py` only adds pruning of linked Git worktrees whose `.git` is a *file* pointing at a commondir — impossible in the controller's fresh staging export (admitted plain files only). Probe: `<prep>/.svn` ceiling keeps `lib/core.py` + `tools/cli.py` with ancestor `.graphifyignore tools/` above it; without the marker `tools/` drops on both 0.9.97 and 0.9.92 exactly as before (AM-005/AM-008 mitigation intact and still observable) | none |
| (e) `CODE_EXTENSIONS`, admission/skip logic | unchanged | `CODE_EXTENSIONS` still 114 entries (toolchain probe); `_SKIP_FILES`/`_SKIP_DIRS`/`_is_sensitive` not in the diff; per-language extractor changes (OCaml/SystemVerilog/Markdown/YAML spelling/Razor/Terraform/COBOL/Blade/Pascal/VB.NET/Fortran, Python lexical scoping in `extractors/engine.py`) alter only which symbols some languages yield, never the record shapes or admission rules; AST cache schema 27 → 29 is irrelevant (each build stages fresh under `--out`) | none |
| (f) query side effects; network/model paths from code-only extract; dependencies | unchanged | `serve.py` query-stamp/`querylog.py`/`llm.py`/`ingest.py`/`hooks.py`/`watch.py` not in the diff; `cli.py` query-path help intercept is not exercised by the bootstrap. Probe: question+seed queries leave the output tree byte-identical, no `cache/last_query_stamp`; poisoned env (`GRAPHIFY_BACKEND=anthropic` + fake Anthropic/OpenAI/Gemini/DeepSeek keys) still `0/0` tokens with full sources; direct CLI extract with `socket.connect`/`create_connection` monkey-patched to raise exits 0, writes the graph, `0/0` tokens — no network attempt. Base dependency set unchanged vs 0.9.96 | none |

## Verdict

**0.9.97 can be added to `SUPPORTED_GRAPHIFY_VERSIONS` as is — no adapter
behavior change is required; only the version gate blocked it.** All six
audited surfaces are unchanged or changed-compatible. The query stop-word filter addition (area c) can remove all terms from a
question consisting only of the new stop-words; the existing no-match
response contract still applies. Per-language extractor fixes can change
individual graph contents without changing the admission or record-shape contracts.
Qualification ran against the exact installed build identified above; the
release-wide claim rests on the byte-identity + upstream `v0.9.97` tag peeling
to the same commit, so no provenance gap remains open. Outer-host-only
verifications (real Seatbelt/Pi loader probes, full integrated suite) are the
manager's acceptance step and are not claimed here.
