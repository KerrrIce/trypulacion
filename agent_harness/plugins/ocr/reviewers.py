"""The Open Code Review (OCR) reviewer backend's offline core (Task 8a).

Three controller-side halves, none of which calls a model: ``prepare_ocr_review``
builds a scratch Git repository whose synthetic parent chain carries exactly the
evidence package's base and head trees (OCR's ``--from/--to`` uses merge-base
semantics, so it is never pointed at the user's repository), writes the approved
spec, task and controller evidence as the review background, pins a sanitized
effective identity and proves the reviewed file set with ``ocr review --preview``
before any model call; ``run_ocr_review`` executes the pinned review with its
session storage inside the scratch (OCR resolves its state from ``$HOME`` — no
flag or dedicated environment variable exists, so ``HOME`` points at the
scratch) under a controller deadline; ``normalize_ocr_result`` turns the run
into the version-1 OCR review result — a schema separate from the Pi version-2
report, with no specification verdict, because OCR findings can never prove
specification fulfilment. Since the Stage 5 fix ``prepare_ocr_review`` also
writes a scratch rule file whose ``include`` covers every path (``**/*``,
merged with a configured user rule file — never modifying it) and passes it
with ``--rule`` to both the preview and the run, because OCR's default path
exclusions otherwise drop changed test files (``default_path``) and would
block nearly every TDD-shaped change; the changed-file verification stays
strict. Since Task 8d the normalizer also reads the live
shape OCR v1.13.6 actually emits (pinned by the recorded live fixture):
completeness from the top-level ``status`` and the run manifest's
``terminal_state``, resolved range, coverage lists and ``tool_calls.failure``;
findings from ``comments[]``; token usage from ``summary`` and
``manifest.elapsed_ms``.

Qualification of OCR's shapes (preview JSON, result fields, comment schema,
severities, the read-only embedded toolset, the ``$HOME`` session rule) against
the installed binary is recorded in ``tests/fixtures/ocr/QUALIFICATION.md``.
Credentials stay by reference: the user's OCR configuration is byte-copied into
the scratch home for the binary to read and never appears in any record.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from ...context import redact_text
from ...folder import Folder, IDENTITY, git_paths, run_git
from ...contract import OCR_RESULT_KEYS as RESULT_KEYS, OCR_USAGE_KEYS as USAGE_KEYS
from ...ocr_version import _child_env, _ocr_version

#: The largest OCR result document the controller will read back; a larger
#: file is treated as no readable result (a hold), never a memory risk.
DOCUMENT_LIMIT = 20 * 1024 * 1024
#: The largest OCR session log file the usage observation will read back
#: (the same bound style as :data:`DOCUMENT_LIMIT`); a larger file is
#: skipped and the observation stays a lower bound, never a memory risk.
SESSION_LOG_LIMIT = 20 * 1024 * 1024
#: OCR keeps its sessions under ``$HOME/.opencodereview/sessions`` (its own
#: help text); there is no flag or dedicated environment variable, so the
#: scratch home below is how the review's storage stays out of the user's.
SESSIONS_RELATIVE = ".opencodereview/sessions"
PREVIEW_TIMEOUT_SECONDS = 60
#: The controller deadline wraps OCR's own ``--timeout`` budget with a grace
#: so a binary that ignores its budget still cannot hang the controller.
DEADLINE_GRACE_SECONDS = 120
#: OCR tool errors that are the model's malformed arguments, by tool (see _live_failure).
ARGUMENT_ERROR_PREFIXES = {
    "file_read": "invalid line range:",
    "code_search": "git grep failed: exit status 128: fatal: -e option, ",
}
#: OCR 1.13.6 aborts before any model call when the ``--background-file``
#: content exceeds this many CHARACTERS (not bytes), so the background
#: builder drops whole sections to fit — and blocks when the assignment plus
#: the approved specification alone exceed it (``s5-ocr-background-cap.md``).
BACKGROUND_LIMIT = 8000
#: Exactly the version-1 OCR review result keys (:data:`RESULT_KEYS`) and
#: the fixed ``usage`` field names live in the core contract — the report
#: schema is validated there even when the plugin is disabled.
#: OCR's severities (its embedded comment schema and help text) mapped
#: explicitly onto the harness's; the full mapping is recorded in
#: ``tests/fixtures/ocr/QUALIFICATION.md``. critical and high/major stay
#: blocking; the advisory tiers are minor.
SEVERITY_MAP = {"critical": "critical",
                "high": "important", "major": "important",
                "medium": "minor", "minor": "minor", "low": "minor",
                "info": "minor", "suggestion": "minor"}
BLOCKING_SEVERITIES = ("critical", "important")
COMPLETED_STATUSES = {"reviewed", "completed", "done", "reused", "ok"}
#: Failure-shaped phrasings only (8a review carry-over): an advisory warning
#: that merely mentions the budget or a timeout never holds a completed
#: review — only these shapes, or OCR's explicit ``token_budget_reached``
#: flag, do.
BUDGET_HINT = re.compile(r"budget\s+(?:was\s+|is\s+|has\s+)?(?:reached|exhausted|exceeded|hit)",
                         re.IGNORECASE)
TIMEOUT_HINT = re.compile(r"timed[\s-]?out|timeout\s+(?:was\s+|is\s+)?(?:exceeded|hit)"
                           r"|deadline\s+(?:was\s+|is\s+)?(?:exceeded|hit|passed)",
                          re.IGNORECASE)
REQUIRED_PACKAGE_KEYS = ("folder", "base", "head", "approved_spec", "task")


def ocr_config_source() -> Path:
    """The user's OCR configuration, by reference only (never recorded)."""
    return Path.home() / ".opencodereview" / "config.json"


def _tail(text, limit=2000):
    return redact_text(text or "")[-limit:]


def _file_digest(path, label):
    path = Path(path).expanduser()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"source": str(path), "sha256": digest, "label": label}


def _pinned_file(path, label):
    """A configured rule/tools override, pinned by content hash — or the
    embedded default, named as such (there is no file to hash)."""
    if not path:
        return {"source": "embedded"}
    return _file_digest(path, label)


#: The include pattern that makes every changed path reviewable: OCR's
#: default path exclusions otherwise drop test files (`default_path`, the
#: approved live Part A1 finding) and would block nearly every TDD-shaped
#: change. Qualified offline against OCR v1.13.6 (QUALIFICATION.md): a rule
#: file `{"include": ["**/*"]}` passed with `--rule` overrides the default
#: path exclusions, while `default_exclude_patterns: []` and `exclude: []`
#: change nothing; the built-in review rules keep applying.
INCLUDE_ALL = "**/*"


