# Graph context (optional)

On-demand part of the `trypulacion` skill; the core rules and launcher are in SKILL.md beside this file. Read this for architecture investigation, cross-module debugging or refactoring, and impact-aware review.

Graph context helps for architecture investigation, cross-module debugging or refactoring, and impact-aware review; skip it for small precise edits. Check availability, then prepare once per scope:

```sh
trypulacion graph status
trypulacion graph prepare
```

`graph prepare` is a controller operation: it captures the scope, builds or reuses the indexed graph and returns a binding file. Query that binding, never the graph files:

```sh
trypulacion graph query --binding BINDING.json --question "How does error handling reach the CLI?"
trypulacion graph query --binding BINDING.json --seed helper --mode dfs --depth 3
```

## Stage refreshes (accepted stages)

Every accepted stage gets a Graphify refresh of its accepted snapshot — an immutable export taken under the brief repository lock, then built (or reused) by the controller with NO model call (Graphify's structural extractor needs none). The engine queues it at headless acceptance; an interactive manager records one with:

```sh
trypulacion interactive accept --stage job-1:3 [--commit REV]
trypulacion maintenance run          # run queued graph refreshes now
trypulacion maintenance status       # per-stage refresh state (ready/reused/failed/held, graph id)
```

A refresh builds from the accepted snapshot's export only: later commits in the checkout never change an accepted stage's graph, and a stage that changed only documents reuses the same graph id. The build runs inside the read-isolated helper sandbox (read: the task's export plus the Graphify interpreter; write: its staging/temp/cache only; no network). A host that cannot enforce that sandbox holds the refresh (`needs_setup`) — it never falls back to an unsandboxed build, and a failed refresh is never marked current. A settled refresh releases its frozen export once nothing can retry the task (a held or failed-with-attempts-left task keeps its, and `graph prune` sweeps leftover and orphaned exports).

## Stage bindings (distribution)

Every successful refresh publishes a **stage binding** under `graphs/stage-bindings/` — repository, worktree, scope, the accepted snapshot/tree, graph id — plus a normal working-tree binding document. Two places consume them:

- `trypulacion interactive state` (and every re-injected state block) reports the worktree's newest stage binding as `graph_binding`, with `freshness` relative to the current HEAD: `matches_working_tree`, `stale_for_working_tree`, or `historical` (an older ready binding kept as evidence while the newest refresh is pending, held or failed — those states are always reported explicitly, never as a current graph).
- A fresh Pi implement/verify call that selects `harness:graphify-query` reuses the newest stage binding whose indexed tree and scope equal the call's base (both verified; otherwise the per-call prepare runs as before). Running/resumed calls and reviews keep their pinned bindings unchanged.

Pruning protects these graphs: the newest stage binding per worktree, the graphs named by state snapshots of still-active sessions, and unfinished refresh tasks never lose their artifacts — the `graph prune --dry-run` preview lists each protection with its reason.

Read `freshness.state`: `matches_working_tree` (checkout still matches the indexed corpus), `stale_for_working_tree` (the checkout changed since indexing; results describe the indexed snapshot), `uncertain`, or `matches_reviewed_snapshot` (an immutable review export). Results are bounded navigation hints with source paths; verify them in the source. Use exact labels or file paths as seeds. They are never test or review evidence, and no query builds, installs or modifies graphs.
