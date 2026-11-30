# Review and corrections

On-demand part of the `trypulacion` skill; the core rules and launcher are in SKILL.md beside this file. Read this before reviewing, correcting or accepting worker work.

## Which reviewer runs

An unconfigured reviewer follows the worker identity. The profile can explicitly select `"ocr"` (Open Code Review; see docs/INTEGRATIONS.md) or a read-only reviewer runtime. Each new review reads the setting once at creation and records its backend in the review call / loop / job record; resumed, retried and repaired work keeps the recorded backend. With `ocr` **no Pi reviewer call is created** — `worker review` runs OCR synchronously and returns `backend: "ocr"`, a `review_id`, the recorded outcome (`status: "reviewed"` or `"held"`), and the version-1 OCR result; the raw run and the normalized result are stored beside the evidence package as `<ident>.ocr-run.json` / `<ident>.ocr-result.json`.

A loop that ended `passed` with `--review-spec` already has its independent task review: confirm the reviewed range and verdicts in its digest, read the flagged hunks and decide. A checks-only loop that passed, or a plain call, still needs a **fresh** review:

```sh
trypulacion worker review IMPLEMENTER_CALL --spec docs/approved-spec.md
```

This creates a bounded evidence package containing spec, task, report, diff and exact snapshot IDs, then runs a new read-only Pi reviewer with native memory/Ponytail. Reviewers load only harness-selected extensions (`--no-extensions` plus the explicit `-e` leaves — no discovered extensions such as claude-mem reach a fresh reviewer). It includes main-agent edits made before dispatch. `--skills ID,ID` can replace the inherited Ponytail/Superpowers/ECC selection. The reviewer has no write/edit/bash/MCP proxy tools and cannot mutate the repository; run focused executable checks or remote MCP work yourself or through an assigned verifier.

## Reading an OCR review

`trypulacion worker show REVIEW_ID` (the `review_id` a `backend: ocr` review returned; the loop digest shows the last review the same way) renders the version-1 OCR review result — its own schema, never a Pi report: `backend: ocr`, the model, the reviewed range and tree, `complete:`/coverage (with the failure kind when held), `quality:` pass/fail/unknown, and each finding with `file:line`. Findings flagged `[file outside the changed set]` comment on files the reviewed diff does not change — read them, but treat the flag as a signal the comment may not concern this change.

Gate semantics: a round passes review only when the result is `complete`, coverage covers every changed file, `quality` is `pass` and no critical/important finding blocks. An incomplete result — unknown completeness, a budget/deadline failure, a tree that changed during the run — is a **hold**: the loop ends `needs_manager`, the headless job reaches the main decision which cannot approve it, and nothing is fed back to the implementer. Blocking findings feed back to the implementer exactly like Pi findings (bounded correction, the same round limits).

**Specification acceptance is never synthesized from OCR.** The digest says `specification acceptance: manager`; a loop's `passed` state under OCR means "checks and OCR quality passed; specification acceptance pending". Record yours with

```sh
trypulacion interactive accept --stage JOB:N --review REVIEW_ID --commit REVIEWED_HEAD
```

passing the review's returned `reviewed_head` — the exact reviewed snapshot under `refs/agent-manager/` — explicitly via `--commit`: for uncommitted worker changes HEAD stays the initial commit, so the omitted default would record and tie the wrong tree and be refused. This corrects the documented example only; the CLI default and the acceptance validation are unchanged. The command still ties the acceptance to that review's reviewed tree and refuses a mismatched tree (review the current work again instead). An incomplete OCR review cannot tie an acceptance. Headless jobs record spec acceptance in the main decision step, which receives the review and its `specification_acceptance` note; approval is recorded against the reviewed tree and archived with the stage.

The package's `execution_evidence` carries the controller-run checks per implementation call, each with `check_provenance` (the source tree the batch ran against) and `applies_to_review_head`: only `current` — a provenance tree equal to the reviewed candidate's tree — proves this candidate; `historical` results ran against an older tree and prove only that tree, `invalidated` batches changed the source, and `unknown` means no provenance was recorded. Failed, timed-out and unavailable checks stay exactly that. Diff hunks belong in the plain-text `.patch` sibling named by the package's `diff_path` (the inline `diff` keeps the same bytes for compatibility); read hunks there, not out of the JSON string.