def _write_rule_file(cfg, root) -> Path:
    """The scratch rule file every run carries: an `include` of `**/*` so no
    changed path is dropped by OCR's default path exclusions. A configured
    user rule file is MERGED — its content kept, its `include` extended with
    `**/*` — into this scratch copy; the user's file is never modified."""
    merged = {"include": [INCLUDE_ALL]}
    source = getattr(cfg, "ocr_rule_file", None)
    if source:
        path = Path(source).expanduser()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"The configured OCR rule file {source} is not "
                             f"readable JSON: {exc}") from exc
        if not isinstance(document, dict):
            raise ValueError(f"The configured OCR rule file {source} is not a "
                             "JSON object")
        merged = dict(document)
        include = document.get("include", [])
        if not isinstance(include, list) or any(not isinstance(pattern, str)
                                                for pattern in include):
            raise ValueError(f"The configured OCR rule file {source} carries an "
                             "include that is not a list of path patterns")
        merged["include"] = list(include) + ([INCLUDE_ALL]
                                             if INCLUDE_ALL not in include else [])
    rule = Path(root) / "rule.json"
    rule.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return rule


def _pin_identity(cfg, home, rule_file, reviewer=None) -> dict:
    """The sanitized effective reviewer identity: binary realpath and version,
    provider/model/effort, rule/tools provenance. The rules entry pins the
    MERGED rule file (the one actually passed with `--rule`) by content hash,
    naming the user file it was merged from; credentials are referenced,
    never embedded."""
    resolved = shutil.which(cfg.ocr_bin)
    if resolved is None:
        raise ValueError(f"The OCR binary {cfg.ocr_bin!r} was not found on PATH")
    binary = Path(resolved).resolve()
    for path, label in ((getattr(cfg, "ocr_tools_file", None), "tools"),):
        if path and not Path(path).expanduser().is_file():
            raise ValueError(f"The configured OCR {label} file {path} does not exist")
    user_rule = getattr(cfg, "ocr_rule_file", None)
    rules = _file_digest(rule_file, "rules")
    if user_rule:
        rules["merged_from"] = str(Path(user_rule).expanduser())
    identity = _reviewer_identity(cfg, reviewer)
    return {"bin": cfg.ocr_bin, "realpath": str(binary),
            "version": _ocr_version(binary, home),
            "provider": cfg.ocr_provider, "model": identity["model"],
            "effort": identity["effort"],
            "rules": rules,
            "tools": {**_pinned_file(getattr(cfg, "ocr_tools_file", None), "tools"),
                      "note": ("the embedded review toolset is read-only (code_search, "
                               "file_read, file_read_diff, file_find, code_comment, "
                               "task_done): it cannot edit sources or post remotely, "
                               "and the scratch repository is a copy regardless")},
            "credentials": "by reference: the user's OCR configuration "
                           "(byte-copied into the scratch home for the binary; "
                           "never read, printed or recorded)"}


def _background_sections(package):
    """The review background as (core, claim, evidence) line lists: the
    assignment and approved specification — never dropped — then the two
    sections the OCR background cap may drop whole, in document order (the
    claim, then the controller-run check evidence)."""
    task = package["task"]
    core = ["# Independent code review", "", "## Assignment",
            f"- **Title**: {task.get('title', '')}",
            f"- **Task**: {task.get('task', '')}",
            f"- **Acceptance**: {task.get('acceptance', '')}"]
    for check in task.get("checks") or []:
        core.append(f"- Stage check: `{check}`")
    core += ["", "## Approved specification", "", package["approved_spec"].get("text", "")]
    claim = None
    report = package.get("implementer_report")
    if isinstance(report, dict):
        claim = ["## Implementer's claim (unverified)",
                 f"- summary: {report.get('summary')}",
                 f"- reported complete: {report.get('complete')}"]
    evidence = None
    entries = package.get("execution_evidence")
    if isinstance(entries, list) and entries:
        evidence = ["## Controller-run check evidence",
                    "", "Treat edits that weaken these checks as findings.", ""]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            evidence.append(f"### Call {entry.get('call_id')}")
            if entry.get("applicability"):
                evidence.append(f"- applicability to the reviewed tree: "
                                f"{entry['applicability']}")
            for check in entry.get("harness_checks") or []:
                if isinstance(check, dict):
                    evidence.append(f"- `{check.get('command')}` — exit "
                                    f"{check.get('exit_code')}, "
                                    f"passed={check.get('passed')}")
    return core, claim, evidence


def _assemble_background(core, claim=None, evidence=None, note=None) -> str:
    """The kept sections as one Markdown document (the pre-cap assembly,
    byte for byte, when nothing is dropped and no note is added)."""
    lines = list(core)
    for section in (claim, evidence):
        if section is not None:
            lines += [""] + section
    text = "\n".join(lines).rstrip() + "\n"
    if note:
        text += note + "\n"
    return text


def _background_text_and_blocker(package):
    """(background text, cap blocker) for one package: a package within
    :data:`BACKGROUND_LIMIT` renders exactly as the original assembly; an
    over-cap one drops whole sections until it fits — the controller-run
    check evidence first, then the implementer's claim — each time carrying
    one short final note (counted toward the cap) naming what was omitted
    and why, unless even that note cannot fit within the cap (then the
    core-only text is returned with no note, never a block); an assignment
    plus approved specification that ALONE exceed the cap drop nothing,
    truncate nothing and block the preparation instead (the blocker names
    the actual character count and the limit)."""
    core, claim, evidence = _background_sections(package)
    droppable = (("evidence", "the controller-run check evidence"),
                 ("claim", "the implementer's claim"))
    kept = {"evidence": evidence, "claim": claim}
    dropped = []
    while True:
        note = None
        if dropped:
            omitted = " and ".join(dropped)
            note = (f"(background note: {omitted} "
                    f"{'was' if len(dropped) == 1 else 'were'} omitted to keep "
                    f"this file within OCR's hard {BACKGROUND_LIMIT}-character "
                    "background limit)")
        text = _assemble_background(core, kept["claim"], kept["evidence"], note)
        if len(text) <= BACKGROUND_LIMIT:
            return text, None
        name = next((key for key, label in droppable if kept[key] is not None), None)
        if name is None:  # nothing is left to drop
            core_text = _assemble_background(core)
            if len(core_text) <= BACKGROUND_LIMIT:
                # the core fits and only the drop note cannot: the note is
                # omitted because it cannot fit — the cap is met, and a core
                # within it never blocks (requirement 3)
                return core_text, None
            full = _assemble_background(core, claim, evidence)
            return full, (f"the assignment plus the approved specification alone "
                          f"are {len(core_text)} characters, exceeding OCR's hard "
                          f"background limit of {BACKGROUND_LIMIT}; the "
                          "specification must be condensed")
        kept[name] = None
        dropped.append(dict(droppable)[name])


def _background_markdown(package) -> str:
    """The approved spec, task and controller evidence as one bounded
    Markdown background for ``--background-file``: within OCR's character
    cap the text is byte-for-byte the original assembly; over it, whole
    sections drop (the check evidence first, then the claim) with one final
    note naming them (``s5-ocr-background-cap.md``)."""
    return _background_text_and_blocker(package)[0]


