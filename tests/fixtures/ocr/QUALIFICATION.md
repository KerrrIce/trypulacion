# OCR qualification record — offline (Task 8a) plus the recorded live shape (Task 8d)

Every shape `agent_harness/reviewers.py` parses was qualified offline against
the installed Open Code Review binary — **v1.13.6 (891df1b6) darwin/arm64**
(`/opt/homebrew/bin/ocr`, a node launcher over the Go binary at
`.../open-code-review/node_modules/@alibaba-group/ocr-darwin-arm64/bin/opencodereview`;
the user's `~/Library/pnpm/bin/ocr` is a POSIX shim over the same package).
No LLM call was made and no credential or `~/.opencodereview/sessions`
content was read at any point: the only real-`ocr` invocations were
`--version`, `--help` and `review --preview` on a throwaway scratch
repository. How each fact was qualified:

| Fact | Qualified from |
| --- | --- |
| `--version` line `open-code-review v1.13.6 (891df1b6) darwin/arm64` | run |
| `review --preview --format json` document below | run on a scratch repo (`--from`/`--to` synthetic commits; merge-base semantics confirmed: `delegate preview` echoes `merge_base`) |
| result fields (`session_id`, `summary`, `comments`, `warnings`, `run_failure`, `ocr_version`, `exact_range`, `diff_commit`, `duration_seconds`, `token_budget_reached`, coverage/manifest fields) | the binary's embedded struct tags (`strings`), names listed below; the **live success shape is now recorded** (Task 8d, below) and its nesting verified from that fixture — unrecognized shapes still fall to unknown completeness (a hold), never a pass |
| comment schema (required `content`, `existing_code`, `category`, `severity`, `path`; optional `suggestion_code`, `start_line`, `end_line`) | the binary's embedded tools JSON (`code_comment` parameters) |
| severity enum — schema `critical | high | medium | low`; the live/help spellings add `major`, `minor`, `info`, `suggestion` (harness mapping: critical→critical; high/major→important; medium/minor/low/info/suggestion→minor) | the embedded schema, the viewer's severity chips and the recorded live fixture |
| category enum `bug | security | performance | maintainability | test | style | documentation | other` | the same embedded schema |
| embedded review toolset is read-only: `code_search`, `file_read`, `file_read_diff`, `file_find` (reads) + `code_comment`, `task_done` (reporting) — no write, shell or network tool | the binary's embedded tools JSON; `--tools` exists for a custom file but the default is `(embedded)` |
| sessions live in `$HOME/.opencodereview/sessions/` and **no flag or dedicated env var overrides it** — the scratch `HOME` is the only lever | `ocr session --help` text ("persisted to ~/.opencodereview/sessions/") and the binary's strings (only `OCR_LLM_*`, telemetry and update env vars exist) |
| `--max-tokens-budget` "checked before every LLM round … Partial results are published and review exits 0" — a token cap, never a dollar cap | `ocr review --help` |
| a rule file `{"include": ["**/*"]}` passed with `--rule` overrides the default path exclusions: a changed test file becomes reviewable (`reviewable_count` 2, `excluded_count` 0), while `{"default_exclude_patterns": []}` and `{"exclude": []}` change nothing | run on the scratch repo (`--preview` only, no model call; OCR v1.13.6) |
| `ocr rules check --rule <file> tests/test_a.py` still reports the system built-in Python rule — the built-in review rules keep applying alongside a `--rule` file | run |
| `--timeout` is a concurrent-task budget in minutes (default 15) | `ocr review --help` |
| flags used by the run: `--from --to --repo --format json --audience agent --background-file --output --timeout --max-tokens-budget --provider --model --effort` | `ocr review --help` |
| `ocr delegate` exists but is never used for reviewing (it would put review work back on the manager); `--preview` and `delegate` were used offline only to qualify formats | `ocr delegate --help`, spec Task 8a |

## The preview document (`review --preview --format json`, recorded verbatim)

```json
{
  "files": [
    {"path": "f.py", "status": "added", "insertions": 2, "deletions": 0,
     "will_review": true}
  ],
  "total_insertions": 2,
  "total_deletions": 0,
  "total_files": 1,
  "reviewable_count": 1,
  "excluded_count": 0
}
```

An excluded file carries `will_review: false` and an `exclude_reason` (for
example `unsupported_ext`, recorded from a `.txt` change). The scratch
repository's synthetic parent chain reproduced the package diff exactly, and
the preview over it listed exactly the package's changed files.

## The include-all rule (Stage 5 fix, 2026-11-09)

The approved live Part A1 found OCR's default path exclusions dropping
changed **test** files: the preview marked `tests/test_durations.py`
`will_review: false, exclude_reason: "default_path"`, and the harness
correctly blocked the review — with TDD nearly every change touches tests,
so OCR reviews would almost always block. Measured offline on v1.13.6
(scratch repository, `--preview` only, no model call; the two table rows
above): a rule file `{"include": ["**/*"]}` passed with `--rule` makes the
test file reviewable, and `ocr rules check --rule <file> tests/test_a.py`
still reports the system built-in Python rule, so the built-in review
rules keep applying; `{"default_exclude_patterns": []}` and
`{"exclude": []}` do NOT change the selection.

The fix in `agent_harness/reviewers.py`: `prepare_ocr_review` always
writes a scratch rule file whose `include` covers every path — merging,
never modifying, a configured `ocr_rule_file` (its content kept, its
`include` extended with `**/*`; an unreadable or malformed rule file is
refused) — and passes it with `--rule` to both the preview and the review
run; the pinned identity records the merged rule file's sha256
(`merged_from` names the user file). The changed-file verification stays
strict: a file still excluded after the rule (an explicit user `exclude`,
or a binary OCR cannot review) blocks with its `exclude_reason`.

## The result document (synthetic fixtures, plus the recorded live shape)

The live success shape **is recorded** (Task 8d): the sanitized raw JSON of
the approved 2026-11-09 live canary run lives at
`live_open-code-review_v1.13.6_891df1b6_darwin_arm64.json` and is the
qualified live success shape (mapped in the section below). The synthetic
fixtures below remain the failure and boundary shapes and follow the
field names the binary embeds for its result/summary/session structures —
`comments`, `session_id`, `warnings`, `run_failure`, `ocr_version`,
`summary.total_files`, `summary.completed_files`, `summary.failed_files`,
`summary.excluded_count`, `summary.files_reviewed`, coverage mappings
(`files`/`reused`/`failed`/`waived`), and `token_budget_reached` — and the
normalizer only trusts shapes it recognizes: anything else is a hold
(`unknown_coverage`), exit code 0 and an empty comment list never read as a
completed review.

The fixtures are fully synthetic (`session_id` values `synthetic-0001`
through `synthetic-0003`, invented files `app.py`/`new_module.py`); nothing
here originates from the user's repositories or OCR sessions.

## The recorded live shape (Task 8d, the 2026-11-09 canary)

`live_open-code-review_v1.13.6_891df1b6_darwin_arm64.json` — sanitized (no
key, no absolute home/scratch paths) — is the shape OCR v1.13.6 `--format
json` actually emits, and `normalize_ocr_result` reads it exactly:

- **Completeness** (all must hold, else the named hold): the top-level
  `status` and the `manifest.terminal_state` are both `complete`
  (`run_failed` names whichever is not); `manifest.input.resolved_base`/
  `resolved_head` equal the prepared **scratch** commits (`range_mismatch`;
  a range the expected context cannot verify is `unknown_coverage`, never
  a pass); every expected changed file is in `coverage.completed` ∪
  `coverage.reused` by path and `coverage.failed` is empty
  (`incomplete_coverage` with the missing/failed paths); any
  `coverage.waived` item is reported in `coverage.waived`, and a waived
  **changed** file is not complete (`incomplete_coverage` naming it);
  `tool_calls.failure` is 0 — **the chosen rule**: any tool failure holds
  the review as `tool_failures` (count and first detail named), because
  findings may rest on reads that failed. Priority order when several
  gates trip: `run_failed` → `range_mismatch` → `tool_failures` →
  `incomplete_coverage`. Unrecognized shapes still hold as
  `unknown_coverage`.
- **Findings** from `comments[]`: `path` → file, `start_line`/`end_line` →
  range, `severity` per the mapping above, `category` kept, `content` →
  the finding's message, `suggestion_code` kept as the suggestion; the
  long `thinking` is **not** stored in the normalized result — the raw
  output stays the artifact of record.
- **Usage**: `summary`'s `input_tokens`/`output_tokens`/
  `cache_read_tokens`/`total_tokens` and `manifest.elapsed_ms` land in the
  version-1 result's `usage` (unreported fields stay `null` — unknown,
  never zero).