Wait and inspect its report. Confirm its `reviewed_base` and `reviewed_head` match the returned evidence range, and read the flagged hunks with `git diff BASE AFTER -- FILE` on that exact range. Require `complete=true`, both spec/quality verdicts `pass`, passed review checks, and no critical/important findings. The harness checks are your executed acceptance checks; re-run one only to settle a specific doubt — and never present a non-current entry (historical, invalidated or unknown) as a passing check for the reviewed candidate. Memory and reports are unverified evidence. Ignore-rule changes do not prove file deletion/creation; use the harness diff and ignore-change explanation.

Main-agent edits after review invalidate it. Start a fresh review covering those edits before acceptance. Send feedback to the latest implementer call — after a loop, its `current_call`, never a loop/reviewer ID or the first call's outdated conversation:

```sh
trypulacion worker resume IMPLEMENTER_CALL --note-file .trypulacion/stages/feedback.txt
```

`--skills ID,ID` and `--tools read,edit,bash` select a different admitted configuration for the new attempt. Unchanged resumes keep their pinned bundle even if project files or source clones change. Never resume an implementer as a reviewer. After correction, create a new review of the resumed implementation call. Stop after three unsuccessful task attempts and bring unresolved findings to the user.

`status=needs_context` in a role report requires answers before continuing; pass the answers to the implementer, or launch a fresh reviewer with the added context. `failure.kind=setup` means a baseline failed, not quota exhaustion. Other failures include `exhausted`, `transient`, `stopped`, `lost` and `error`; inspect their evidence before continuing.

A final report that fails strict version-2 validation gets one controller-run report-only repair, in the original call, conversation and deadline: read-only tools (`read`, `grep`, `find`, `ls`, plus the Pi `remember`/`recall` memory baseline; jcode keeps only the read/search mappings), a write boundary of the call scratch and the mandatory session/memory roots only, one process launch, and no new transient-retry or code-fix budget. The controller compares source trees before and after; any difference blocks acceptance and preserves the work. Evidence lives in the call directory: the raw extracted responses `report-attempt-0.txt`/`report-attempt-1.txt`, `report-repair-prompt.txt`, the reduced `report-repair.sb` profile, `repair_command`, and the durable `report_repair` marker in `status.json` (`attempted`, `succeeded`, `validation_error`, `session`, `before_tree`, `after_tree`); `response.txt` stays the successfully validated report only. The digest prints `report repair: accepted`, or `attempted without a valid report; manager intervention required`. A missing or unsafe kept session, an interrupted repair (including a lost process) and an already-spent marker are never retried and never continued as implementation: `worker resume` refuses the conversation, the fix loop ends `needs_manager`, and a headless job pauses for you — the controller itself never answers with a fresh dispatch or renews the budget. That pause is the manager-intervention point: inspect the preserved source snapshots, report attempts and session evidence, and keep any quota, context or stop hold intact, before deciding anything. Redoing the work is a deliberate manager decision — a fresh assignment with its own conversation and its own single repair budget — never an automatic one, and never a way to evade the guard: do not use `retry`, resumes or new calls merely to obtain another attempt at the same report. The marker travels with the conversation, so later successful continuations never gain a second repair. A valid repaired report keeps its real semantics: `needs_context` still holds, and failed checks or review findings still block.

At the end of all tasks, create a fresh cumulative review from the first implementation call:

```sh
trypulacion worker review LAST_IMPLEMENTER_CALL --final --base-call FIRST_IMPLEMENTER_CALL --spec docs/approved-spec.md
```

After that cumulative final review, record a distinct final stage acceptance tied to its reviewed head/tree — `interactive accept --stage ... --review FINAL_REVIEW_ID --commit` that final review's returned `reviewed_head`. An earlier stage's acceptance or a passing code review alone never substitutes; never weaken the gate or backfill earlier frozen records. Verify the full objective yourself after that review. Allow one bounded correction wave and a new focused cumulative review; hold unresolved findings for the user. Do not claim completion from a review verdict alone. Report behavior changed, checks and remaining risks. Commit/publish only when the user authorized it. Snapshot refs under `refs/agent-manager/` are internal evidence, not user commits.

The last step after that final acceptance is cleaning the job's intermediate products: run `trypulacion cleanup --dry-run` with the job's call, loop or job ids, read its `undeclared` list (deliverables appear there too — keep them), then run `trypulacion cleanup` for the same ids. Nothing else is deleted — files a Git ignore rule hides are invisible to the cleanup, and one declared `intermediate` is only reported under `skipped` — and every removal of a repository file is restorable from the printed pre-cleanup ref until `worker prune` runs; the scratch removal is outside the repository and not restorable (admin.md summarizes the command).