def _resolve_commit(folder, revision, name) -> str:
    try:
        return run_git(folder.root, "rev-parse", "--verify", "--quiet",
                       f"{revision}^{{commit}}")
    except RuntimeError as exc:
        raise ValueError(f"The review package {name} {revision!r} does not name a "
                         f"commit in {folder.root}: {exc}") from exc


def _reviewer_identity(cfg, reviewer=None):
    """The effective reviewer identity for an OCR run (item 8b): the caller's
    resolved reviewer role when it runs on OCR (project-aware), else the
    profile's — which without a `roles` section is exactly the ocr_* keys.
    A resolved Pi/jcode reviewer means the profile's backend is "pi": an OCR
    run asked for directly keeps today's ocr_* identity."""
    from ...config import REVIEWER_BACKENDS, ocr_reviewer_identity
    if reviewer is None:
        reviewer = ocr_reviewer_identity(cfg)
    if reviewer["runtime"] in REVIEWER_BACKENDS:
        return reviewer
    return {"runtime": REVIEWER_BACKENDS[0], "model": cfg.ocr_model, "effort": cfg.ocr_effort}


def _preview(binary, repo, base, head, home, cfg, rule, reviewer=None):
    """``ocr review --preview --format json`` over the synthetic range with
    the merged include-all rule (``--rule``): the offline proof of which
    files a run would review (no model call)."""
    identity = _reviewer_identity(cfg, reviewer)
    argv = [str(binary), "review", "--preview", "--format", "json",
            "--repo", str(repo), "--from", base, "--to", head,
            "--rule", str(rule),
            "--provider", cfg.ocr_provider, "--model", identity["model"],
            "--effort", identity["effort"]]
    try:
        proc = subprocess.run(argv, env=_child_env(home), capture_output=True,
                              text=True, timeout=PREVIEW_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return None, f"the OCR preview did not answer within {PREVIEW_TIMEOUT_SECONDS}s"
    except OSError as exc:
        return None, f"the OCR preview could not run: {exc}"
    if proc.returncode != 0:
        return None, "the OCR preview failed: " + _tail(proc.stderr, 400)
    try:
        return json.loads(proc.stdout), None
    except ValueError:
        return None, "the OCR preview did not answer JSON"


def _preview_blockers(document, changed, deleted=()) -> list:
    """Every difference between the preview's file set and the package's
    changed files: a missing, excluded or extra changed file blocks the run."""
    entries = document.get("files") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return ["the OCR preview did not name its files"]
    files = {entry["path"]: entry for entry in entries
             if isinstance(entry, dict) and isinstance(entry.get("path"), str)}
    blockers = []
    for path in changed:
        entry = files.get(path)
        if entry is None:
            blockers.append(f"changed file {path} is missing from the OCR preview")
        # A file git reports deleted has no content to review; its removal is in the diff.
        elif entry.get("will_review") is not True and path not in deleted:
            blockers.append(f"changed file {path} is excluded from the review "
                            f"({entry.get('exclude_reason') or 'no reason given'})")
    for path in sorted(set(files) - set(changed)):
        blockers.append(f"the OCR preview names {path}, which the reviewed diff "
                        "does not change")
    return blockers


def prepare_ocr_review(package, cfg, scratch, reviewer=None) -> dict:
    """Build the offline run plan for one review evidence package.

    From the package's exact ``base``/``head`` snapshot ids (and their trees),
    construct a scratch Git repository whose history is a synthetic parent
    chain base→head with trees exactly equal to the package's — never pointing
    OCR at the user's repository — plus the background file, the pinned
    identity and the preview-verified file set. The user's HEAD, index,
    branches and refs are never touched: every git operation on their
    repository is a read.
    """
    if not isinstance(package, dict) or any(key not in package for key in REQUIRED_PACKAGE_KEYS):
        raise ValueError("A review package needs at least " + ", ".join(REQUIRED_PACKAGE_KEYS))
    if not isinstance(package["approved_spec"], dict) or \
            not isinstance(package["approved_spec"].get("text"), str):
        raise ValueError("A review package's approved_spec needs its text")
    if not isinstance(package["task"], dict) or not isinstance(package["task"].get("title"), str):
        raise ValueError("A review package's task needs a title")
    folder = Folder(package["folder"])
    base = _resolve_commit(folder, package["base"], "base")
    head = _resolve_commit(folder, package["head"], "head")
    base_tree, head_tree = folder.tree(base), folder.tree(head)
    for name, resolved in (("base_tree", base_tree), ("head_tree", head_tree)):
        given = package.get(name)
        if given is not None and given != resolved:
            raise ValueError(f"The package's {name} {given} does not match the "
                             f"resolved tree {resolved}")
    changed = git_paths(folder.root, "diff", "--name-only", "-z", base, head,
                        "--", folder.relative)
    root = Path(scratch) / f"ocr-{uuid.uuid4().hex[:12]}"
    repo = root / "repo"
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "fetch", "--quiet", "--no-tags", str(folder.root), base, head)
    env = {**os.environ, **IDENTITY}
    scratch_base = run_git(repo, "commit-tree", base_tree, "-m",
                           f"trypulacion synthetic review base (snapshot {base})", env=env)
    scratch_head = run_git(repo, "commit-tree", head_tree, "-p", scratch_base,
                           "-m", f"trypulacion synthetic review head (snapshot {head})",
                           env=env)
    if run_git(repo, "rev-parse", f"{scratch_base}^{{tree}}") != base_tree \
            or run_git(repo, "rev-parse", f"{scratch_head}^{{tree}}") != head_tree:
        raise RuntimeError("The synthetic review chain does not carry the package trees")
    if run_git(repo, "merge-base", scratch_base, scratch_head) != scratch_base:
        raise RuntimeError("The synthetic review chain is not a parent chain")
    run_git(repo, "update-ref", "refs/heads/main", scratch_head)
    background_text, background_blocker = _background_text_and_blocker(package)
    background = root / "background.md"
    background.write_text(background_text, encoding="utf-8")
    home = root / "home"
    home.mkdir(parents=True)
    rule = _write_rule_file(cfg, root)
    identity = _pin_identity(cfg, home, rule, reviewer)
    binary = identity["realpath"]
    document, error = _preview(binary, repo, scratch_base, scratch_head, home,
                               cfg, rule, reviewer)
    (root / "preview.json").write_text(json.dumps(document, indent=2) + "\n",
                                       encoding="utf-8")
    deleted = git_paths(folder.root, "diff", "--name-only", "-z", "--diff-filter=D",
                        base, head, "--", folder.relative)
    blocked = [error] if error else _preview_blockers(document, changed, deleted)
    if background_blocker:
        blocked.append(background_blocker)
    prepared = {
        "backend": "ocr", "blocked": blocked, "identity": identity,
        "package": {"folder": str(folder.path), "root": str(folder.root),
                    "base": base, "head": head,
                    "base_tree": base_tree, "head_tree": head_tree,
                    "changed_files": changed,
                    "deleted_files": deleted},
        "scratch": {"root": str(root), "repo": str(repo),
                    "base": scratch_base, "head": scratch_head,
                    "mapping": {scratch_base: base, scratch_head: head},
                    "background_file": str(background), "home": str(home),
                    "rule_file": str(rule),
                    "session_dir": str(home / SESSIONS_RELATIVE),
                    "output_file": str(root / "result.json")},
        "run": {"argv": [binary, "review",
                         "--from", scratch_base, "--to", scratch_head,
                         "--repo", str(repo), "--format", "json",
                         "--rule", str(rule),
                         "--audience", "agent",
                         "--background-file", str(background),
                         "--output", str(root / "result.json"),
                         "--timeout", str(cfg.ocr_timeout_minutes),
                         "--max-tokens-budget", str(cfg.ocr_token_budget),
                         "--provider", cfg.ocr_provider, "--model", identity["model"],
                         "--effort", identity["effort"]],
                "timeout_minutes": cfg.ocr_timeout_minutes,
                "token_budget": cfg.ocr_token_budget,
                "deadline_seconds": cfg.ocr_timeout_minutes * 60 + DEADLINE_GRACE_SECONDS,
                "budget_note": ("OCR's --max-tokens-budget caps total tokens, not "
                                "dollars; the controller deadline wraps the process")},
        "preview": ({"files": document.get("files", []),
                     "reviewable_count": document.get("reviewable_count"),
                     "excluded_count": document.get("excluded_count")}
                    if isinstance(document, dict) else {"error": error}),
    }
    (root / "prepare.json").write_text(json.dumps(prepared, indent=2) + "\n",
                                       encoding="utf-8")
    return prepared