## The gated live canary (Task 8c) — written, not run

`tests/test_ocr_reviewer.py::LiveOcrCanaryTests::test_one_bounded_live_review`
is the plan's "separately authorized bounded live canary". It is WRITTEN but
never runs in any suite: it skips with an `OUTER-HOST-ONLY:` reason unless the
outer host sets `AGENT_MANAGER_LIVE_OCR=1`, and the manager runs it only after
the user approves that exact run. Its bounds: one review of one task-owned
scratch repository whose head changes the ~30-line Python file
(`canary_window.py`) carrying one planted defect (an off-by-one in
`window_average`'s loop bound that drops the last window) AND edits a test
file (`tests/test_canary_window.py`, whose added test is the one the
defect fails — the Stage 5 fix's proof that changed test paths are
reviewed) against a short
spec; the real production path — `prepare_ocr_review` → `run_ocr_review` →
`normalize_ocr_result`, with the evidence package built in
`WorkerCalls.review`'s exact shape through the production helpers — with the
configured provider/model/effort, credentials by reference, an
`ocr_token_budget` of 150000 and `ocr_timeout_minutes` of 10. The canary
asserts a complete result, coverage of the changed files, at least one finding
on the planted defect's file (a sane line range when OCR gives one), mapped
severities, no synthesized specification verdict, byte-identical repository
refs/HEAD/index, and the api_key in no artifact, record or log the run wrote
(read in-process inside the gated body only to grep for it, never printed).

With `AGENT_MANAGER_LIVE_OCR_RECORD=1` also set, the run saves its raw OCR
JSON — sanitized: no key, no absolute home or host-specific scratch paths
(both spelled `<home>`/`<scratch>`) — to
`tests/fixtures/ocr/live_<ocr version>.json` and prints a one-line summary
(status, coverage, finding count, tokens when reported). **The live
result-JSON shape is pinned from that recorded fixture** (2026-11-09, both
runs): this document names it the qualified live success shape above, the
normalizer's recognized shapes are re-checked against it by
`tests/test_ocr_reviewer.py::OcrLiveShapeTests` (the recorded fixture and
six hold variants), and the gated canary — which now also passes the
prepared scratch commits to `normalize_ocr_result` — must pass on its next
manager-run attempt with this parser.

## The timing budget and the session-log usage observation (Stage 5, 2026-11-10)

`ocr review --help` (v1.13.6) documents `--timeout` as a "concurrent task
budget in minutes, including LLM requests and retries", with an
**independent per-request timeout of 300 s** (`OCR_LLM_TIMEOUT`): the
budget is **not a hard kill**. In the coalesced benchmark the completed
candidate-2 review `eaf029bf212f` finished 11.6 s over its 10-minute
budget (controller `elapsed_seconds` 611.747 against OCR's reported
`elapsed_ms` 611630 — legal, because the controller deadline wraps the
budget with a 120 s grace), and candidate-3 `78b8981dfd57` issued a new
model request 60 s after its budget expired before the controller killed
it at the deadline (`elapsed_seconds` 720.009, `timed_out`, no result
document). Since Stage 5 (`docs/plans/specs/s5-ocr-observed-usage.md`)
every run record `run_ocr_review` returns carries an additive `budget`
block — `ocr_timeout_seconds` (`--timeout` minutes × 60),
`deadline_seconds`, `grace_seconds`, and a `status` of `within_budget`,
`over_budget_within_deadline` or `deadline_exceeded` (from the
controller's monotonic elapsed time) — so a legal-but-over-budget run is
labelled instead of silent.

OCR also writes a per-session JSONL log under the scratch
`home/.opencodereview/sessions/<project>/<uuid>.jsonl` (one JSON object
per line, field `type`): `session_start`; `session_end` (present only
when OCR ended normally); `llm_request` (`request_no`, `timestamp`);
`llm_response` (`duration_ms`, `usage.prompt_tokens`/
`completion_tokens`/`cache_read_tokens`/`cache_write_tokens`); `llm_error`
(`duration_ms`, `error`, `request_no`); and ignorable `tool_call` /
`review_item_done` events. The public `observe_session_usage(session_dir)`
in `agent_harness/reviewers.py` sums these logs — every `*.jsonl`
recursively, files over 20 MiB refused, unparseable lines ignored — into
the run record's additive `session_usage` block. It is an observation of
the session log, **distinct from OCR's reported `usage`** (the `summary`
tokens and manifest `elapsed_ms`, which stay `None` when OCR leaves no
result document): exact when `complete` is true (one log file, a
`session_end`, nothing unfinished, at least one response — then the sums
reconcile with OCR's own totals), otherwise a **lower bound** that
excludes any request still in flight; a token field not carried as a
plain integer by every response is unknown (`None`), never zero and never
a coerced bool.

Live evidence reproduced from the retained coalesced-benchmark artifacts
(no model call): for the **completed** candidate-2 review the session log
holds 9 requests, 8 responses and 1 `llm_error` of 300002 ms (a provider
request that hit the 300 s per-request timeout and was retried — that one
event explains about half its elapsed time), and its sums reproduce
OCR's reported totals exactly (prompt 82871, completion 17192,
cache_read 57024, total 100063). For the **killed** candidate-3 review
the log still holds 11 completed responses (prompt 116078, completion
42036, cache_read 81024) plus one `llm_request` with no response — the
lower bound `session_usage` records with `unfinished_requests: 1`, while
the in-flight request's usage stays unknown. The synthetic-log tests in
`tests/test_ocr_reviewer.py` (`OcrSessionUsageTests`,
`OcrBudgetObservationTests`) mirror exactly these shapes; no real OCR
session log or `~/Library/Caches` content is read, copied or committed
anywhere.

## The single partial-coverage retry (Stage 5, 2026-11-14)

`run_review` re-runs an OCR review **exactly once**, and only, when OCR
itself reported partial coverage: the first attempt normalized to a held
`run_failed` result whose document top-level `status` is the string
`"partial"`, with exit code 0, no controller timeout, and a first attempt
no longer than **half** of the configured OCR budget
(`ocr_timeout_minutes` × 60) so a retry as slow as the first still fits inside it (the retry runs under its own full deadline, so the worst case is half the budget plus one full budget and grace) — a slower
first attempt skips the retry and records
`retry_skipped: "no_time_for_retry"`. Every other outcome keeps today's
single attempt: a complete result, a non-zero exit, a timeout or deadline
kill, an invalid result, `range_mismatch`, `tool_failures`,
`unknown_coverage`, `incomplete_coverage`, a blocked preparation, or a
budget/token stop. The retry is a fresh `prepare_ocr_review` with its own
scratch root, session dir and output file; when its preparation is
refused or blocked the FIRST attempt's held result stands with
`retry_skipped: "retry_preparation_failed: <reason>"` (never an
exception). The final result, status and artifacts come from the **last**
attempt, and the run record carries the earlier attempt additively —
`attempts` (its `elapsed_seconds`, `exit_code`, `timed_out`, `budget`,
`session_usage`, `failure_kind`, `scratch_root`) plus
`retry: {"count": 1, "reason": "partial_coverage"}` — while the result's
`usage` stays the final attempt's alone: the earlier attempt's observed
usage lives only in `attempts`, for a reconciler to add up. The offline
tests `tests/test_ocr_reviewer.py::OcrPartialRetryTests` pin every side
of the rule (no model call anywhere).
