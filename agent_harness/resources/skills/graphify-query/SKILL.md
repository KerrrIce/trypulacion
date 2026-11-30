---
name: graphify-query
description: Query this call's assigned code graph with the bounded graph_query tool for navigation context, then verify findings against the cited files
---

# Graphify query (harness)

`graph_query` asks one bounded neighbourhood question about the code graph the
controller published for this call's exact base snapshot and folder scope. It
is read-only navigation context, nothing more.

## How to ask

- Ask a question that names real identifiers (`how does tools/cli.py use
  Greeter?`), or pass `seeds`: exact node labels, node ids or scope-relative
  file paths that an earlier graph result returned.
- `mode: bfs` gathers broad surrounding context; `mode: dfs` follows one chain.
  `depth` is 1..4, at most 8 seeds, and `budget_tokens` is optional (the
  binding's limits always cap it).
- On `no_match` or `ambiguous`, rephrase using the candidate labels and files
  the result lists. Never guess relationships the graph did not return.

## Reading a result

- `freshness`: `matches_working_tree` (your checkout still matches the indexed
  corpus), `stale_for_working_tree` (baseline navigation of the indexed
  snapshot — this call may have edited files since dispatch), `uncertain`, or
  `matches_reviewed_snapshot` (an immutable review export).
- `sources` cite scope-relative files with their indexed sha256; `coverage`
  reports skipped inputs. Results are hints: they never prove completeness and
  never count as tests or review approval.

## Verify and report

- Verify every important finding by reading the cited files, and for
  implementation roles by running the tests.
- Cite graph findings as normal evidence strings in the existing version-2
  role report; there are no new report fields.

## Never

- Never build, install, refresh or edit graphs, and never name graph paths,
  executables or build/prepare operations: `graph_query` accepts only the
  question/seeds/mode/depth/budget arguments above.