def _install_config(home) -> str:
    """Byte-copy the user's OCR configuration into the scratch home (mode
    0600) so the redirected HOME still resolves the pinned provider. The copy
    is a kernel byte copy: the credential is never read or printed here."""
    source = ocr_config_source()
    if not source.is_file():
        return "absent: no OCR configuration was found to copy"
    target = home / ".opencodereview" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    os.chmod(target, 0o600)
    return "copied by reference from the user's OCR configuration"


def _session_log_int(value):
    """A session-log integer: a plain int, never a bool and never a coerced
    string or float — a field the log does not carry as an integer is
    unknown, and no zero is ever invented."""
    return value if isinstance(value, int) and not isinstance(value, bool) \
        else None


#: The OCR session log's per-response token fields (``usage`` in an
#: ``llm_response`` event), summed by :func:`observe_session_usage` only
#: when EVERY response carries a plain integer for the field.
SESSION_TOKEN_KEYS = ("prompt_tokens", "completion_tokens",
                      "cache_read_tokens", "cache_write_tokens")


def observe_session_usage(session_dir):
    """Sum OCR's per-session JSONL log under ``session_dir`` into one usage
    observation (Stage 5, ``docs/plans/specs/s5-ocr-observed-usage.md``).

    Every ``*.jsonl`` under the directory is read (recursively); a file over
    :data:`SESSION_LOG_LIMIT` is refused and an unparseable line ignored.
    The event shapes are OCR 1.13.6's (one JSON object per line, field
    ``type``): ``llm_request``/``llm_response``/``llm_error`` are counted
    (``unfinished_requests`` is what the requests exceed responses+errors
    by), a ``session_end`` marks a session OCR ended normally, and every
    other shape is ignored. Each token field is the sum over
    ``llm_response`` events only when every response carries a plain
    integer for it — otherwise the field is unknown (``None``), never zero;
    with no responses every token field is unknown. ``total_tokens`` is
    prompt+completion when both are known (it matches OCR's own
    ``summary.total_tokens``). ``complete`` marks an observation exact
    enough to reconcile with OCR's reported totals (one log file, a session
    end, nothing unfinished, at least one response); otherwise — and the
    ``ocr_session_log`` source plus ``complete: false`` say so — the token
    fields are an observed LOWER BOUND that excludes any request still in
    flight. Returns ``None`` when no readable log exists, and never raises:
    the observation never changes the review outcome.
    """
    try:
        root = Path(session_dir)
        logs = sorted(path for path in root.rglob("*.jsonl") if path.is_file()
                      and path.stat().st_size <= SESSION_LOG_LIMIT)
        counts = {"llm_request": 0, "llm_response": 0, "llm_error": 0}
        tokens = dict.fromkeys(SESSION_TOKEN_KEYS, 0)
        carried = dict.fromkeys(SESSION_TOKEN_KEYS, True)
        session_ended = False
        response_ms = error_ms = 0
        first_timestamp = last_timestamp = None
        files = events = 0
        for log in logs:
            files += 1
            for line in log.read_text(encoding="utf-8",
                                      errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # an unparseable line is ignored, never fatal
                if not isinstance(event, dict) \
                        or not isinstance(event.get("type"), str):
                    continue
                events += 1
                stamp = event.get("timestamp")
                if isinstance(stamp, str) and stamp:
                    first_timestamp = first_timestamp or stamp
                    last_timestamp = stamp
                kind = event["type"]
                if kind == "session_end":
                    session_ended = True
                elif kind in counts:
                    counts[kind] += 1
                    if kind == "llm_response":
                        usage = event.get("usage")
                        usage = usage if isinstance(usage, dict) else {}
                        for name in SESSION_TOKEN_KEYS:
                            value = _session_log_int(usage.get(name))
                            if value is None:
                                carried[name] = False
                            else:
                                tokens[name] += value
                        response_ms += _session_log_int(event.get("duration_ms")) or 0
                    elif kind == "llm_error":
                        error_ms += _session_log_int(event.get("duration_ms")) or 0
                    # an llm_request's duration_ms belongs to neither sum
        if files == 0 or events == 0:
            return None  # no readable log exists under the session dir
        responses = counts["llm_response"]
        observed = {name: tokens[name] if responses > 0 and carried[name] else None
                    for name in SESSION_TOKEN_KEYS}
        observed["total_tokens"] = (observed["prompt_tokens"]
                                    + observed["completion_tokens"]
                                    if observed["prompt_tokens"] is not None
                                    and observed["completion_tokens"] is not None
                                    else None)
        unfinished = max(counts["llm_request"] - responses - counts["llm_error"], 0)
        return {"source": "ocr_session_log", "files": files,
                "session_ended": session_ended,
                "complete": files == 1 and session_ended and unfinished == 0
                and responses > 0,
                "requests": counts["llm_request"], "responses": responses,
                "errors": counts["llm_error"],
                "unfinished_requests": unfinished, **observed,
                "response_ms": response_ms, "error_ms": error_ms,
                "first_timestamp": first_timestamp,
                "last_timestamp": last_timestamp}
    except Exception:
        # The observation never raises, standalone: an unreadable path, a
        # non-path argument (TypeError from Path) or a pathologically
        # nested line (RecursionError from json.loads, not a ValueError)
        # all mean no readable log. KeyboardInterrupt and SystemExit are
        # BaseException and still propagate.
        return None


def run_ocr_review(prepared) -> dict:
    """Run the prepared OCR review under the controller deadline, with the
    pinned identity, inside the scratch (sessions, config, output). Refuses a
    blocked preparation outright — no model call happens on an unproven file
    set — and, whatever the outcome (complete, failed, timed out), records
    two additive observations in the run record: the timing ``budget``
    (status from the controller's monotonic elapsed time against OCR's own
    ``--timeout`` seconds) and the ``session_usage`` read from the session
    dir after the subprocess ends (a lower bound when incomplete; ``None``
    when no readable log exists — never a change to the review outcome)."""
    if not isinstance(prepared, dict) or prepared.get("backend") != "ocr":
        raise ValueError("run_ocr_review needs a prepared OCR review")
    if prepared.get("blocked"):
        raise ValueError("The OCR review is blocked: "
                         + "; ".join(prepared["blocked"]))
    argv = list(prepared["run"]["argv"])
    deadline = float(prepared["run"]["deadline_seconds"])
    home = Path(prepared["scratch"]["home"])
    home.mkdir(parents=True, exist_ok=True)
    session_dir = Path(prepared["scratch"]["session_dir"])
    session_dir.mkdir(parents=True, exist_ok=True)
    config_note = _install_config(home)
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, env=_child_env(home), capture_output=True,
                              text=True, timeout=deadline)
        timed_out, exit_code, stdout, stderr = False, proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as expired:
        timed_out, exit_code = True, None
        # TimeoutExpired keeps raw bytes per stream (either may be None), even with text=True
        stdout, stderr = (stream.decode("utf-8", "replace") if isinstance(stream, bytes)
                          else stream or "" for stream in (expired.stdout, expired.stderr))
    elapsed = round(time.monotonic() - started, 3)
    document = None
    output = Path(prepared["scratch"]["output_file"])
    if output.is_file() and output.stat().st_size <= DOCUMENT_LIMIT:
        try:
            document = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            document = None
    timeout_seconds = prepared["run"]["timeout_minutes"] * 60
    budget = {"ocr_timeout_seconds": timeout_seconds,
              "deadline_seconds": deadline,
              "grace_seconds": DEADLINE_GRACE_SECONDS,
              "status": "deadline_exceeded" if timed_out
              else "over_budget_within_deadline" if elapsed > timeout_seconds
              else "within_budget"}
    try:
        session_usage = observe_session_usage(session_dir)
    except Exception:  # the observation never changes the review outcome
        session_usage = None
    return {"backend": "ocr", "argv": argv, "exit_code": exit_code,
            "timed_out": timed_out, "elapsed_seconds": elapsed,
            "budget": budget, "session_usage": session_usage,
            "output_file": str(output), "document": document
            if isinstance(document, dict) else None,
            "stdout_tail": _tail(stdout), "stderr_tail": _tail(stderr),
            "session_dir": str(session_dir), "config": config_note}


def _checked_expected(expected) -> dict:
    if not isinstance(expected, dict):
        raise ValueError("normalize_ocr_result needs the expected review context")
    for name in ("reviewed_base", "reviewed_head", "reviewed_tree", "current_tree", "model"):
        if not isinstance(expected.get(name), str) or not expected[name]:
            raise ValueError(f"The expected review context needs {name} as a non-empty string")
    # The prepared scratch commits (Task 8d): optional, but when given they
    # must be non-empty strings — the manifest's resolved range is checked
    # against exactly these, never guessed.
    for name in ("scratch_base", "scratch_head"):
        given = expected.get(name)
        if given is not None and (not isinstance(given, str) or not given):
            raise ValueError(f"The expected review context needs {name} as a "
                             "non-empty string when given")
    changed = expected.get("changed_files")
    if not isinstance(changed, list) or any(not isinstance(path, str) for path in changed):
        raise ValueError("The expected review context needs changed_files as a list of paths")
    artifacts = expected.get("artifacts")
    if not isinstance(artifacts, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in artifacts.items()):
        raise ValueError("The expected review context needs artifacts as a mapping of names to paths")
    return expected


def _int_or_none(*values):
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
    return None


def _live_manifest(document):
    """The run manifest when the document carries OCR's live shape
    (``manifest`` holding a ``coverage`` mapping — schema
    ``ocr.run-manifest/v1``), else None. The recorded live fixture
    (``tests/fixtures/ocr/live_open-code-review_v1.13.6_*.json``) is the
    qualified shape; anything else stays on the 8a fallbacks."""
    manifest = document.get("manifest") if isinstance(document, dict) else None
    if isinstance(manifest, dict) and isinstance(manifest.get("coverage"), dict):
        return manifest
    return None


def _manifest_paths(coverage, name):
    """The paths of one manifest coverage list (``completed``, ``reused``,
    ``failed``, ``waived``), in order, skipping malformed items."""
    paths = []
    items = coverage.get(name)
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                paths.append(item["path"])
            elif isinstance(item, str):
                paths.append(item)
    return paths


def _manifest_coverage(manifest, changed) -> dict:
    """Coverage from the live manifest (Task 8d): complete only when every
    expected changed file is in ``completed`` ∪ ``reused`` by path,
    ``failed`` is empty (any failed item — changed or not — is a gap), and
    no waived item covers a changed file (a waived changed file was not
    reviewed; every waived path is still reported)."""
    coverage = manifest.get("coverage") or {}
    completed = _manifest_paths(coverage, "completed")
    reused = _manifest_paths(coverage, "reused")
    failed = _manifest_paths(coverage, "failed")
    waived = _manifest_paths(coverage, "waived")
    files, problems = {}, []
    if failed:
        problems.append("coverage failed: " + ", ".join(failed))
    for path in changed:
        if path in completed:
            files[path] = "completed"
        elif path in reused:
            files[path] = "reused"
        elif path in failed:
            files[path] = "failed"
            problems.append(f"{path} failed coverage")
        elif path in waived:
            files[path] = "waived"
            problems.append(f"{path} was waived — a waived changed file "
                            "is not reviewed")
        else:
            files[path] = "not covered"
            problems.append(f"{path} is in neither completed nor reused")
    return {"complete": not problems, "files": files,
            "source": "manifest coverage",
            "completed": completed, "reused": reused, "failed": failed,
            "waived": waived,
            "reason": None if not problems else "; ".join(problems)}


def _coverage(document, changed) -> dict:
    """Per-file/group completion from the OCR result: the live run
    manifest first (Task 8d), then 8a's explicit per-file coverage, then
    the summary counts. Without recognizable completion evidence the
    review is held — an exit code of zero and an empty finding
    list never prove a completed review."""
    if not isinstance(document, dict):
        return {"complete": False, "files": {}, "source": "none",
                "reason": "OCR produced no result document"}
    manifest = _live_manifest(document)
    if manifest is not None:
        return _manifest_coverage(manifest, changed)
    per_file = None
    source = None
    candidates = [document.get("coverage")]
    manifest = document.get("run_manifest")
    if isinstance(manifest, dict):
        candidates.append(manifest.get("files"))
    for candidate in candidates:
        if isinstance(candidate, dict):
            per_file, source = candidate, "per-file coverage"
            break
    if per_file is not None:
        files, complete, reason = {}, True, None
        for path in changed:
            entry = per_file.get(path)
            status = entry if isinstance(entry, str) else \
                entry.get("status") if isinstance(entry, dict) else None
            known = isinstance(status, str) and status.strip().lower() in COMPLETED_STATUSES
            files[path] = status if isinstance(status, str) else "unknown"
            if not known:
                complete = False
                reason = reason or f"{path} did not complete ({files[path]})"
        return {"complete": complete, "files": files, "source": source, "reason": reason}
    summary = document.get("summary") if isinstance(document.get("summary"), dict) else document
    total = _int_or_none(summary.get("total_files"))
    completed = _int_or_none(summary.get("completed_files"), summary.get("files_reviewed"))
    failed = _int_or_none(summary.get("failed_files")) or 0
    excluded = _int_or_none(summary.get("excluded_count")) or 0
    if total is not None and completed is not None:
        complete = completed >= total and failed == 0 and excluded == 0
        return {"complete": complete, "files": {}, "source": "summary counts",
                "reason": None if complete
                else f"only {completed} of {total} files completed "
                     f"({failed} failed, {excluded} excluded)"}
    return {"complete": False, "files": {}, "source": "unknown",
            "reason": "the result proves no per-file completion; unknown "
                      "completeness is a hold"}


def _line_range(comment, index):
    start = comment.get("start_line")
    end = comment.get("end_line", start)
    if start is None and end is None:
        return None, None
    for name, value in (("start_line", start), ("end_line", end)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError(f"OCR finding {index} carries a non-integer {name}")
    if start == 0 and end in (0, None):
        return None, None  # OCR's spelling of a file-level comment
    if start is not None and start < 1:
        raise ValueError(f"OCR finding {index} starts before line 1")
    if start is not None and end is not None and end < start:
        raise ValueError(f"OCR finding {index} ends before it starts "
                         f"({end} < {start})")
    return start, end


def _findings(document, changed) -> list:
    """OCR comments mapped onto harness findings: severities mapped
    explicitly, malformed findings and line ranges rejected — never guessed."""
    if not isinstance(document, dict):
        return []
    comments = document.get("comments")
    if comments is None:
        return []
    if not isinstance(comments, list):
        raise ValueError("OCR's comments must be a list")
    findings = []
    for index, comment in enumerate(comments):
        if not isinstance(comment, dict):
            raise ValueError(f"OCR finding {index} is not an object")
        severity = comment.get("severity")
        if severity not in SEVERITY_MAP:
            raise ValueError(f"OCR finding {index} carries an unmapped severity {severity!r}")
        path = comment.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError(f"OCR finding {index} has no file path")
        content = comment.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"OCR finding {index} has no content")
        start, end = _line_range(comment, index)
        suggestion = comment.get("suggestion_code")
        category = comment.get("category")
        finding = {"severity": SEVERITY_MAP[severity], "file": path,
                   "line_start": start, "line_end": end,
                   "category": category if isinstance(category, str) else "other",
                   "evidence": content,
                   "recommendation": suggestion if isinstance(suggestion, str) else ""}
        if path not in changed:
            # The preview proved the reviewed file set, so a comment outside
            # it is flagged (8a review carry-over): kept with its severity —
            # never silently dropped, never passed off as in-range.
            finding["outside_changed_files"] = True
        findings.append(finding)
    return findings


def _live_failure(document, coverage, expected):
    """The live-shape gates (Task 8d), in priority order — the recorded
    live fixture is the qualified shape:

    1. ``run_failed``: the top-level ``status`` or the manifest's
       ``terminal_state`` is not ``complete`` — and, s5 cleanup 1, a
       manifest-bearing document whose ``status`` is missing or not a
       string proves no completion at all, so it is ``run_failed`` too,
       never a pass;
    2. ``range_mismatch``: the manifest's ``input.resolved_base``/
       ``resolved_head`` are not the prepared scratch commits (a range the
       context cannot verify is ``unknown_coverage``, never a pass);
    3. ``tool_failures``: any OCR tool call failed — the chosen rule (the
       alternative, reporting failures inside a complete review, is
       recorded in QUALIFICATION.md): findings may rest on reads that
       failed, so the review is held and the failures named; a
       manifest-bearing document without ``tool_calls`` or without its
       ``failure`` count cannot evaluate this rule, and an unevaluated
       rule is ``unknown_coverage`` (s5 cleanup 1) — never an assumed zero;
    4. ``incomplete_coverage``: the manifest coverage gaps.
    """
    if not isinstance(document, dict):
        return None
    status = document.get("status")
    manifest = _live_manifest(document)
    if manifest is None and not isinstance(status, str):
        return None  # not the live shape: the 8a gates decide
    incomplete = []
    if not isinstance(status, str) or status != "complete":
        incomplete.append(f"status {status!r}")
    if manifest is not None and manifest.get("terminal_state") != "complete":
        incomplete.append(f"terminal_state {manifest.get('terminal_state')!r}")
    if incomplete:
        return {"kind": "run_failed",
                "message": "the OCR run did not complete: " + " and ".join(incomplete)}
    if manifest is None:
        return None  # a complete status with no manifest: the 8a gates decide
    resolved = manifest.get("input") if isinstance(manifest.get("input"), dict) else {}
    scratch = (expected.get("scratch_base"), expected.get("scratch_head"))
    named = (resolved.get("resolved_base"), resolved.get("resolved_head"))
    if not all(isinstance(value, str) and value for value in scratch + named):
        return {"kind": "unknown_coverage",
                "message": "the manifest's resolved range cannot be verified "
                           "against the prepared scratch commits"}
    if named != scratch:
        return {"kind": "range_mismatch",
                "message": f"the manifest reviewed {named[0]}..{named[1]}, "
                           f"not the prepared scratch commits {scratch[0]}.."
                           f"{scratch[1]}"}
    tools = document.get("tool_calls")
    failures = _int_or_none(tools.get("failure")) \
        if isinstance(tools, dict) else None
    if failures is None:
        missing = "the document carries no tool_calls" \
            if not isinstance(tools, dict) \
            else "tool_calls carries no failure count"
        return {"kind": "unknown_coverage",
                "message": f"{missing}; the OCR run's tool call failures "
                           "cannot be verified, so the review is held"}
    details = tools.get("failure_details") if isinstance(tools, dict) else None
    # A file_read refused for an inverted line range, or a code_search whose regex git
    # grep could not compile, is the model's own argument error returned to it as a
    # tool result: nothing went unread, so such errors alone never hold. Only a
    # STRING tool name can be looked up (a list or dict would raise); anything
    # else is simply not an argument error, so the run holds conservatively
    # (review f6257f67cae6).
    def argument_error(entry):
        name = entry.get("tool_name") or entry.get("tool")
        prefixes = ARGUMENT_ERROR_PREFIXES.get(name) if isinstance(name, str) else None
        return bool(prefixes) and str(entry.get("error") or "").startswith(prefixes)

    argument_errors = [entry for entry in details or () if isinstance(entry, dict)
                       and argument_error(entry)] \
        if isinstance(details, list) else []
    if failures and not (isinstance(details, list)
                         and len(details) == failures == len(argument_errors)):
        detail = ""
        if isinstance(details, list) and details \
                and isinstance(details[0], dict):
            first = details[0]
            detail = (f" (first: {first.get('tool_name') or first.get('tool') or 'tool'}: "
                      f"{str(first.get('error') or '')[:120]})")
        return {"kind": "tool_failures",
                "message": f"{failures} OCR tool call(s) failed{detail}; the "
                           "review is held (any tool failure makes it "
                           "incomplete)"}
    if not coverage["complete"]:
        return {"kind": "incomplete_coverage",
                "message": coverage["reason"] or "the manifest coverage is "
                                                 "incomplete"}
    return None


def _usage(document) -> dict:
    """Token usage and elapsed time from the live shape (Task 8d):
    ``summary``'s input/output/cache/total tokens and the manifest's
    ``elapsed_ms``. A field the document does not report stays None —
    unknown, never zero."""
    usage = dict.fromkeys(USAGE_KEYS)
    if not isinstance(document, dict):
        return usage
    summary = document.get("summary")
    if isinstance(summary, dict):
        for name in tuple(usage):
            if name == "elapsed_ms":
                continue
            value = _int_or_none(summary.get(name))
            if value is not None:
                usage[name] = value
    manifest = _live_manifest(document)
    if manifest is not None:
        elapsed = _int_or_none(manifest.get("elapsed_ms"))
        if elapsed is not None:
            usage["elapsed_ms"] = elapsed
    return usage


def _failure(raw, document, coverage, expected=None):
    """The first failure the run proves, in priority order."""
    if raw.get("timed_out"):
        return {"kind": "deadline",
                "message": "OCR did not finish before the controller deadline"}
    if document is None:
        return {"kind": "no_result",
                "message": f"OCR left no readable result (exit {raw.get('exit_code')})"}
    run_failure = document.get("run_failure")
    if run_failure:
        return {"kind": "run_failure", "message": str(run_failure)[:500]}
    warnings = [warning for warning in document.get("warnings", [])
                if isinstance(warning, str)]
    if document.get("token_budget_reached") is True \
            or any(BUDGET_HINT.search(warning) for warning in warnings):
        matched = next((warning for warning in warnings
                        if BUDGET_HINT.search(warning)), None)
        return {"kind": "budget",
                "message": matched or "the token budget was reached; "
                                     "the published results are partial"}
    if any(TIMEOUT_HINT.search(warning) for warning in warnings):
        matched = next(warning for warning in warnings if TIMEOUT_HINT.search(warning))
        return {"kind": "timeout", "message": matched[:500]}
    if raw.get("exit_code") not in (0, None):
        return {"kind": "ocr_error", "message": f"OCR exited {raw['exit_code']}"}
    live = _live_failure(document, coverage, expected or {})
    if live is not None:
        return live
    if not coverage["complete"]:
        kind = "unknown_coverage" if coverage["source"] == "unknown" else "incomplete_coverage"
        return {"kind": kind, "message": coverage["reason"] or "the coverage is incomplete"}
    return None


def normalize_ocr_result(raw, expected) -> dict:
    """The version-1 OCR review result from one run record.

    Exactly :data:`RESULT_KEYS` — a schema separate from the Pi version-2
    report, and with no specification verdict: an empty finding list never
    fabricates spec acceptance, which stays a separate manager acceptance
    record tied to the reviewed tree. A tree that differs from the current
    package head invalidates the review; a document carrying the live run
    manifest (Task 8d) is complete only when both the top-level ``status``
    and the manifest's ``terminal_state`` are ``complete``, the manifest's
    resolved range equals the expected scratch commits, every changed file
    is in ``coverage.completed`` ∪ ``coverage.reused`` with nothing failed
    and nothing waived over a changed file, and no OCR tool call failed;
    unrecognized shapes stay ``unknown_coverage`` holds; malformed findings
    and line ranges are rejected.
    """
    if not isinstance(raw, dict):
        raise ValueError("normalize_ocr_result needs the OCR run record")
    expected = _checked_expected(expected)
    failure = None
    if expected["current_tree"] != expected["reviewed_tree"]:
        failure = {"kind": "tree_changed",
                   "message": "the package head is a different tree than the "
                              "reviewed snapshot; the review is invalidated"}
    document = raw.get("document")
    document = document if isinstance(document, dict) else None
    findings = _findings(document, expected["changed_files"])
    coverage = _coverage(document, expected["changed_files"])
    if failure is None:
        failure = _failure(raw, document, coverage, expected)
    complete = failure is None
    quality = "unknown"
    if complete:
        quality = "fail" if any(finding["severity"] in BLOCKING_SEVERITIES
                                for finding in findings) else "pass"
    return {"backend": "ocr", "model": expected["model"],
            "reviewed_base": expected["reviewed_base"],
            "reviewed_head": expected["reviewed_head"],
            "reviewed_tree": expected["reviewed_tree"],
            "complete": complete, "coverage": coverage, "findings": findings,
            "usage": _usage(document),
            "quality_verdict": quality,
            "artifacts": dict(expected["artifacts"]),
            "failure": failure}


def _held_result(package, head_tree, model, kind, message, artifacts) -> dict:
    """A held version-1 result for a review that never produced a readable
    one: incomplete, unknown quality, the failure named. Holds are the
    manager's — never a pass and never a fed-back worker round."""
    return {"backend": "ocr", "model": model,
            "reviewed_base": str(package.get("base") or ""),
            "reviewed_head": str(package.get("head") or ""),
            "reviewed_tree": head_tree or "", "complete": False,
            "coverage": {"complete": False, "files": {}, "source": "none",
                         "reason": message},
            "findings": [], "usage": _usage(None), "quality_verdict": "unknown",
            "artifacts": dict(artifacts),
            "failure": {"kind": kind, "message": message}}


def run_review(package, cfg, scratch, artifacts_dir=None, ident="review", reviewer=None) -> dict:
    """One full OCR review of an evidence package (Task 8b's controller
    entry): ``prepare_ocr_review`` → ``run_ocr_review`` → a freshness
    snapshot → ``normalize_ocr_result``, with the raw run record and the
    normalized result stored as artifacts beside the package.

    Since Stage 5 (``docs/plans/specs/s5-ocr-partial-retry.md``) a first
    attempt OCR itself ended partial — a held ``run_failed`` result whose
    document ``status`` is the string ``"partial"``, with exit 0, no
    timeout, and an attempt no longer than half of the configured OCR
    budget, so a retry as slow as the first still fits — is re-run exactly once with a
    fresh preparation; every other outcome, and a partial one too slow to
    afford the retry, keeps today's single attempt (the run record saying
    why in ``retry_skipped``). The final result, status and artifacts come
    from the last attempt, and the earlier attempt is recorded additively
    in the run record's ``attempts`` — its session usage is never merged
    into the result's.

    Returns ``{"backend": "ocr", "status": "reviewed"|"held", "result":
    <version-1 result>, "run": <run record or None>, "artifacts": {…}}``.
    An OCR-side refusal — a blocked preparation, a malformed result, a tree
    that changed during the run — is a held review carrying the reason,
    never an exception: the controller holds for the manager instead of
    crashing the loop or job that asked for the review. No Pi reviewer is
    involved anywhere on this path."""
    folder = Folder(package["folder"])
    try:
        head_tree = folder.tree(package["head"])
    except (RuntimeError, OSError, ValueError):
        head_tree = None
    artifacts = {}
    if artifacts_dir is not None:
        artifacts = {"run_record": str(Path(artifacts_dir) / f"{ident}.ocr-run.json"),
                     "result_record": str(Path(artifacts_dir) / f"{ident}.ocr-result.json")}

    def write_artifacts(run, result):
        if artifacts_dir is None:
            return
        Path(artifacts_dir).mkdir(parents=True, exist_ok=True)
        if run is not None:
            Path(artifacts["run_record"]).write_text(json.dumps(run, indent=2) + "\n",
                                                       encoding="utf-8")
        Path(artifacts["result_record"]).write_text(json.dumps(result, indent=2) + "\n",
                                                     encoding="utf-8")

    def held(kind, message, run=None):
        identity = _reviewer_identity(cfg, reviewer)
        result = _held_result(package, head_tree, identity["model"], kind, message, artifacts)
        write_artifacts(run, result)
        return {"backend": "ocr", "status": "held", "result": result,
                "run": run, "artifacts": dict(artifacts)}

    def attempt():
        """One full attempt — preparation, run, freshness snapshot,
        normalization. Returns ``(prepared, run, result, resolved)``:
        ``resolved`` is the finished record when the attempt itself
        resolved to a held review (a refused or blocked preparation, an
        invalid result), with whatever pieces it produced."""
        try:
            # `reviewer` rides only when the caller resolved one (item 8b),
            # keeping the plain three-argument seam the tests patch.
            prepared = (prepare_ocr_review(package, cfg, scratch, reviewer)
                        if reviewer is not None else prepare_ocr_review(package, cfg, scratch))
        except (ValueError, RuntimeError, OSError) as exc:
            return None, None, None, held("blocked", f"the OCR preparation was refused: {exc}")
        if prepared.get("blocked"):
            return None, None, None, held("blocked", "the OCR review is blocked: "
                                          + "; ".join(prepared["blocked"]))
        try:
            # Freshness around the run: the folder is snapshotted immediately
            # before and after the review, and only a change DURING the run
            # invalidates it (the worktree may legitimately differ from the
            # immutable head snapshot before the review starts; that is the
            # reviewed evidence, not drift).
            before = folder.snapshot(None, "trypulacion OCR review baseline", scratch)
        except (RuntimeError, OSError):
            before = None
        run = run_ocr_review(prepared)
        try:
            after = folder.snapshot(None, "trypulacion OCR review freshness", scratch,
                                    since=before) if before is not None else None
            current_tree = (prepared["package"]["head_tree"]
                            if after is None or folder.tree(after) == folder.tree(before)
                            else folder.tree(after))
        except (RuntimeError, OSError) as exc:
            current_tree = prepared["package"]["head_tree"]  # no proof of drift: review stands
            run = {**run, "freshness_error": str(exc)}
        expected = {"reviewed_base": prepared["package"]["base"],
                    "reviewed_head": prepared["package"]["head"],
                    "reviewed_tree": prepared["package"]["head_tree"],
                    "current_tree": current_tree,
                    # A deleted file has nothing to cover; its removal is in the diff.
                    "changed_files": [path for path in prepared["package"]["changed_files"]
                                      if path not in prepared["package"].get("deleted_files", ())],
                    "model": prepared["identity"]["model"],
                    "artifacts": {"raw_output": run["output_file"],
                                  "background_file": prepared["scratch"]["background_file"],
                                  **artifacts},
                    "scratch_base": prepared["scratch"]["base"],
                    "scratch_head": prepared["scratch"]["head"]}
        try:
            result = normalize_ocr_result(run, expected)
        except ValueError as exc:
            return prepared, run, None, held("invalid_result",
                                             f"the OCR result was refused: {exc}", run=run)
        return prepared, run, result, None

    def finish(run, result):
        write_artifacts(run, result)
        return {"backend": "ocr", "status": "reviewed" if result["complete"] else "held",
                "result": result, "run": run, "artifacts": dict(artifacts)}

    prepared, run, result, resolved = attempt()
    if resolved is not None:
        # a refused or blocked preparation, or an invalid result: exactly
        # today's single attempt, never retried
        return resolved
    document = run.get("document")
    partial = (not result["complete"] and result["failure"] is not None
               and result["failure"].get("kind") == "run_failed"
               and isinstance(document, dict) and document.get("status") == "partial"
               and run.get("exit_code") == 0 and run.get("timed_out") is False)
    if not partial:
        return finish(run, result)
    if run["elapsed_seconds"] > cfg.ocr_timeout_minutes * 60 / 2:
        # a second attempt as slow as the first could not fit inside the configured OCR budget
        # (the retry gets its own full deadline, so a slow retry can still take the total past it):
        # today's single attempt stands, the run record saying why
        return finish({**run, "retry_skipped": "no_time_for_retry"}, result)

    # The one retry: a fresh preparation (its own scratch root, session dir
    # and output file) and run of the same package. The earlier attempt is
    # recorded additively — timing, session usage, failure, scratch root —
    # and its usage is never merged into the result's.
    attempts = [{"elapsed_seconds": run["elapsed_seconds"],
                 "exit_code": run["exit_code"], "timed_out": run["timed_out"],
                 "budget": run["budget"], "session_usage": run["session_usage"],
                 "failure_kind": result["failure"]["kind"],
                 "scratch_root": prepared["scratch"]["root"]}]
    retry = {"count": 1, "reason": "partial_coverage"}
    retry_prepared, retry_run, retry_result, retry_resolved = attempt()
    if retry_resolved is not None and retry_prepared is None:
        # the retry's preparation was refused or blocked: the FIRST attempt's
        # held result stands, the run record saying why — never an exception
        return finish({**run, "retry_skipped": "retry_preparation_failed: "
                       + retry_resolved["result"]["failure"]["message"]}, result)
    if retry_resolved is not None:
        # the retry ran but its own result was refused: the last attempt's
        # held record stands, carrying the additive keys
        run = {**retry_resolved["run"], "attempts": attempts, "retry": retry}
        write_artifacts(run, retry_resolved["result"])
        return {**retry_resolved, "run": run}
    return finish({**retry_run, "attempts": attempts, "retry": retry}, retry_result)
