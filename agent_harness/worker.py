"""One sandboxed GLM-5.3 call in a folder edited in place.

The call runs detached from the command that started it, so its manager (the
person's interactive session, or the headless engine from Phase 3) can leave and
come back: the spec, live state, report and before/after snapshots of every call
are under calls/<id>/.
"""
import contextlib
import copy
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path, PurePosixPath

from .config import (BINARY_RE, PACKAGE_RE, WORKER_TOOLS, MEMORY_TOOLS, MCP_TOOLS, GRAPH_TOOLS,
                     effective_roles, ocr_reviewer_identity, review_backend_of, wake_greeting)
from .graph_bridge import GraphStore, check_artifact, read_stage_bindings
from .graph_config import parse_graphify
from .integrations import (Integrations, IntegrationError, ROLES, REVIEW_ROLES, HARNESS_SKILL,
                           GRAPH_BUNDLE_EXTENSION)
from .contract import role_instruction, role_report_schema, validate_role_report
from .contract import (FOLDER_WORKER, MAX_DECISION_STRING_LENGTH, REPAIR_PROMPT_MARKER, REPORT_REPAIR,
                       RoleReportError, WORKER_RESUME, WORKER_RETRY,
                       load_report_template, worker_launch_env, worker_report_contract)
from .context import controller_event, short
from .folder import (REF_PREFIX, DOCS, DRAFTS, IDENTITY, LEGACY_DRAFTS, Folder, FolderBusy,
                     git_paths, project_checks_path, repository_identity, run_git)
from .gate import fallback_identity, record_exhaustion, retire_cooldown, worker_account, worker_blocked_until
from .paths import cache_root
from .providers import CLIProviders, ProviderError, jsonl, loads_lenient
from .runtimes import UnknownRuntime, get as get_runtime, worker as worker_runtime
from .sandbox import (SANDBOX_EXEC, BoundaryError, check_grant, child_env, host_private_paths,
                     runner_env, seatbelt_profile)

#: Stream and activity helpers, and the jcode session machinery, moved behind
#: the runtime adapters (item 8a); re-exported for the import paths that
#: predate them (the adapters own the definitions in ``runtimes/``).
from .runtimes.base import ACTIVITY_INTERVAL, save_json, target_of  # noqa: F401
from .runtimes.jcode import (JCODE_SESSION_ID_RE, copy_session_file, copy_stream,  # noqa: F401
                             jcode_target, safe_jcode_session_id)
from .runtimes.pi import (REPAIR_MEMORY_TOOLS, REPAIR_READ_TOOLS, copy_with_activity)  # noqa: F401

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
#: The git accident-guard template (AM-001 prevention); see resources/git_guard.sh.
GIT_GUARD_TEMPLATE = Path(__file__).resolve().parent / "resources" / "git_guard.sh"
#: The bundled worker presets (Task 7), one stage field naming role, skills
#: and tools together; see resources/presets.json.
PRESETS = json.loads((Path(__file__).resolve().parent / "resources" / "presets.json")
                     .read_text(encoding="utf-8"))
ACTIVE = ("starting", "running")
#: The bounds a stage's `checks` and the project's checks.json share
#: (MANAGER_TOKEN_SAVING_PLAN Task 1): at most 8 non-empty commands of at
#: most 2000 characters each.
MAX_STAGE_CHECKS = 8
MAX_STAGE_CHECK_LENGTH = 2000
#: The roles whose calls merge the project's default checks ahead of their
#: own; investigate and review roles ignore the file entirely.
PROJECT_CHECK_ROLES = ("implement", "verify")
#: The roles whose Pi calls receive the profile's memory store as a write
#: grant automatically (Q2 decision, 2026-11-05): every existing role that
#: uses memory today. The planned maintenance role (Stage 5) must keep an
#: isolated project-specific store, so any other or future role string — a
#: synthetic `maintenance` included — gets no automatic grant.
MEMORY_GRANT_ROLES = ("implement", "investigate", "verify", "task_review", "final_review")
MAX_CONTEXT_LENGTH = 100000
DIFF_SHOW_LIMIT = 400000
CALL_ID_RE = re.compile(r"[0-9a-f]{12}")
#: The tool-event regex, the activity interval and the repair tool baselines
#: moved behind the runtime adapters (item 8a) and are re-exported by the
#: imports above; the pumps and session helpers live in ``runtimes/pi.py`` and
#: ``runtimes/jcode.py``.
#: The tools a report-only repair may keep from the original call now live
#: with their runtime adapters (``runtimes/pi.py``); re-exported above.
#: Where the repair's own launch evidence lives, so it never erases the
#: original call's prompt, profile or argv.
REPAIR_PROFILE_NAME = "report-repair.sb"
REPAIR_PROMPT_NAME = "report-repair-prompt.txt"
#: Directory names whose content `cleanup` never touches, however git or a
#: report names it (item 3): the `.docs` working documents and the
#: controller's `.trypulacion` drafts (the former `.agent-manager` name too,
#: Publish 3). DRAFTS carries a trailing slash for the exclude file; a path
#: component never does, so the comparison uses the bare names — never the
#: exclude rules, which a repo may not carry.
PROTECTED_DIR_NAMES = (DOCS, DRAFTS.rstrip("/"), LEGACY_DRAFTS.rstrip("/"))


def automatic_memory_grant(cfg, role, runtime, integrated):
    """The memory store a call may write with no approval prompt: the
    profile's `memory_dir`, resolved, for the memory-using roles on a runtime
    with the memory extension in integrated mode — None otherwise (jcode has
    no memory extension, legacy mode has no integrations). The caller still
    runs the same `check_grant` and store-overlap checks as an explicit
    grant."""
    if not integrated or not get_runtime(runtime).supports["memory_extension"] \
            or cfg.memory_dir is None or role not in MEMORY_GRANT_ROLES:
        return None
    return str(Path(cfg.memory_dir).expanduser().resolve())


def install_git_guard(scratch, real_git=None):
    """Place the git accident guard at <scratch>/bin/git and return the bin dir.

    The guard (resources/git_guard.sh) is put first on a worker child's PATH:
    it refuses the git operations that can hide or discard the user's
    uncommitted work (stash; reset --hard/--merge/--keep; clean; restore;
    switch; rebase; checkout path restoration) and execs the real git for
    everything else with the original argv unchanged. The real git is
    resolved here, before the guard can shadow it. An accident guard, not a
    security boundary: an absolute path such as /usr/bin/git bypasses it.
    """
    bin_dir = Path(scratch) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    guard = bin_dir / "git"
    guard.write_text(GIT_GUARD_TEMPLATE.read_text().replace(
        "@REAL_GIT@", shlex.quote(real_git or shutil.which("git") or "git")))
    guard.chmod(0o755)
    return bin_dir


def read_from(path, offset):
    """What a log gained after `offset` bytes: the output of one Pi run."""
    with path.open("rb") as handle:
        handle.seek(offset)
        return handle.read().decode(errors="replace")


def command_groups(pid):
    """Process groups of a process's children. Pi starts every bash command in a
    group of its own, which a signal to Pi's group does not reach."""
    children = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    groups = set()
    for child in children:
        try:
            groups.add(os.getpgid(int(child)))
        except (ProcessLookupError, ValueError):
            pass
    return groups - {pid}


def stop_worker(proc):
    """Stop Pi and the commands it started. Pi kills its command groups itself on
    SIGTERM; when Pi has to be killed instead, they are killed here."""
    if proc.poll() is not None:
        return
    groups = command_groups(proc.pid)
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        groups |= command_groups(proc.pid)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def check_tail(text, lines=40, limit=4000):
    """The bounded end of a check's output that status.json keeps."""
    return "\n".join(text.splitlines()[-lines:])[-limit:]


#: The most bytes of one check's log segment ever read back into memory at
#: once (harness_issues/009): check_tail keeps at most 40 lines / 4000
#: *characters* of it, and a UTF-8 character spans up to 4 bytes, so the
#: bound is 4 x 4000 bytes plus slack, whatever the check wrote.
CHECK_READ_BYTES = 32768


def read_check_output(log, offset, bound=CHECK_READ_BYTES):
    """The bounded end of one check's log segment (harness_issues/009).

    A runaway check can make the segment arbitrarily long, so never more than
    `bound` bytes are read back into memory: read from near the end of the log
    — never before the segment's own start — and let check_tail trim what
    status.json keeps. `offset` comes from the binary log handle, a real byte
    position, never a text-mode tell() cookie (harness_issues/010)."""
    with open(log, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        handle.seek(max(offset, size - bound))
        return handle.read().decode(errors="replace")


def preset_of(name):
    """The named bundled preset, or the ValueError naming all of them."""
    try:
        return PRESETS[name]
    except (KeyError, TypeError):
        raise ValueError(f"Unknown stage preset {name!r}; the bundled presets are: "
                         + ", ".join(PRESETS)) from None


def apply_preset(stage):
    """Expand a stage's bundled `preset` field: the preset's role and skills
    fill only fields the stage itself leaves unset, the field is dropped, and
    the preset's tools come back for start() to use when the manager chose
    none — so explicit stage fields and --tools always win. A stage without a
    preset comes back unchanged with no tools."""
    if not isinstance(stage, dict) or "preset" not in stage:
        return stage, None
    preset = preset_of(stage["preset"])
    expanded = {key: value for key, value in stage.items() if key != "preset"}
    for field in ("role", "skills"):
        if field not in expanded:
            expanded[field] = list(preset[field]) if field == "skills" else preset[field]
    return expanded, list(preset["tools"])


def check_stage(stage):
    if not isinstance(stage, dict):
        raise ValueError("Stage must be a JSON object with title, task and acceptance")
    unknown = set(stage) - {"title", "task", "acceptance", "context", "role", "skills", "worker_runtime",
                            "checks", "preset", "touches", "after", "id"}
    if unknown:
        raise ValueError(f"Unexpected stage fields: {sorted(unknown)}")
    for key in ("title", "task", "acceptance"):
        value = stage.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Stage needs a non-empty {key}")
        if len(value) > MAX_DECISION_STRING_LENGTH:
            raise ValueError(f"Stage {key} is too long; split the stage")
    context = stage.get("context", "")
    if not isinstance(context, str) or len(context) > MAX_CONTEXT_LENGTH:
        raise ValueError("Stage context must be a string of reasonable length")
    result = {"title": stage["title"], "task": stage["task"], "acceptance": stage["acceptance"], "context": context}
    if "id" in stage:
        if not isinstance(stage["id"], str) or not stage["id"].strip():
            raise ValueError("Stage id must be non-empty text")
        result["id"] = stage["id"]
    for key in ("touches", "after"):
        if key in stage:
            values = stage[key]
            if (not isinstance(values, list) or len(values) > 200 or
                    any(not isinstance(value, str) or not value.strip() or len(value) > 2000 for value in values)):
                raise ValueError(f"Stage {key} must be a bounded list of non-empty strings")
            if key == "touches" and any(value.startswith("/") or "\\" in value or
                                        any(part in ("", ".", "..") for part in value.rstrip("/").split("/"))
                                        for value in values):
                raise ValueError("Stage touches must be repository-relative POSIX globs")
            result[key] = list(values)
    if "role" in stage:
        if stage["role"] not in ROLES:
            raise ValueError("Unsupported stage role")
        result["role"] = stage["role"]
    if "skills" in stage:
        if (not isinstance(stage["skills"], list) or len(stage["skills"]) > 16 or
                any(not isinstance(s, str) or not s.strip() for s in stage["skills"])):
            raise ValueError("Stage skills must be a bounded list of IDs")
        result["skills"] = list(dict.fromkeys(stage["skills"]))
    if "worker_runtime" in stage:
        if stage["worker_runtime"] not in ("pi", "jcode"):
            raise ValueError('Stage worker_runtime must be "pi" or "jcode"')
        result["worker_runtime"] = stage["worker_runtime"]
    if "preset" in stage:
        # The name is validated here; apply_preset (called by start()) expands
        # the field away, so it never reaches a recorded stage.
        preset_of(stage["preset"])
    if "checks" in stage:
        # The harness runs these after the worker, so they are bounded the same
        # way wherever a stage comes from. An empty list means none and is kept
        # out of the stage entirely.
        checks = stage["checks"]
        if (not isinstance(checks, list) or len(checks) > MAX_STAGE_CHECKS or
                any(not isinstance(command, str) or not command.strip() or len(command) > MAX_STAGE_CHECK_LENGTH
                    for command in checks)):
            raise ValueError(f"Stage checks must be at most {MAX_STAGE_CHECKS} non-empty commands "
                             f"of at most {MAX_STAGE_CHECK_LENGTH} characters")
        if checks:
            result["checks"] = list(checks)
    return result


def touches_overlap(first, second):
    def prefix(pattern):
        match = re.search(r"[\*?\[]", pattern)
        return (pattern[:match.start()], bool(match)) if match else (pattern, False)

    a, aw = prefix(first)
    b, bw = prefix(second)
    if len(a) > len(b):
        a, b, aw, bw = b, a, bw, aw
    return b.startswith(a) and (len(a) == len(b) or not a or a.endswith("/") or b[len(a)] == "/" or aw)


def plan_waves(stages, max_parallel_workers=3, done=()):
    if type(max_parallel_workers) is not int or max_parallel_workers < 1:
        raise ValueError("max_parallel_workers must be a positive integer")
    stages = [check_stage(stage) for stage in stages]
    ids = [stage.get("id") for stage in stages]
    if any(not ident for ident in ids):
        raise ValueError("Each stage needs an id")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate stage ids")
    pending = [stage for stage in stages if stage["id"] not in done]
    finished = set(done) | {dep for stage in stages for dep in stage.get("after", []) if dep not in ids}
    waves = []
    while pending:
        ready = [stage for stage in pending if set(stage.get("after", [])) <= finished]
        if not ready:
            raise ValueError("dependency cycle: " + ", ".join(stage["id"] for stage in pending))
        wave = []
        for stage in ready:
            touches = stage.get("touches")
            if wave and (not touches or any(not prior.get("touches") or any(
                    touches_overlap(a, b) for a in touches for b in prior["touches"]) for prior in wave)):
                continue
            wave.append(stage)
            if len(wave) == max_parallel_workers or not touches:
                break
        waves.append([stage["id"] for stage in wave])
        finished.update(waves[-1])
        pending = [stage for stage in pending if stage not in wave]
    return waves


def read_project_checks(root):
    """The project's default checks from <root>/.trypulacion/checks.json (the
    former .agent-manager/checks.json while only it exists: folder.project_checks_path).

    The file is untrusted repository content, so it faces the same bounds as a
    stage's own checks: a JSON object {"checks": [str, ...]} of at most 8
    non-empty commands of at most 2000 characters. A missing file means no
    project checks; anything else refuses with the file named, before any
    launch. Only implement and verify calls read it (effective_checks)."""
    path = project_checks_path(root)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ValueError(f"Invalid project checks file {path}: {exc}") from None
    checks = document.get("checks") if isinstance(document, dict) else None
    problems = []
    if not isinstance(checks, list):
        problems.append('it must be a JSON object like {"checks": ["command", ...]}')
    elif len(checks) > MAX_STAGE_CHECKS:
        problems.append(f"it lists more than {MAX_STAGE_CHECKS} commands")
    elif any(not isinstance(command, str) or not command.strip()
             or len(command) > MAX_STAGE_CHECK_LENGTH for command in checks):
        problems.append(f"every command must be non-empty text of at most "
                        f"{MAX_STAGE_CHECK_LENGTH} characters")
    if problems:
        raise ValueError(f"Invalid project checks file {path}: " + "; ".join(problems))
    return list(checks)


def read_project_setup(root):
    path = project_checks_path(root)
    if not path.exists():
        return {"commands": [], "link": []}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        setup = document.get("setup", {})
        if not isinstance(setup, dict) or set(setup) - {"commands", "link"}:
            raise ValueError("setup must contain only commands and link lists")
        commands, links = setup.get("commands", []), setup.get("link", [])
        if (not isinstance(commands, list) or len(commands) > MAX_STAGE_CHECKS or
                any(not isinstance(c, str) or not c.strip() or len(c) > MAX_STAGE_CHECK_LENGTH for c in commands)):
            raise ValueError("invalid setup commands")
        if not isinstance(links, list) or len(links) > 200:
            raise ValueError("invalid setup links")
        for link in links:
            if (not isinstance(link, str) or not link or "\\" in link or
                    Path(link).is_absolute() or any(part in (".", "..") for part in link.split("/")) or
                    link.split("/")[0] in (".git", ".agent-manager", ".trypulacion")):
                raise ValueError(f"invalid setup link {link!r}")
        return {"commands": commands, "link": links}
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid project setup in {path}: {exc}") from exc


def effective_checks(root, stage):
    """The check commands start() records for `stage` in the repository at `root`.

    A preset field is expanded first, so its role decides, and the stage runs
    through check_stage — the existing validation — so a malformed raw stage
    (the CLI meets stages before start() validates them) refuses with the
    established ValueError instead of failing inside the merge. Implement and
    verify calls then merge the project's default checks (read_project_checks)
    ahead of the stage's own, without duplicates; other roles keep the stage's
    own alone (review roles refuse checks in start() anyway). More than
    MAX_STAGE_CHECKS distinct commands refuse before launch, naming the
    project checks file — a stage's acceptance checks are never silently
    dropped. start() records exactly this list, and the CLI's fix-loop routing
    reads it too, so the two decisions cannot drift; the merge is idempotent,
    so re-merging a recorded stage on retries and resumes never accumulates
    duplicates."""
    if not isinstance(stage, dict):
        return []
    expanded = apply_preset(stage)[0]
    own = check_stage(expanded).get("checks") or []
    if expanded.get("role", "implement") not in PROJECT_CHECK_ROLES:
        return list(own)
    merged = list(dict.fromkeys([*read_project_checks(root), *own]))
    if len(merged) > MAX_STAGE_CHECKS:
        raise ValueError(f"Merging {project_checks_path(root)} with the stage's own checks gives "
                         f"{len(merged)} distinct commands, more than the {MAX_STAGE_CHECKS} allowed; "
                         "remove duplicates or split the stage")
    return merged


def check_tools(tools, integrated=False):
    tools = list(dict.fromkeys(tools))
    unsupported = [tool for tool in tools if tool not in WORKER_TOOLS +
                   (MEMORY_TOOLS + MCP_TOOLS + GRAPH_TOOLS if integrated else [])]
    if not tools or unsupported:
        raise ValueError(f"Worker tools must be a non-empty subset of {WORKER_TOOLS}; got {unsupported or tools}")
    return tools


def check_requirement(spec):
    binary, _, package = spec.partition(":")
    binary, package = binary.strip(), (package or binary).strip()
    if not BINARY_RE.fullmatch(binary) or not PACKAGE_RE.fullmatch(package):
        raise ValueError(f"Unusable executable or package name: {spec}")
    return {"binary": binary, "package": package}


def duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"


#: How a review package's execution_evidence entries must be read (recovery
#: Task 2): only a provenance tree equal to the reviewed candidate's tree is
#: proof for that candidate, and controller-run results are never inferred
#: from absence. Worker-claimed checks stay in the implementer's report.
EXECUTION_EVIDENCE_NOTE = (
    "Execution evidence the controller ran itself, one entry per implementation call in the "
    "reviewed range; the worker's own claimed checks stay separate in implementer_report. "
    "applies_to_review_head is true only when the entry's check_provenance tree equals the "
    "reviewed candidate's tree: 'current' results are the only ones that prove this candidate, "
    "'historical' ones ran against an older tree and prove only that tree, 'invalidated' ones "
    "had their check batch change the source, and 'unknown' means no provenance was recorded "
    "(older calls). Failed, timed-out and unavailable checks stay exactly that: report them as "
    "findings, and never present non-current evidence as passing checks for this candidate.")


def execution_evidence_entry(call_id, status, head_tree):
    """One controller-run check evidence entry for a review package
    (recovery Task 2).

    The call's results are copied verbatim — a failed or timed-out check stays
    failed — and applicability is proven, never inferred: without a recorded
    provenance, without a tree the batch left unchanged, or without the head
    tree to compare with, the entry is unknown or invalidated and can never
    stand for the reviewed candidate.
    """
    status = status if isinstance(status, dict) else {}
    provenance = status.get("check_provenance")
    provenance = provenance if isinstance(provenance, dict) else None
    tree = provenance.get("tree") if provenance is not None else None
    if provenance is None:
        applies, applicability = False, "unknown"
    elif tree is None:
        # The batch changed the source (or its snapshots disagreed), so its
        # results cannot prove any current tree.
        applies, applicability = False, "invalidated"
    elif head_tree is None:
        applies, applicability = False, "unknown"
    elif tree == head_tree:
        applies, applicability = True, "current"
    else:
        applies, applicability = False, "historical"
    return {"call_id": call_id, "harness_checks": status.get("harness_checks"),
            "checks_passed": status.get("checks_passed"), "check_provenance": provenance,
            "applies_to_review_head": applies, "applicability": applicability}


def describe_ignore_changes(changes):
    """Lines explaining files an ignore-rule change made git see differently."""
    if not changes:
        return []
    labels = {"ignored_kept": "ignored, but still on disk (kept, so not shown as deleted)",
              "newly_visible": "no longer ignored, existed before the call (shown as added)"}
    lines = []
    for key, label in labels.items():
        entry = changes.get(key) or {"paths": [], "count": 0}
        if entry["count"]:
            more = entry["count"] - len(entry["paths"])
            lines.append(f"  {label}: " + ", ".join(entry["paths"]) + (f" (+{more} more)" if more else ""))
    return ["", "ignore rules changed what git sees:", *lines] if lines else []


def failure_of(exc):
    kind = "exhausted" if exc.exhausted else "transient" if exc.transient else "error"
    return {"kind": kind, "message": str(exc)[-2000:], "reset_at": exc.reset_at}


def install_tool(cfg, store, binary, package):
    """Install one executable the user approved, with the fixed installer.

    Only the validated names vary; they are passed as a single argv element.
    """
    if os.environ.get("AGENT_MANAGER_JOB"):
        raise ValueError("Installs need the user's approval; they cannot be run from inside a job")
    requirement = check_requirement(f"{binary}:{package or binary}")
    if shutil.which(requirement["binary"]):
        return {**requirement, "installed": True, "already_present": True}
    if not cfg.tool_install_command:
        raise ValueError("tool_install_command is not configured; install it manually")
    command = [*cfg.tool_install_command, requirement["package"]]
    store.event("tool_install_started", **requirement, command=command)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=cfg.tool_install_timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        store.event("tool_install_failed", **requirement, error=str(exc))
        raise ValueError(f"Installing {requirement['package']} failed: {exc}") from exc
    installed = bool(shutil.which(requirement["binary"]))
    output = (result.stdout + result.stderr)[-4000:]
    store.event("tool_install_finished", **requirement, returncode=result.returncode,
                installed=installed, output=output)
    return {**requirement, "installed": installed, "returncode": result.returncode, "output": output[-1000:]}


class WorkerCalls:
    def __init__(self, cfg, store, home):
        self.cfg, self.store, self.home = cfg, store, Path(home).resolve()
        self.calls = store.root / "calls"
        self.locks = store.root / "locks"
        self.providers = CLIProviders(cfg, store)
        self.integrations = Integrations(cfg, store.root)
        self.proc = None

    @staticmethod
    def without_unavailable_graph(spec, manifest, graph):
        """Keep the pinned integration while removing the unavailable graph surface."""
        manifest = copy.deepcopy(manifest)
        skills = manifest.get("skills", [])
        paths = manifest.get("skill_paths", [])
        graph_paths = {path for skill, path in zip(skills, paths) if skill == HARNESS_SKILL}
        manifest["skills"] = [skill for skill in skills if skill != HARNESS_SKILL]
        if "skill_paths" in manifest:
            manifest["skill_paths"] = [path for path in paths if path not in graph_paths]
        if "available_skills" in manifest:
            manifest["available_skills"] = [skill for skill in manifest["available_skills"] if skill != HARNESS_SKILL]
        if "catalogue" in manifest:
            manifest["catalogue"] = [entry for entry in manifest["catalogue"] if entry.get("id") != HARNESS_SKILL]
        if "plugins" in manifest:
            manifest["plugins"] = [name for name in manifest["plugins"] if name != "graphify"]
        manifest["tools"] = [tool for tool in manifest.get("tools", []) if tool not in GRAPH_TOOLS]
        extension = str(Path(manifest["bundle"]) / GRAPH_BUNDLE_EXTENSION) if manifest.get("bundle") else None
        if "native_extensions" in manifest:
            manifest["native_extensions"] = [path for path in manifest["native_extensions"] if path != extension]
        flags = manifest.get("worker_flags", [])
        kept, index = [], 0
        while index < len(flags):
            if (index + 1 < len(flags) and
                    ((flags[index] == "-e" and flags[index + 1] == extension) or
                     (flags[index] == "--skill" and flags[index + 1] in graph_paths))):
                index += 2
            else:
                kept.append(flags[index])
                index += 1
        if "worker_flags" in manifest:
            manifest["worker_flags"] = kept
        if "environment" in manifest:
            manifest["environment"] = {key: value for key, value in manifest["environment"].items()
                                       if not key.startswith("AGENT_MANAGER_GRAPH_")}
        reason = f"Graphify unavailable: {graph.get('status')}: {graph.get('reason')}"
        manifest.setdefault("warnings", []).append(reason)
        spec["stage"] = {**spec["stage"], "skills": [skill for skill in spec["stage"].get("skills", [])
                                                    if skill != HARNESS_SKILL]}
        spec["tools"] = manifest["tools"]
        spec["plugins"] = [name for name in spec["plugins"] if name != "graphify"]
        spec["integrations"] = manifest
        spec.pop("graph", None)
        spec["graph_unavailable"] = {key: graph.get(key) for key in ("status", "reason")}
        return manifest

    # -- call files --------------------------------------------------------

    def call_dir(self, call_id):
        path = self.calls / call_id
        if not CALL_ID_RE.fullmatch(call_id) or not (path / "call.json").exists():
            raise ValueError(f"Unknown worker call {call_id}")
        return path

    def read(self, call_id):
        path = self.call_dir(call_id)
        return path, json.loads((path / "call.json").read_text()), json.loads((path / "status.json").read_text())

    @staticmethod
    def write_status(call_dir, **changes):
        path = call_dir / "status.json"
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update(changes)
        temporary = path.with_name("status.json.tmp")
        temporary.write_text(json.dumps(current, indent=2) + "\n")
        os.replace(temporary, path)
        return current

    # -- the one report-only repair (recovery Task 1) -----------------------

    @staticmethod
    def repair_tools(spec):
        """The read-only tool set a report repair keeps from the original call:
        the runtime's own baseline (read/grep/find/ls, plus the Pi
        remember/recall memory tools a version-2 integration mandates)."""
        baseline = get_runtime(spec.get("worker_runtime", "pi")).repair_tool_baseline
        return [tool for tool in spec.get("tools", []) if tool in baseline]

    @staticmethod
    def report_repair_marker(status):
        """The durable report-repair marker of a call status, when one exists."""
        repair = status.get("report_repair") if isinstance(status, dict) else None
        return repair if isinstance(repair, dict) and repair.get("attempted") else None

    @classmethod
    def report_repair_exhausted(cls, status):
        """Whether the call's one same-conversation report repair was already
        attempted and never produced a valid accepted report."""
        marker = cls.report_repair_marker(status)
        return marker is not None and not marker.get("succeeded")

    @staticmethod
    def _roots_overlap(first, second):
        """Whether two paths are equal or one contains the other (component
        wise, after resolution — never a string prefix)."""
        first, second = Path(first).resolve(), Path(second).resolve()
        return first == second or first in second.parents or second in first.parents

    @property
    def scratch_root(self):
        """Outside every repository: a temp directory inside the harness checkout
        would look to git and other upward-searching tools like part of it."""
        return Path(self.cfg.scratch_dir).expanduser().resolve() if self.cfg.scratch_dir else cache_root() / "scratch"

    def scratch(self, call_id):
        return self.scratch_root / call_id

    # -- optional graph context for selected calls (stage 4) ---------------

    def graph_store(self):
        """Controller graph storage for worker calls, or None when disabled.

        Graphs live under the runtime's ``graphs/`` directory and share its
        ``locks/`` directory, so preparation serializes against every other
        harness call on the repository. Tests may override this to inject a
        fake builder or toolchain.
        """
        from . import graph_bridge
        from .plugins import resolve_plugins
        settings = parse_graphify(resolve_plugins(self.cfg)["graphify"])
        backend = graph_bridge.ensure(self.cfg)
        if backend is None:
            return None
        return GraphStore(self.store.root, settings)

    def prepare_call_graph(self, folder, base, role, pinned=None):
        """Bind the call's graph to its exact base snapshot, before launch.

        Returns ``{'status': 'ready', 'record': ...}`` with the fields recorded
        in the call spec, or the graph's unavailable status dict (without its
        large manifest/coverage payloads). Runs while the caller holds the
        repository lock, so preparation uses the already captured base with
        ``locked=True`` and never takes the lock a second time.

        ``pinned`` (stage 5) is a previous call's graph record to reuse
        instead of preparing a new graph — an unchanged resume keeps its
        original binding even though the checkout may have drifted since
        (the tool discloses that as ``stale_for_working_tree``), and a
        transient review retry keeps the binding of the immutable candidate.
        A review role accepts the pin only while the binding's tree still
        matches the exact exported snapshot this reviewer will read (the
        call base, whose tree equals the review head); a changed candidate
        falls through to a fresh binding at the new head. A pin that no
        longer points at a valid binding document and artifact is reported
        as an unavailable graph rather than silently rebuilt.
        """
        from .plugins import resolve_plugins
        settings = parse_graphify(resolve_plugins(self.cfg, folder.root)["graphify"])
        if not settings.enabled:
            return {"status": "disabled", "reason": "graphify is not enabled in this profile"}
        from . import graph_bridge
        if graph_bridge.ensure(self.cfg, folder.root) is None:
            return {"status": "disabled", "reason": "graphify is not enabled in this profile"}
        graphs = self.graph_store()
        if graphs is None:
            graphs = GraphStore(self.store.root, settings)
        if isinstance(pinned, dict) and pinned.get("binding"):
            fresh_candidate = role in REVIEW_ROLES and pinned.get("tree") != folder.tree(base)
            if not fresh_candidate:
                problem = self._pinned_binding_problem(pinned)
                if problem is None:
                    record = {key: pinned[key] for key in ("binding", "graph_id", "snapshot", "tree",
                                                           "scope", "corpus_digest", "context")
                              if key in pinned}
                    record["reused"] = True
                    return {"status": "ready", "record": record}
                return problem
        if role not in REVIEW_ROLES:
            # Task 7b: a fresh implement/verify call first reuses the newest
            # stage binding whose exact base (indexed tree) and scope equal
            # this call's base — the accepted stage's distributed graph. The
            # pinned path above already kept running/resumed calls and
            # reviews on their immutable pins.
            reused = self._stage_binding_reuse(folder, base)
            if reused is not None:
                return reused
        context = "immutable_export" if role in REVIEW_ROLES else "working_tree"
        result = graphs.prepare(folder, snapshot=base, scope=folder.relative, locked=True)
        if result.get("status") != "ready":
            return {key: result[key] for key in ("status", "reason", "graph_id", "holder")
                    if result.get(key) is not None}
        binding = graphs.write_binding(result, context=context)
        return {"status": "ready", "record": {
            "binding": str(binding), "graph_id": result["graph_id"],
            "snapshot": result["binding"]["snapshot"], "tree": result["binding"]["tree"],
            "scope": result["binding"]["scope"]["relative"],
            "corpus_digest": result["identity"]["corpus_digest"],
            "context": context, "reused": result["reused"]}}

    def _stage_binding_reuse(self, folder, base):
        """The newest stage binding whose exact base and scope equal this
        call's base (Task 7b), as a ready record, or None.

        "Exact base" is verified, not assumed: a harness call base is always a
        FRESH snapshot commit, so the accepted snapshot's commit id is never
        the call's base id — the exact base is the indexed TREE (a tree id is
        an exact content hash, so this is equality, not a fuzzy match) plus
        the scope, both checked. A binding whose document or artifact no
        longer validates is skipped, never repaired, and any miss falls back
        to the caller's per-call prepare."""
        try:
            base_tree = folder.tree(base)
        except (RuntimeError, OSError):
            return None
        repository = repository_identity(folder)
        for stage_binding in reversed(read_stage_bindings(self.store.root)):
            if stage_binding.get("scope") != folder.relative \
                    or stage_binding.get("tree") != base_tree \
                    or (stage_binding.get("repository") or {}).get("id") != repository:
                continue
            pinned = {"binding": stage_binding.get("binding"),
                      "graph_id": stage_binding.get("graph_id"),
                      "tree": stage_binding.get("tree")}
            if not pinned["binding"]:
                continue
            try:
                # 8a/7b review carry-over: each candidate document is read and
                # parsed exactly once — the validity check and the corpus
                # digest below share this parse.
                document = json.loads(Path(pinned["binding"]).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(document, dict):
                continue
            if self._pinned_binding_problem(pinned, document) is not None:
                continue
            return {"status": "ready", "record": {
                "binding": pinned["binding"], "graph_id": pinned["graph_id"],
                "snapshot": stage_binding.get("snapshot"), "tree": pinned["tree"],
                "scope": stage_binding.get("scope"),
                "corpus_digest": document.get("corpus_digest"),
                "context": "working_tree", "reused": True}}
        return None

    @staticmethod
    def _pinned_binding_problem(pinned, document=None):
        """Why a pinned graph record cannot be reused, or None when it is valid.
        `document` may carry the binding document already parsed (each caller
        reads a candidate file once)."""
        try:
            if document is None:
                document = json.loads(Path(pinned["binding"]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"status": "unavailable", "reason": f"pinned binding is unreadable: {exc}"}
        if not isinstance(document, dict) or \
                document.get("graph_id") != pinned.get("graph_id") or \
                document.get("tree") != pinned.get("tree"):
            return {"status": "unavailable",
                    "reason": "pinned binding no longer matches its recorded graph"}
        problems = check_artifact(document.get("artifact"))
        if problems:
            return {"status": "invalid_artifact", "reason": "; ".join(problems)[:500]}
        return None

    def graph_refs(self, call_ids):
        """Compact graph references of the calls that carried one (stage 5).

        One entry per call id whose spec has a ``graph`` record: the call's
        role, the bound graph id, the binding document and its artifact, the
        exact snapshot/tree, scope, corpus digest and query context — the
        durable reference a stage archive, retention preview or handoff
        keeps, never the graph body. Call ids without a graph (legacy,
        unselected) are skipped, and unknown ids are skipped rather than
        raised, so an archive can still name calls whose directory is gone.
        """
        refs = []
        for call_id in call_ids:
            try:
                _, spec, _ = self.read(call_id)
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                continue
            graph = (spec or {}).get("graph")
            if not isinstance(graph, dict) or not graph.get("binding"):
                continue
            artifact = None
            try:
                document = json.loads(Path(graph["binding"]).read_text(encoding="utf-8"))
                artifact = document.get("artifact") if isinstance(document, dict) else None
            except (OSError, ValueError):
                artifact = None
            refs.append({
                "call_id": (spec or {}).get("call_id", call_id),
                "role": ((spec or {}).get("integrations") or {}).get("role")
                or (spec or {}).get("stage", {}).get("role", "implement"),
                "graph_id": graph.get("graph_id"),
                "binding": graph.get("binding"),
                "artifact": artifact,
                "snapshot": graph.get("snapshot"),
                "tree": graph.get("tree"),
                "scope": graph.get("scope"),
                "corpus_digest": graph.get("corpus_digest"),
                "context": graph.get("context"),
            })
        return refs

    # -- starting a call ---------------------------------------------------

    @contextlib.contextmanager
    def group_record(self, source, group):
        if not isinstance(group, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", group):
            raise ValueError("group must be a simple identifier")
        folder = Folder(source)
        repo_id = repository_identity(folder)
        key = f"worktree_group:{repo_id}:{group}"
        self.locks.mkdir(parents=True, exist_ok=True)
        with (self.locks / f"group-{repo_id}-{group}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = self.store.meta(key)
            if not record or record["repository"] != str(folder.root):
                raise ValueError(f"Unknown group {group} in {folder.root}")
            yield folder, key, record, repo_id

    def group_task_call(self, name, task):
        from .loops import FixLoops
        if not task.get("calls"):
            raise ValueError(f"Task {name} has no completed call")
        call = task["calls"][-1]
        loops = FixLoops(self)
        for path in sorted(loops.root.glob("*/loop.json")):
            record = loops.load(path.parent.name)
            if record.get("first_call") != call:
                continue
            record = loops.status(path.parent.name)
            if record["state"] == "running":
                raise ValueError(f"Task {name} loop is still running")
            call = record["current_call"]
        return call

    def integrate(self, source, group):
        with self.group_record(source, group) as (folder, key, record, repo_id):
            if record.get("state") in ("delivered", "abandoned"):
                raise ValueError(f"Group {group} is {record['state']}")
            tasks = record["tasks"]
            if not tasks:
                raise ValueError("Group has no tasks")
            checks = read_project_checks(folder.root)
            setup = read_project_setup(folder.root)
            snapshots, calls = {}, {}
            for name, task in tasks.items():
                calls[name] = self.group_task_call(name, task)
                status = self.status(calls[name])
                if status["state"] in ACTIVE or not status.get("after"):
                    raise ValueError(f"Task {name} has no completed after snapshot")
                snapshots[name] = status["after"]
            integration = record.get("integration")
            if integration:
                for name, snapshot in integration["merged"].items():
                    if snapshots.get(name) != snapshot:
                        raise ValueError(f"Previously integrated task {name} changed")
                tree = Path(integration["worktree"])
                if not tree.is_dir() or Folder(tree).common_dir != folder.common_dir:
                    raise ValueError(f"Integration worktree is missing or invalid: {tree}")
            else:
                root = (Path(self.cfg.worktrees_dir).expanduser().resolve() if self.cfg.worktrees_dir else
                        cache_root() / "worktrees")
                if self._roots_overlap(root, folder.root) or self._roots_overlap(root, self.store.root):
                    raise ValueError("worktrees_dir must be separate from the repository and runtime")
                tree = root / repo_id / group / "_integration"
                if not tree.parent.resolve().is_relative_to(root) or tree.exists() or tree.is_symlink():
                    raise ValueError(f"Invalid integration worktree destination: {tree}")
                tree.parent.mkdir(parents=True, exist_ok=True)
                run_git(folder.root, "worktree", "add", "--detach", str(tree), record["base"])
                integration = {"worktree": str(tree), "head": record["base"], "merged": {}}
                record["integration"] = integration
                self.store.set_meta(key, record)
            with os.fdopen(Folder(tree).lock(self.locks, f"integrate {group}"), "r"):
                pending = integration.get("in_progress")
                if pending:
                    current_head = run_git(tree, "rev-parse", "HEAD")
                    if current_head not in (integration["head"], pending.get("candidate")):
                        raise ValueError(f"Integration worktree HEAD changed: {tree}")
                    run_git(tree, "reset", "--mixed", integration["head"])
                    run_git(tree, "reset", "--hard", integration["head"])
                    untracked = git_paths(tree, "ls-files", "--others", "--exclude-standard", "-z")
                    created = sorted(set(untracked) - set(pending["untracked"]))
                    if created:
                        run_git(tree, "clean", "-fd", "--", *created,
                                env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"})
                    integration.pop("in_progress")
                    self.store.set_meta(key, record)
                if run_git(tree, "rev-parse", "HEAD") != integration["head"]:
                    raise ValueError(f"Integration worktree HEAD changed: {tree}")
                if git_paths(tree, "diff", "--name-only", "-z", "HEAD"):
                    raise ValueError(f"Integration worktree has tracked changes: {tree}")
                if not integration.get("setup_done"):
                    notes = []
                    for link in dict.fromkeys([*setup["link"], *([DOCS] if (folder.root / DOCS).is_dir() else [])]):
                        src, dest = folder.root / link, tree / link
                        if not src.exists():
                            notes.append(f"missing source: {link}")
                            continue
                        parent = dest.parent.resolve()
                        if parent != tree and tree not in parent.parents:
                            raise ValueError(f"link parent escapes worktree: {link}")
                        if dest.is_symlink() and dest.resolve() == src.resolve():
                            continue
                        if dest.exists() or dest.is_symlink():
                            raise ValueError(f"link destination already exists: {link}")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.symlink_to(src, target_is_directory=src.is_dir())
                    if setup["commands"]:
                        ident = uuid.uuid4().hex[:12]
                        scratch = self.scratch(ident)
                        scratch.mkdir(parents=True, exist_ok=True)
                        spec = {"call_id": ident, "folder": str(tree), "cwd": str(tree),
                                "stage": {"checks": setup["commands"]}, "writable_paths": [], "worker_runtime": "pi"}
                        results = self.run_checks(spec, scratch, threading.Event())
                        failed = next((r for r in results if not r["passed"]), None)
                        if failed:
                            return {"status": "needs_setup", "reason": f"setup command failed: {failed['command']}",
                                    "checks": results, "setup_notes": notes}
                    integration["setup_done"] = True
                    self.store.set_meta(key, record)
                if integration.get("check_baseline"):
                    ident = uuid.uuid4().hex[:12]
                    current = Folder(tree).snapshot(None, "Integration retry state", self.scratch(ident),
                                                    since=integration["head"])
                    dirty = git_paths(tree, "diff", "--name-only", "-z", integration["check_baseline"], current)
                    if dirty:
                        raise ValueError("Integration check left changed files: " + ", ".join(dirty))
                    integration.pop("check_baseline")
                    self.store.set_meta(key, record)
                for name, snapshot in snapshots.items():
                    if name in integration["merged"]:
                        continue
                    previous = integration["head"]
                    ident = uuid.uuid4().hex[:12]
                    scratch = self.scratch(ident)
                    scratch.mkdir(parents=True, exist_ok=True)
                    worktree = Folder(tree)
                    baseline = worktree.snapshot(None, "Integration pre-merge state", scratch, since=previous)
                    integration["in_progress"] = {
                        "task": name, "candidate": None,
                        "untracked": git_paths(tree, "ls-files", "--others", "--exclude-standard", "-z"),
                    }
                    self.store.set_meta(key, record)
                    try:
                        run_git(tree, "merge", "--no-commit", "--no-ff", snapshot,
                                env={**os.environ, **IDENTITY})
                    except RuntimeError:
                        conflicts = git_paths(tree, "diff", "--name-only", "--diff-filter=U", "-z")
                        if conflicts:
                            run_git(tree, "merge", "--abort")
                            integration.pop("in_progress")
                            self.store.set_meta(key, record)
                            return {"status": "conflict", "task": name, "files": conflicts}
                        raise
                    merged_tree = run_git(tree, "write-tree")
                    head = run_git(tree, "commit-tree", merged_tree, "-p", previous, "-p", snapshot,
                                   "-m", f"Integrate task {name}", env={**os.environ, **IDENTITY})
                    integration["in_progress"]["candidate"] = head
                    self.store.set_meta(key, record)
                    run_git(tree, "reset", "--hard", head)
                    spec = {"call_id": ident, "folder": str(tree), "cwd": str(tree),
                            "stage": {"checks": checks}, "writable_paths": [], "worker_runtime": "pi"}
                    before = worktree.snapshot(None, "Integration check input", scratch, since=head)
                    try:
                        results = self.run_checks(spec, scratch, threading.Event())
                    except (OSError, RuntimeError, ValueError, ProviderError):
                        run_git(tree, "reset", "--hard", previous)
                        current = worktree.snapshot(None, "Integration failed check state", scratch, since=previous)
                        if worktree.tree(current) != worktree.tree(baseline):
                            ref = f"{REF_PREFIX}/groups/{repo_id}/{group}/check-baseline"
                            worktree.set_ref(ref, baseline)
                            integration["check_baseline"] = baseline
                        integration.pop("in_progress")
                        self.store.set_meta(key, record)
                        raise
                    after = worktree.snapshot(None, "Integration check output", scratch, since=head)
                    changed = git_paths(tree, "diff", "--name-only", "-z", before, after)
                    if any(not result["passed"] for result in results) or changed:
                        run_git(tree, "reset", "--hard", previous)
                        current = worktree.snapshot(None, "Integration failed check state", scratch, since=previous)
                        if worktree.tree(current) != worktree.tree(baseline):
                            ref = f"{REF_PREFIX}/groups/{repo_id}/{group}/check-baseline"
                            worktree.set_ref(ref, baseline)
                            integration["check_baseline"] = baseline
                        integration.pop("in_progress")
                        self.store.set_meta(key, record)
                        return {"status": "checks_failed", "task": name, "checks": results, "changed": changed}
                    integration.pop("in_progress")
                    integration["head"] = head
                    integration["merged"][name] = snapshot
                    integration.setdefault("calls", {})[name] = calls[name]
                    self.store.set_meta(key, record)
                ref = f"{REF_PREFIX}/groups/{repo_id}/{group}/integrated"
                run_git(folder.root, "update-ref", ref, integration["head"])
                integration["ref"] = ref
                record["state"] = "integrated"
                self.store.set_meta(key, record)
                return {"status": "integrated", "integrated": ref, "head": integration["head"]}

    def deliver(self, source, group):
        with self.group_record(source, group) as (folder, key, record, _):
            integration = record.get("integration", {})
            if record.get("state") != "integrated" or not integration.get("ref"):
                raise ValueError("Group has no integrated snapshot")
            with os.fdopen(folder.lock(self.locks, f"deliver {group}"), "r"):
                head = run_git(folder.root, "rev-parse", "HEAD")
                changed = sorted(set(git_paths(folder.root, "diff", "--name-only", "-z", "HEAD") +
                                     git_paths(folder.root, "diff", "--cached", "--name-only", "-z", "HEAD")))
                if head != record["base"] or changed:
                    if head != record["base"]:
                        changed = sorted(set(changed + git_paths(folder.root, "diff", "--name-only", "-z",
                                                                 record["base"], head)))
                    raise ValueError("Checkout changed since group base: " +
                                     ", ".join((["HEAD"] if head != record["base"] else []) + changed))
                paths = git_paths(folder.root, "diff", "--name-only", "--no-renames", "-z",
                                  record["base"], integration["head"])
                excluded = [p for p in paths if p == DOCS or p.startswith(DOCS + "/")]
                ignored = folder.check_ignored(paths, no_index=True)
                if excluded or ignored:
                    raise ValueError("Cannot deliver protected or ignored paths: " + ", ".join(sorted(set(excluded + ignored))))
                patch = run_git(folder.root, "diff", "--binary", "--no-renames", record["base"],
                                integration["head"], strip=False)
                if patch:
                    run_git(folder.root, "apply", "--check", "--", "-", input=patch)
                    run_git(folder.root, "apply", "--", "-", input=patch)
                record["state"] = "delivered"
                self.store.set_meta(key, record)
                return {"status": "delivered", "paths": paths}

    def abandon_group(self, source, group):
        with self.group_record(source, group) as (_, key, record, __):
            if record.get("state") == "delivered":
                raise ValueError("Group is already delivered")
            for name, task in record["tasks"].items():
                if task.get("calls") and self.status(self.group_task_call(name, task))["state"] in ACTIVE:
                    raise ValueError(f"Task {name} is still running")
            record["state"] = "abandoned"
            self.store.set_meta(key, record)
            return {"status": "abandoned"}

    def cleanup_group(self, source, group, dry_run=False):
        with self.group_record(source, group) as (folder, key, record, _):
            if record.get("state") not in ("delivered", "abandoned"):
                raise ValueError("Group must be delivered or abandoned before cleanup")
            for name, task in record["tasks"].items():
                if task.get("calls") and self.status(self.group_task_call(name, task))["state"] in ACTIVE:
                    raise ValueError(f"Task {name} is still running")
            paths = [entry["worktree"] for entry in record["tasks"].values()]
            if record.get("integration"):
                paths.append(record["integration"]["worktree"])
            for path in paths:
                tree = Path(path)
                if tree.exists() and (tree.is_symlink() or tree.resolve() == folder.root or
                                      Folder(tree).root != tree.resolve() or
                                      Folder(tree).common_dir != folder.common_dir):
                    raise ValueError(f"Invalid group worktree: {path}")
            from .loops import FixLoops
            loops = FixLoops(self)
            for path in paths:
                holders = self._cleanup_holders(Path(path).resolve(), loops)
                if holders:
                    raise ValueError(f"cleanup refused: {', '.join(holders)} is still running in {path}")
            if not dry_run:
                with contextlib.ExitStack() as locks:
                    for path in paths:
                        if Path(path).exists():
                            locks.enter_context(os.fdopen(Folder(path).lock(self.locks, f"cleanup {group}"), "r"))
                    for path in paths:
                        if Path(path).exists():
                            run_git(folder.root, "worktree", "remove", "--force", path)
                    run_git(folder.root, "worktree", "prune")
                    record["cleaned"] = True
                    self.store.set_meta(key, record)
            return {"worktrees": paths, "dry_run": dry_run}

    def review_group(self, source, group, specification, *, skills=None, runtime=None):
        with self.group_record(source, group) as (_, __, record, ___):
            integration = record.get("integration", {})
            if record.get("state") != "integrated" or not integration.get("ref"):
                raise ValueError("Group has no integrated snapshot")
            calls = list(integration["calls"].values())
            return self.review(calls[-1], specification, final=True, skills=skills, runtime=runtime,
                               _group={"base": record["base"], "head": integration["head"],
                                       "folder": integration["worktree"], "calls": calls})

    def start_group(self, source, stage, group, task, **options):
        if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value)
                   for value in (group, task)):
            raise ValueError("group and task must be simple identifiers")
        source = Folder(source)
        expanded, preset_tools = apply_preset(stage)
        stage = check_stage(expanded)
        if options.get("tools") is None and preset_tools:
            options["tools"] = preset_tools
        checks = effective_checks(source.root, stage)
        if checks:
            stage["checks"] = checks
        try:
            setup = read_project_setup(source.root)
        except ValueError as exc:
            return {"status": "needs_setup", "reason": str(exc)}
        grants = [str(check_grant(path, self.store.root)) for path in options.pop("grants", ())]
        roles = options.get("roles") or effective_roles(self.cfg, project_root=source.root)
        repo_id = repository_identity(source)
        key = f"worktree_group:{repo_id}:{group}"
        root = (Path(self.cfg.worktrees_dir).expanduser().resolve() if self.cfg.worktrees_dir else
                cache_root() / "worktrees")
        tree = root / repo_id / group / task
        if self._roots_overlap(root, source.root) or self._roots_overlap(root, self.store.root):
            raise ValueError("worktrees_dir must be separate from the repository and runtime")
        if not tree.parent.resolve().is_relative_to(root):
            raise ValueError("worktree path escapes worktrees_dir")
        self.locks.mkdir(parents=True, exist_ok=True)
        with (self.locks / f"group-{repo_id}-{group}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = self.store.meta(key)
            if record and record["repository"] != str(source.root):
                raise ValueError("group belongs to a different checkout")
            if not record:
                record = {"repository": str(source.root), "base": run_git(source.root, "rev-parse", "HEAD"),
                          "tasks": {}}
                self.store.set_meta(key, record)
            entry = record["tasks"].get(task)
            integration = record.get("integration")
            if (record.get("state") in ("integrated", "delivered", "abandoned") or
                    (integration and (not entry or task in integration["merged"]))):
                raise ValueError("Task is already integrated or the group is closed")
            if entry and entry["worktree"] != str(tree):
                raise ValueError("task worktree path changed")
            if not entry:
                tree.parent.mkdir(parents=True, exist_ok=True)
                if tree.exists() or tree.is_symlink():
                    raise ValueError(f"worktree destination already exists: {tree}")
                run_git(source.root, "worktree", "add", "--detach", str(tree), record["base"])
                entry = {"worktree": str(tree), "setup_done": False, "calls": []}
                record["tasks"][task] = entry
                self.store.set_meta(key, record)
            if not tree.is_dir() or Folder(tree).root != tree or Folder(tree).common_dir != source.common_dir:
                raise ValueError(f"task worktree is missing or belongs to another repository: {tree}")
            notes = entry.get("setup_notes", [])
            docs = source.root / DOCS
            docs_grant = str(docs.resolve()) if docs.is_dir() else None
            if docs_grant:
                target = Path(docs_grant)
                if target == source.root or target in source.root.parents or self._roots_overlap(target, source.common_dir):
                    return {"status": "needs_setup", "reason": ".docs target overlaps the checkout or Git metadata"}
                try:
                    docs_grant = str(check_grant(docs_grant, self.store.root))
                except BoundaryError as exc:
                    return {"status": "needs_setup", "reason": f"invalid .docs target: {exc}"}
                if docs_grant not in grants:
                    grants.append(docs_grant)
            def prepare_group(validated_grants):
                nonlocal notes
                grants = validated_grants
                if entry["setup_done"] and docs_grant:
                    link = tree / DOCS
                    if not link.exists() and not link.is_symlink():
                        try:
                            link.symlink_to(docs, target_is_directory=True)
                        except OSError as exc:
                            return {"status": "needs_setup", "reason": f"setup link .docs failed: {exc}"}
                    elif not link.is_symlink() or link.resolve() != docs.resolve():
                        return {"status": "needs_setup", "reason": "setup link .docs destination already exists"}
                if not entry["setup_done"]:
                    notes = []
                    try:
                        for link in dict.fromkeys([*setup["link"], *([DOCS] if docs.is_dir() else [])]):
                            src, dest = source.root / link, tree / link
                            if not src.exists():
                                notes.append(f"missing source: {link}")
                                continue
                            parent = dest.parent.resolve()
                            if parent != tree and tree not in parent.parents:
                                raise ValueError(f"link parent escapes worktree: {link}")
                            if dest.is_symlink() and dest.resolve() == src.resolve():
                                continue
                            if dest.exists() or dest.is_symlink():
                                raise ValueError(f"link destination already exists: {link}")
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.symlink_to(src, target_is_directory=src.is_dir())
                        if setup["commands"]:
                            ident = uuid.uuid4().hex[:12]
                            scratch = self.scratch(ident)
                            scratch.mkdir(parents=True)
                            spec = {"call_id": ident, "folder": str(tree), "cwd": str(tree),
                                    "stage": {"checks": []},
                                    "writable_paths": grants, "worker_runtime": "pi"}
                            results = []
                            for command in setup["commands"]:
                                spec["stage"]["checks"] = [command]
                                results.extend(self.run_checks(spec, scratch, threading.Event()))
                                if not results[-1]["passed"]:
                                    return {"status": "needs_setup", "reason": f"setup command failed: {command}",
                                            "setup_notes": notes, "checks": results}
                        entry.update(setup_done=True, setup_notes=notes)
                        self.store.set_meta(key, record)
                    except (OSError, RuntimeError, ValueError, ProviderError) as exc:
                        return {"status": "needs_setup", "reason": f"setup failed: {exc}", "setup_notes": notes}
                return None
            options["roles"] = roles
            result = self.start(tree, stage, grants=grants, _before_launch=prepare_group, **options)
            if result.get("status") == "started":
                entry["calls"].append(result["call_id"])
                self.store.set_meta(key, record)
                result["setup_notes"] = notes
            return result

    def start(self, folder, stage, tools=None, requires=(), cwd=None, grants=(), effort=None, job=None,
              since=None, resume=None, mode=None, integration_manifest=None, review_head=None,
              graph_binding=None, runtime=None, review_backend=None, model=None, roles=None, group=None, task=None,
              _before_launch=None, _exact_review=False):
        """Validate, snapshot and launch. Nothing runs unless every precondition
        holds; a refusal says what the manager has to resolve first. `job` is the
        headless job dispatching the call, which may use a repository it claimed;
        `since` is its latest snapshot, which the call's base continues; `resume`
        names an earlier call whose conversation this one continues (see resume());
        `graph_binding` (stage 5) pins the call to a previous call's graph record
        and is honored only together with an unchanged `integration_manifest`;
        `runtime` selects the worker CLI for this call ("pi", the default, or
        the optional "jcode"); `review_backend` (Task 8b) records which review
        backend a review call belongs to, read once at its creation. `model` and
        `roles` (item 8b) are a resumed call's recorded worker identity, kept
        instead of resolving the profile again.

        Item 8b: the roles this call runs as are resolved once here — the
        built-in defaults, the global profile, this project's
        `.trypulacion/config.json` and the runtime choice (a flag or a
        stage's pinned runtime), per key — and recorded in the call's spec; a
        review-role call resolves the reviewer role, every other call the
        worker role."""
        if _exact_review and (not review_head or stage.get("role") not in REVIEW_ROLES):
            raise ValueError("Exact review requires a pinned review head and review role")
        if (group is None) != (task is None):
            raise ValueError("--group and --task must be supplied together")
        if group is not None:
            if job or since or resume or integration_manifest or review_head or graph_binding:
                raise ValueError("grouped starts require a new interactive call")
            return self.start_group(folder, stage, group, task, tools=tools, requires=requires, cwd=cwd,
                                    grants=grants, effort=effort, mode=mode, runtime=runtime,
                                    review_backend=review_backend, model=model, roles=roles)
        folder = Folder(folder)
        stage, preset_tools = apply_preset(stage)
        stage = check_stage(stage)
        if stage.get("checks") and stage.get("role", "implement") in REVIEW_ROLES:
            raise ValueError("Review calls cannot run stage checks")
        checks = effective_checks(folder.root, stage)
        if checks:
            # Task 8: the project's default checks run first, merged once here;
            # retries and resumes re-merge the recorded stage and the merge is
            # idempotent, so nothing accumulates. The headless engine and every
            # resume go through this same start().
            stage["checks"] = checks
        from .plugins import MEMORY_FILES, resolve_plugins
        plugin_settings = resolve_plugins(self.cfg, folder.root)
        from .config import load_project_config, project_config_path
        project_plugins = load_project_config(project_config_path(folder.root)).get("plugins", {})
        rtk_switch = project_plugins.get("rtk", {}).get(
            "enabled", (getattr(self.cfg, "plugins", None) or {}).get("rtk", {}).get("enabled"))
        mode = mode or ("superpowers" if (stage.get("skills") or stage.get("role", "implement") != "implement"
                                          or rtk_switch is True
                                          or any(plugin_settings[name]["enabled"] for name in
                                                 ("superpowers", "ponytail", "ecc", "pi_memory")))
                        else self.cfg.integration_mode)
        if mode not in ("legacy", "superpowers"):
            raise ValueError("Unsupported integration mode")
        integrated = mode == "superpowers"
        # The worker gate first (8a-1): only runtimes whose role includes
        # "worker" — pi, jcode and, since item 4a, codex, and since item 8c-1
        # claude — may run a worker call, so a manager-only adapter refuses
        # exactly as an unknown name does, and the flag's runtime is validated
        # before anything is resolved.
        if runtime is not None:
            try:
                worker_runtime(runtime)
            except UnknownRuntime:
                raise ValueError('worker runtime must be "pi", "jcode", "codex" or "claude"') from None
        # Item 8b: resolve the roles for THIS call — a review-role call reads
        # the reviewer role, every other call the worker role — through the one
        # resolver and project file. A runtime override selects a complete
        # fallback identity; a resumed call keeps the roles it recorded.
        role_key = "reviewer" if stage.get("role") in REVIEW_ROLES else "worker"
        try:
            roles = roles or effective_roles(self.cfg, project_root=folder.root)
            primary = roles[role_key]["runtime"]
            if not resume and runtime and runtime != primary:
                fixed = worker_runtime(runtime).fixed_identity
                fallback = fallback_identity(self.cfg, roles, primary, role_key)
                if fixed:
                    identity = {"runtime": runtime, **fixed}
                elif fallback and fallback["runtime"] == runtime:
                    identity = fallback
                else:
                    raise ValueError(f"{role_key} runtime {primary!r} cannot use override {runtime!r}; "
                                     f"configure the {role_key} identity or its fallback")
                roles = {**roles, role_key: {**roles[role_key], **identity}}
        except ValueError as exc:
            raise ValueError(f"Cannot start a call in {folder.root}: {exc}") from exc
        runtime = runtime or roles[role_key]["runtime"]
        # Fresh calls switch only while their primary account is drained;
        # resumed conversations keep their recorded identity.
        fallback_note = None
        if not resume:
            drained_now = worker_blocked_until(self.store, self.cfg, time.time(), runtime=runtime)
            fallback = fallback_identity(self.cfg, roles, runtime, role_key) if drained_now else None
            if fallback:
                blocked_fallback = (worker_blocked_until(self.store, self.cfg, time.time(),
                                                          runtime=fallback["runtime"])
                                    if role_key == "reviewer" else None)
                if blocked_fallback:
                    return {"status": "worker_drained", "reset_at": blocked_fallback,
                            "next": "Wait for the reset, or run `usage --refresh` to check again"}
                fallback_note = {
                    "switched_from": {"runtime": runtime, "model": roles[role_key]["model"],
                                      "effort": roles[role_key]["effort"]},
                    "runtime": fallback["runtime"], "model": fallback["model"],
                    "effort": fallback["effort"], "role": role_key,
                    "reason": f"the {role_key} account is drained until "
                              f"{time.ctime(drained_now)}; started on the configured fallback"}
                runtime = fallback["runtime"]
                roles = {**roles, role_key: {**roles[role_key], **fallback}}
                adapter = worker_runtime(runtime)
                # Review 2d263844b623 finding 3: an explicitly passed effort
                # was pinned against the pre-switch identity (doctor
                # --sandbox --live passes the primary's); the launched
                # identity carries its own configured effort, so the caller's
                # value no longer describes this call and must not fail the
                # integrated effort check below.
                effort = None
        try:
            adapter = worker_runtime(runtime)
        except UnknownRuntime:
            # An OCR review never starts a worker call (worker.review routes
            # it before start), so a review-role stage resolving to the ocr
            # runtime is refused here, exactly like a flag runtime that is
            # not a worker runtime.
            raise ValueError('worker runtime must be "pi", "jcode", "codex" or "claude"') from None
        # The runtime's own readiness gate (jcode: fixed max effort, no
        # inherited JCODE_* switches, the pinned binary/version/key check;
        # codex: a passing boundary probe stored for the installed CLI
        # version; Pi needs none) runs before anything is snapshotted or
        # spawned.
        gate = adapter.reviewer_preflight if role_key == "reviewer" else adapter.preflight
        setup = gate(self.cfg, effort, store=self.store)
        if setup is not None and setup.get("status"):
            return setup
        if not integrated and (stage.get("skills") or stage.get("role", "implement") != "implement"):
            raise ValueError("Roles and assigned skills require superpowers integration mode")
        if integrated and effort not in (None, roles[role_key]["effort"]):
            raise ValueError("Integrated task workers must use the configured max effort")
        if tools is None:
            # A preset's tools fill only an absent choice (Task 7); an explicit
            # selection, empty included, behaves exactly as before presets.
            tools = preset_tools or self.cfg.worker_tools
        # Only a runtime that means an empty selection (jcode's
        # --disable-base-tools) admits one; the default worker path keeps
        # the profile's tools.
        tools = ([] if adapter.supports["empty_tool_selection"] and tools == [] else
                 check_tools(tools or self.cfg.worker_tools, integrated))
        grants = [str(check_grant(path, self.store.root)) for path in grants]
        memory_source = plugin_settings["pi_memory"].get("source")
        memory_available = (plugin_settings["pi_memory"]["enabled"] and memory_source
                            and all((Path(memory_source).expanduser() / part).is_file() for part in MEMORY_FILES))
        memory_grant = (automatic_memory_grant(self.cfg, stage.get("role", "implement"), runtime, integrated)
                        if memory_available or integration_manifest else None)
        if memory_grant:
            # Q2 (2026-11-05): the profile's memory store is permission for
            # the roles that use memory, in interactive and headless mode
            # alike (headless dispatch reaches this same start). The same
            # grant checks as an explicit --grant apply, a store failing them
            # stops the call, and an explicit grant of the same path never
            # duplicates the entry. Only this directory is automatic.
            try:
                memory_grant = str(check_grant(memory_grant, self.store.root))
            except BoundaryError as exc:
                return {"status": "needs_setup",
                        "reason": f"Configured memory store cannot be a write grant: {exc}",
                        "next": "Fix or clear memory_dir in the profile: it must be an absolute directory "
                                "separate from the home, the repository and the harness runtime"}
            if memory_grant not in grants:
                grants = [*grants, memory_grant]
        if _before_launch:
            lexical = Path(os.path.abspath(folder.path / cwd)) if cwd else folder.path
            if lexical != folder.path and folder.path not in lexical.parents:
                raise ValueError(f"Working directory {lexical} is outside the folder {folder.path}")
        workdir = folder.inside(cwd, grants, require_exists=not _before_launch)
        resolved = None
        retry_graph = False
        if integrated:
            try:
                if integration_manifest and integration_manifest.get("worker_runtime", "pi") != runtime:
                    if resume or not job or not review_head or role_key != "reviewer":
                        raise IntegrationError("Pinned integration runtime changed; start a fresh call")
                    self.integrations.verify(integration_manifest)
                    if integration_manifest["role"] != stage.get("role", "implement"):
                        raise IntegrationError("Cannot resume an implementer as a reviewer")
                    integration_manifest = None
                    retry_graph = True
                if integration_manifest:
                    self.integrations.verify(integration_manifest)
                    resolved = integration_manifest
                    if resolved["role"] != stage.get("role", "implement"):
                        raise IntegrationError("Cannot resume an implementer as a reviewer")
                else:
                    resolved = self.integrations.prepare(folder.path, folder.root, stage.get("role", "implement"),
                                                         stage.get("skills", []), tools, [folder.path, *grants],
                                                         runtime=runtime)
                tools = resolved["tools"]
                memory = Path(resolved["memory_dir"]) if resolved["memory_dir"] else None
                if memory and not any(memory == Path(p) or Path(p) in memory.parents for p in [folder.path, *grants]):
                    raise IntegrationError("Resumed memory store no longer has a writable grant")
                if resolved["role"] in REVIEW_ROLES:
                    if not workdir.is_relative_to(folder.root):
                        raise IntegrationError("Reviewer working directory must be inside the source repository")
                    # A Pi reviewer keeps only its memory store; a jcode reviewer
                    # (B4: no memory extension) keeps only its scratch.
                    grants = [str(memory)] if memory else []
            except IntegrationError as exc:
                return {"status": "needs_setup", "reason": str(exc)}
        requires = [check_requirement(spec) for spec in requires]
        missing = [entry for entry in requires if not shutil.which(entry["binary"])]
        if missing:
            return {"status": "needs_install", "missing": missing,
                    "next": "Ask the user, then run `install --binary B --package P` for each"}
        # The gate checks the account of the runtime THIS call will run on
        # (review f6257f67cae6: a `--runtime codex` flag start checks the
        # Codex account; a fallback switch has already moved the call, so a
        # drained fallback account refuses here with its own window) — the
        # same key record_exhaustion writes below.
        blocked = worker_blocked_until(self.store, self.cfg, time.time(), runtime=runtime)
        if blocked:
            if resume:
                # Item 4b-4: a resume keeps the identity its call recorded, so
                # a drained conversation is never continued on the fallback.
                # Review 2d263844b623 finding 4: the guidance says exactly
                # what a fresh call would run right now — the primary, or the
                # configured fallback only while the primary's account is the
                # drained one and the fallback's is usable (the same decision
                # the switch above makes) — with the last report as context.
                try:
                    profile = effective_roles(self.cfg, project_root=folder.root)
                except ValueError:
                    profile = roles
                primary = profile[role_key]["runtime"]
                if worker_blocked_until(self.store, self.cfg, time.time(), runtime=primary):
                    fallback = fallback_identity(self.cfg, profile, primary, role_key)
                    fresh = (f"the configured fallback runtime {fallback['runtime']!r}"
                             if fallback and not worker_blocked_until(
                                 self.store, self.cfg, time.time(), runtime=fallback["runtime"])
                             else f"the primary runtime {primary!r}, once its account resets")
                else:
                    fresh = f"the primary runtime {primary!r}"
                return {"status": "worker_drained", "reset_at": blocked,
                        "next": "A resumed call keeps the runtime it recorded, so this "
                                "conversation waits for its account (usable again at "
                                f"{time.ctime(blocked)}). Start a fresh call instead — it "
                                f"would start on {fresh} — and pass the call's last report "
                                "as its context"}
            return {"status": "worker_drained", "reset_at": blocked,
                    "next": "Wait for the reset, or run `usage --refresh` to check again"}
        owner = self.store.claim(folder.root)
        if owner and owner != job:
            return {"status": "folder_busy", "holder": {"job": owner},
                    "next": f"Headless job {owner} owns this repository; wait for it, or `adopt` it"}
        call_id = uuid.uuid4().hex[:12]
        try:
            lock = folder.lock(self.locks, call_id)
        except FolderBusy as exc:
            return {"status": "folder_busy", "holder": exc.holder}
        try:
            call_dir = self.calls / call_id
            call_dir.mkdir(parents=True)
            folder.exclude_drafts()
            if _exact_review:
                base = review_head
                folder.set_ref(f"{REF_PREFIX}/{call_id}/base", base)
            else:
                base = folder.snapshot(f"{REF_PREFIX}/{call_id}/base", f"trypulacion {call_id} base",
                                       self.scratch(call_id), since=since)
            if review_head and folder.tree(base) != folder.tree(review_head):
                raise ValueError("Review candidate changed before dispatch; request a fresh review")
            spec = {"call_id": call_id, "folder": str(folder.path), "repository": str(folder.root),
                    "cwd": str(workdir), "stage": stage, "tools": tools, "requires": requires,
                    "writable_paths": grants,
                    "model": setup["model"] if setup else (model or roles[role_key]["model"]),
                    "job": job,
                    "effort": setup["effort"] if setup else (effort or roles[role_key]["effort"]),
                    "base": base, "created_at": time.time(),
                    "resume": resume, "worker_runtime": runtime, "roles": roles}
            spec["plugins"] = ([name for name in ("superpowers", "ponytail", "ecc", "pi_memory")
                                if resolved and name in resolved.get("sources", {})]
                               + (["graphify"] if resolved and HARNESS_SKILL in resolved.get("skills", []) else [])
                               + (["rtk"] if resolved and resolved.get("worker_output_filter", {}).get("enabled") else []))
            if review_backend:
                # Task 8b: the review backend a review call was created with —
                # resumed and repaired work keeps the recorded value.
                spec["review_backend"] = review_backend
            if fallback_note:
                # Item 4b-3/5: the durable record of the fallback switch —
                # which identity ran, which it replaced, and why.
                spec["fallback"] = fallback_note
            # The runtime's per-call pinned state — jcode's isolated home
            # and its deterministic config hash, the codex worker's native
            # permission tables; nothing for Pi (the base class no-ops,
            # whichever way its preflight answered).
            adapter.pin_spec(spec, self.scratch(call_id), setup, resolved,
                             self.integrations, workers=self)
            spec["integration_mode"] = mode
            if resolved:
                spec["integrations"] = resolved
                if resolved["role"] in REVIEW_ROLES:
                    tree = call_dir / "review-tree"
                    folder.export_snapshot(base, tree)
                    relative = workdir.relative_to(folder.root)
                    spec["cwd"] = str(tree / relative)
            if resolved and HARNESS_SKILL in resolved.get("skills", []):
                # The graph is bound to exactly this call's base snapshot, under
                # the lock already held, before any runner exists.
                # With an unchanged manifest, graph_binding pins the previous
                # call's exact binding instead of preparing a new graph.
                graph = self.prepare_call_graph(
                    folder, base, resolved["role"],
                    pinned=graph_binding if integration_manifest or retry_graph else None)
                if graph.get("status") != "ready":
                    self.store.event("worker_call_graph_unavailable", call_id=call_id,
                                     folder=spec["folder"], status=graph.get("status"),
                                     reason=graph.get("reason"))
                    resolved = self.without_unavailable_graph(spec, resolved, graph)
                    tools = resolved["tools"]
                else:
                    spec["graph"] = graph["record"]
            if _before_launch:
                prior_workdir = workdir
                refusal = _before_launch(grants)
                if refusal is not None:
                    shutil.rmtree(call_dir, ignore_errors=True)
                    run_git(folder.root, "update-ref", "-d", f"{REF_PREFIX}/{call_id}/base")
                    return refusal
                try:
                    workdir = folder.inside(cwd, grants)
                    if resolved and resolved["role"] in REVIEW_ROLES and not workdir.is_relative_to(folder.root):
                        raise ValueError("Reviewer working directory must be inside the source repository")
                except ValueError:
                    shutil.rmtree(call_dir, ignore_errors=True)
                    run_git(folder.root, "update-ref", "-d", f"{REF_PREFIX}/{call_id}/base")
                    raise
                spec["cwd"] = str(workdir)
                if workdir != prior_workdir:
                    adapter.pin_spec(spec, self.scratch(call_id), setup, resolved,
                                     self.integrations, workers=self)
                base = folder.snapshot(f"{REF_PREFIX}/{call_id}/base", f"trypulacion {call_id} base",
                                       self.scratch(call_id), since=since)
                spec["base"] = base
                if resolved and resolved["role"] in REVIEW_ROLES:
                    shutil.rmtree(call_dir / "review-tree", ignore_errors=True)
                    folder.export_snapshot(base, call_dir / "review-tree")
                    spec["cwd"] = str(call_dir / "review-tree" / workdir.relative_to(folder.root))
                if resolved and HARNESS_SKILL in resolved.get("skills", []):
                    graph = self.prepare_call_graph(folder, base, resolved["role"],
                                                    pinned=graph_binding if integration_manifest or retry_graph else None)
                    if graph.get("status") != "ready":
                        self.store.event("worker_call_graph_unavailable", call_id=call_id,
                                         folder=spec["folder"], status=graph.get("status"),
                                         reason=graph.get("reason"))
                        resolved = self.without_unavailable_graph(spec, resolved, graph)
                        tools = resolved["tools"]
                    else:
                        spec["graph"] = graph["record"]
            if resolved:
                (call_dir / "integrations.json").write_text(json.dumps(resolved, indent=2) + "\n")
            (call_dir / "call.json").write_text(json.dumps(spec, indent=2) + "\n")
            initial = {"state": "starting", "created_at": spec["created_at"]}
            if isinstance((resume or {}).get("report_repair"), dict):
                # A continued conversation keeps its repair marker from the start
                # (recovery Task 1): the one repair the conversation already used
                # is durable state a new call cannot reset.
                initial["report_repair"] = resume["report_repair"]
            self.write_status(call_dir, **initial)
            with (call_dir / "runner.log").open("w") as log:
                # The runner must not die of a stop signal before it can handle
                # one (harness_issues/017): it starts with SIGTERM blocked — the
                # mask is inherited across exec — and run() unblocks it only
                # once its handler is installed, so a stop in the startup window
                # is delivered to the handler and ends the call `stopped`. The
                # caller's own mask is saved and restored exactly, so a manager
                # thread that already blocks SIGTERM keeps it blocked.
                previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                try:
                    runner = subprocess.Popen(
                        [sys.executable, "-m", "agent_harness", "--home", str(self.home), "worker", "_run", call_id],
                        cwd=PACKAGE_ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True, pass_fds=(lock,),
                        env=runner_env(PACKAGE_ROOT))
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, previous)
            self.write_status(call_dir, runner_pid=runner.pid)
        finally:
            # The runner inherited the descriptor and holds the lock until it exits.
            os.close(lock)
        self.store.event("worker_call_started", call_id=call_id, folder=spec["folder"], cwd=spec["cwd"],
                         title=stage["title"], tools=tools, writable_paths=grants, base=base,
                         runtime=runtime, resumed_from=(resume or {}).get("from"),
                         **({"fallback_from": fallback_note["switched_from"]["runtime"]}
                            if fallback_note else {}))
        # 2a: the enrolled interactive session's durable record (IDs and short
        # status only; nothing when no session is enrolled).
        controller_event(self.store, "worker_call_started", subject=call_id, job_id=job,
                         payload={"call_id": call_id, "title": short(stage["title"], 120),
                                  "folder": spec["folder"], "state": "started",
                                  "runtime": runtime, "tools": tools,
                                  "resumed_from": (resume or {}).get("from")})
        return {"status": "started", "call_id": call_id, "folder": spec["folder"], "cwd": spec["cwd"],
                "tools": tools, "writable_paths": grants, "base": base, "runtime": runtime,
                **({"warnings": resolved["warnings"]} if resolved and resolved.get("warnings") else {}),
                **({"resumed_from": resume["from"]} if resume else {}),
                **({"fallback": fallback_note} if fallback_note else {})}

    def resume(self, call_id, note="", *, job=None, stage=None, tools=None, grants=None, requires=None, cwd=None,
               runtime=None):
        """Continue an earlier call's conversation in a new call, with the manager's
        note as its next message: after a stop or pause, a failure the call could not
        retry, a lost runner, or a finished call the manager wants revised. The worker
        keeps everything it read and did; the new call's diff starts where the old
        call's ended. It runs as the person's own call, never as a headless job's.
        The call's worker runtime is kept: conversations are not portable between
        runtimes, so asking for a different one is refused."""
        status = self.status(call_id)
        _, spec, _ = self.read(call_id)
        if status["state"] in ACTIVE:
            raise ValueError(f"Call {call_id} is still {status['state']}; wait for it or stop it first")
        if self.report_repair_exhausted(status):
            raise ValueError(f"Call {call_id} used its one report repair without a valid report; "
                             "manager intervention is required. Inspect the call evidence and start "
                             "a fresh call to redo the work; this conversation cannot be continued")
        kept_runtime = spec.get("worker_runtime", "pi")
        if runtime is not None and runtime != kept_runtime:
            raise ValueError(f"Worker conversations are not portable between runtimes: call {call_id} ran on "
                             f"{kept_runtime}. Start a fresh call to use {runtime}")
        adapter = get_runtime(kept_runtime)
        tools = adapter.normalize_resume_tools(tools)
        # A runtime may revalidate its own pinned state before resuming (jcode
        # refuses a changed config/executable or home; Pi needs none).
        adapter.verify_resume(spec, self.cfg)
        session = self.session_file(call_id)
        if not session:
            raise ValueError(f"Call {call_id} kept no conversation (calls before 0.7.1 ran without one); "
                             "start a new call with `worker start`")
        if not isinstance(note, str) or len(note) > MAX_CONTEXT_LENGTH:
            raise ValueError("The note must be text of reasonable length")
        failure = status.get("failure") or {}
        ended = status["state"] + (f" ({failure['message']})" if failure.get("message") else "")
        requires = requires if requires is not None else [f"{entry['binary']}:{entry['package']}" for entry in spec["requires"]]
        # Task 7 follow-up: expand a replacement stage's preset before the
        # unchanged-role guard, so a preset-only stage cannot slip a role
        # change past it (the preset would otherwise expand in start(), after
        # the guard). A recorded stage carries no preset field, so this is a
        # no-op unless the manager sent one.
        target_stage = apply_preset(stage or spec["stage"])[0]
        if spec.get("integrations") and target_stage.get("role", "implement") != spec["integrations"]["role"]:
            raise IntegrationError("A resumed conversation cannot change roles; start a fresh call")
        requested_tools = list(tools) if tools is not None else list(spec["tools"])
        if spec.get("integrations"):
            # The runtime re-adds whatever its integration surface mandates on
            # a resumed conversation (Pi's memory/mcp/read tools; a jcode
            # integration never added them, so the manager's choice stands).
            requested_tools = adapter.resumed_tools(requested_tools, spec["integrations"],
                                                    target_stage)
        unchanged = target_stage.get("skills", []) == spec["stage"].get("skills", []) and requested_tools == spec["tools"]
        cwd = cwd or (spec["cwd"] if spec.get("stage", {}).get("role") not in REVIEW_ROLES else spec["folder"])
        return self.start(spec["folder"], target_stage,
                          tools if tools is not None else spec["tools"], requires, cwd,
                          grants if grants is not None else spec["writable_paths"], spec["effort"], job=job,
                          since=status.get("after") or spec["base"], mode=spec.get("integration_mode", "legacy"),
                          model=spec.get("model"), roles=spec.get("roles"),
                          runtime=kept_runtime,
                          integration_manifest=spec.get("integrations") if unchanged else None,
                          # An unchanged resume keeps the original graph binding
                          # even though the checkout may have drifted since; the
                          # query tool discloses that as stale_for_working_tree.
                          graph_binding=spec.get("graph") if unchanged else None,
                          resume={"from": call_id, "session": str(session), "ended": ended[:2000],
                                  "note": note.strip(),
                                  # The conversation's repair marker travels with it
                                  # (recovery Task 1): a continued conversation never
                                  # gets a second report repair.
                                  **({"report_repair": status["report_repair"]}
                                     if isinstance(status.get("report_repair"), dict) else {})})

    def review(self, call_id, specification, *, final=False, base_call=None, skills=None, runtime=None,
               backend=None, _group=None):
        """Interactive equivalent of the controller's fresh snapshot review.
        The reviewer runs on the effective reviewer runtime (the roles and
        the project file; item 8b) unless `runtime` overrides it, and keeps
        the independent immutable evidence package and read-only reviewer
        restrictions either way. The review backend is read once here (Task
        8b): the effective reviewer's, or the one a resumed loop passes from
        its record. With `ocr` no Pi reviewer call is
        created — the OCR review runs synchronously and is recorded as a
        review record under calls/ (see :meth:`ocr_review`)."""
        from .workflow import REVIEW_LIMIT, SuperpowersWorkflow, write_review_package
        status = self.status(call_id)
        _, source, _ = self.read(call_id)
        # Item 8b: the review backend follows the effective reviewer (the
        # project file included) unless this review pins one — read from the
        # repository root the call spec already recorded.
        backend = backend or review_backend_of(self.cfg, project_root=source["repository"])
        if backend == "ocr":
            # Item 6c: an explicit OCR review needs the plugin; the refusal
            # comes before any snapshot or spawn, with the switch named.
            from .plugins import plugin
            if plugin("ocr", self.cfg, source["repository"]) is None:
                raise ValueError("ocr is disabled (plugins.ocr.enabled); "
                                 "enable the ocr plugin or review with the default reviewer")
        if status["state"] in ACTIVE or not status.get("after"):
            raise ValueError("Review needs an ended implementation call with an after snapshot")
        if not source.get("integrations") or source["integrations"]["role"] in REVIEW_ROLES:
            raise ValueError("Review must originate from an integrated implementation/investigation/verification call")
        _, first, _ = self.read(base_call or call_id)
        if (source["folder"], source["repository"]) != (first["folder"], first["repository"]):
            raise ValueError("Cumulative review base must belong to the same repository and folder")
        if _group:
            source = {**source, "folder": _group["folder"]}
            first = {**first, "base": _group["base"]}
        folder = Folder(source["folder"])
        owner = self.store.claim(folder.root)
        if owner:
            return {"status": "folder_busy", "holder": {"job": owner}}
        approved = SuperpowersWorkflow.read_spec(specification)
        ident = uuid.uuid4().hex
        head = (_group["head"] if _group else
                folder.snapshot(None, "Interactive review candidate", self.scratch(ident), since=status["after"]))
        diff = folder.diff(first["base"], head)
        if len(diff) > REVIEW_LIMIT:
            raise ValueError("Review diff exceeds the evidence limit; split the task")
        directory = self.store.root / "review-packages" / "interactive"
        # Recovery Task 2: the interactive package carries the controller's own
        # check results with per-call applicability (this path had none), and
        # the shared writer adds the plain-text patch sibling beside it.
        package = {"folder": str(folder.path), "base": first["base"], "head": head,
            "approved_spec": approved,
            "task": source["stage"], "implementer_report": status.get("report"),
            "implementer_call": call_id,
            "execution_evidence": self.execution_evidence(
                folder, head, _group["calls"] if _group else self.reviewed_call_ids(source, first)),
            "execution_evidence_note": EXECUTION_EVIDENCE_NOTE,
            "ignore_changes": folder.ignore_changes(first["base"], head), "diff": diff}
        file = write_review_package(directory, ident, package)
        reviewer = effective_roles(self.cfg, project_root=folder.root)
        fallback = fallback_identity(self.cfg, reviewer, backend, "reviewer")
        ocr_switch = (backend == "ocr" and fallback and
                      worker_blocked_until(self.store, self.cfg, time.time(), runtime=backend))
        if backend == "ocr" and not ocr_switch and not runtime:
            # Task 8b: the evidence package is built exactly as for the Pi
            # reviewer, then reviewed by OCR synchronously — no Pi call.
            return self.ocr_review(folder, package, file, final=final,
                                    title=source["stage"]["title"])
        patch = file.with_suffix(".patch")
        selected = skills if skills is not None else list(source["integrations"]["skills"])
        stage = {"title": "Final cumulative review" if final else "Review " + source["stage"]["title"],
            "task": "Read evidence package: " + str(file)
                    + "; diff hunks in plain text: " + str(patch),
            "acceptance": "Review the exact base/head evidence range",
            "role": "final_review" if final else "task_review", "skills": selected}
        return {**self.start(source["folder"], stage, ["read", "grep", "find", "ls"],
                             grants=source["writable_paths"], since=head, mode="superpowers", review_head=head,
                             runtime=runtime, review_backend=backend, **({"_exact_review": True} if _group else {})),
                "evidence_package": str(file), "reviewed_base": first["base"], "reviewed_head": head}

    def ocr_review(self, folder, package, package_file, *, final=False, title=""):
        """Run and record one OCR review of an already-written evidence
        package (Task 8b): ``reviewers.run_review`` under the folder lock,
        then a review record under calls/ — the version-1 result itself as
        its report, never a Pi schema — so `worker show` and
        `interactive accept --review` read it like any review. No Pi reviewer
        call exists anywhere on this path."""
        folder = folder if isinstance(folder, Folder) else Folder(folder)
        from .plugins import plugin
        ocr = plugin("ocr", self.cfg, folder.root)
        if ocr is None:
            raise ValueError("ocr is disabled (plugins.ocr.enabled); "
                             "enable the ocr plugin or review with the default reviewer")
        package_file = Path(package_file)
        review_id = uuid.uuid4().hex[:12]
        call_dir = self.calls / review_id
        call_dir.mkdir(parents=True)
        lock = folder.lock(self.locks, review_id)
        try:
            record = ocr.reviewers.run_review(package, self.cfg, self.scratch(review_id),
                                          artifacts_dir=package_file.parent,
                                          ident=package_file.stem,
                                          reviewer=ocr_reviewer_identity(self.cfg, folder.root))
        finally:
            os.close(lock)
        result = record["result"]
        stage = {"title": ("Final cumulative review" if final else "Review " + title)
                 or "OCR review",
                 "task": "OCR review of the evidence package: " + str(package_file),
                 "acceptance": "Review the exact base/head evidence range",
                 "role": "final_review" if final else "task_review", "skills": []}
        spec = {"call_id": review_id, "folder": str(folder.path),
                "repository": str(folder.root), "cwd": str(folder.path), "stage": stage,
                "tools": [], "requires": [], "writable_paths": [],
                "model": result.get("model"), "job": None, "base": package["head"],
                "created_at": time.time(), "resume": None, "backend": "ocr",
                "review_backend": "ocr", "review_package": str(package_file),
                "plugins": ["ocr"],
                "ocr": {"status": record["status"], "artifacts": record["artifacts"]}}
        (call_dir / "call.json").write_text(json.dumps(spec, indent=2) + "\n",
                                             encoding="utf-8")
        self.write_status(call_dir, state="finished", created_at=spec["created_at"],
                          finished_at=time.time(), backend="ocr",
                          report=json.dumps(result), complete=result.get("complete"))
        self.store.event("ocr_review_finished", call_id=review_id, folder=spec["folder"],
                         complete=result.get("complete"),
                         quality_verdict=result.get("quality_verdict"),
                         findings=len(result.get("findings") or []))
        controller_event(self.store, "ocr_review_finished", subject=review_id,
                         payload={"call_id": review_id, "backend": "ocr",
                                  "complete": result.get("complete"),
                                  "quality_verdict": result.get("quality_verdict"),
                                  "reviewed_tree": result.get("reviewed_tree")})
        return {"status": record["status"], "backend": "ocr", "review_id": review_id,
                "evidence_package": str(package_file), "reviewed_base": package["base"],
                "reviewed_head": package["head"], "result": result,
                **({"failure": result["failure"]} if result.get("failure") else {})}

    def reviewed_tree(self, call_id):
        """The reviewed tree of one ended review call and its report, for
        acceptance tying (Task 8b): the OCR result's `reviewed_tree` for an
        OCR review, the Pi report's reviewed head's tree otherwise. A
        running call, a non-review call or a report that proves no complete
        review is refused — an incomplete OCR review can never tie an
        acceptance."""
        _, spec, status = self.read(call_id)
        role = spec.get("stage", {}).get("role", "implement")
        if status["state"] in ACTIVE or role not in REVIEW_ROLES:
            raise ValueError(f"Call {call_id} is not an ended review call")
        report = loads_lenient(status.get("report") or "")
        if not isinstance(report, dict):
            raise ValueError(f"Review call {call_id} recorded no readable report")
        if report.get("backend") == "ocr":
            if report.get("complete") is not True:
                raise ValueError(f"OCR review {call_id} is incomplete; its tree cannot tie "
                                 "an acceptance")
            tree = report.get("reviewed_tree")
        else:
            head = report.get("reviewed_head")
            if not isinstance(head, str) or not head:
                raise ValueError(f"Review call {call_id}'s report names no reviewed head")
            tree = Folder(spec["folder"]).tree(head)
        if not isinstance(tree, str) or not tree:
            raise ValueError(f"Review call {call_id} names no reviewed tree")
        return tree, report

    def execution_evidence(self, folder, head, call_ids):
        """Controller-run check evidence for a review package (recovery
        Task 2): one entry per readable call named, in the order given, with
        its actual results and provenance. Applicability is proven by tree
        equality with `head`, never inferred from the results themselves;
        unreadable call ids are skipped, never invented."""
        folder = folder if isinstance(folder, Folder) else Folder(folder)
        try:
            head_tree = folder.tree(head)
        except (RuntimeError, OSError, ValueError):
            head_tree = None
        entries = []
        for call_id in dict.fromkeys(call_ids or []):
            try:
                _, _, status = self.read(call_id)
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                continue
            entries.append(execution_evidence_entry(call_id, status, head_tree))
        return entries

    def reviewed_call_ids(self, source, first):
        """The implementation calls an interactive review range covers
        (recovery Task 2): every non-review call on the same folder from the
        base call's start through the reviewed call, oldest first — calls are
        serialized per repository, so that window is exactly the work in the
        reviewed diff. Reviewer calls, other folders and unreadable records
        are skipped; records without timestamps fall back to the reviewed
        call alone. Ordering is by created_at, never by the random UUID
        call-directory names; equal timestamps tie-break on call id, then
        directory name, so the order is deterministic."""
        began, ended = first.get("created_at"), source.get("created_at")
        if not (isinstance(began, (int, float)) and isinstance(ended, (int, float))):
            return [source["call_id"]] if source.get("call_id") else []
        ids = []
        for path in sorted(self.calls.glob("*/call.json")):
            try:
                spec = json.loads(path.read_text(encoding="utf-8"))
                created = spec.get("created_at")
            except (OSError, ValueError, AttributeError):
                continue
            if not isinstance(spec, dict) or not isinstance(created, (int, float)):
                continue
            if spec.get("folder") != source.get("folder"):
                continue
            stage = spec.get("stage")
            role = (spec.get("integrations") or {}).get("role") if isinstance(spec.get("integrations"), dict) \
                else (stage.get("role", "implement") if isinstance(stage, dict) else "implement")
            if role in REVIEW_ROLES:
                continue
            if began <= created <= ended:
                ids.append((created, spec.get("call_id") or path.parent.name, path.parent.name))
        return [call_id for _, call_id, _ in sorted(ids)]

    def call_runtime(self, call_id):
        """The runtime a call ran on; calls from before stage B2 ran on Pi."""
        try:
            _, spec, _ = self.read(call_id)
        except (ValueError, OSError, KeyError, json.JSONDecodeError):
            return "pi"
        return spec.get("worker_runtime", "pi")

    def session_dir(self, call_id):
        return get_runtime(self.call_runtime(call_id)).session_dir(self.scratch(call_id))

    def recorded_session_id(self, call_id):
        """The session id jcode itself reported in its `start` event, recorded
        while the stream was still open — a partial or killed run keeps it
        too, so the session it already saved stays resumable (B1 §5)."""
        try:
            status = json.loads((self.calls / call_id / "status.json").read_text())
        except (OSError, ValueError):
            return None
        return status.get("session_id") if isinstance(status, dict) else None

    def session_recorder(self, call_dir):
        """The stream pump's callback: note the run's session id in the call's
        status the moment jcode reports it."""
        def record(sid):
            if safe_jcode_session_id(sid):
                self.write_status(call_dir, session_id=sid)
        return record

    def jcode_session_file(self, call_id, sid):
        """The validated `sessions/<sid>.json` of one jcode call, or None when
        that session was never saved; the adapter (runtimes/jcode.py) owns the
        symlink and escape checks before anything reads or copies the file."""
        return get_runtime("jcode").session_path(self.scratch(call_id), sid)

    def copy_jcode_session(self, spec, resume):
        """Carry one jcode conversation into this call's fresh isolated home;
        the adapter (runtimes/jcode.py) owns the validation and the copy."""
        return get_runtime("jcode").carry_session(self, spec, resume)

    def session_file(self, call_id):
        """The call's saved conversation, if it kept one: Pi's session log, or
        for a jcode call the exact session jcode named in its start event —
        `scratch JCODE_HOME/sessions/<sid>.json`, with the id validated and
        the resolved location held inside the call's sessions directory."""
        return get_runtime(self.call_runtime(call_id)).session_file(self, call_id,
                                                                   self.scratch(call_id))

    # -- the detached runner -----------------------------------------------

    def runtimes(self, folder=None):
        """Every harness runtime: job state, calls and (later) approvals. A worker
        may never write there, even when the folder is the harness repository.
        `folder` is the target repository's root, so one harness checkout
        working on another cannot write the other's runtime (AM-011): every
        existing `<repo>/.runtime` and `<repo>/*/.runtime` — the layout a
        harness profile uses, `config.json` beside `.runtime` — is protected
        too. The profiles' config.json is never read (untrusted repository
        content must not aim the denial at unrelated paths) and a `.runtime`
        that resolves outside the repository, through a symlink, is ignored."""
        roots = [self.store.root, *(path.resolve() for path in PACKAGE_ROOT.glob("*/.runtime"))]
        if folder is not None:
            repo = Path(folder).expanduser().resolve()
            for candidate in (repo / ".runtime", *repo.glob("*/.runtime")):
                real = candidate.resolve()
                if candidate.is_dir() and repo in real.parents:
                    roots.append(real)
        return list(dict.fromkeys(roots))

    @staticmethod
    def profile_name(report_only):
        """The profile file name of a call (the repair gets its own)."""
        return REPAIR_PROFILE_NAME if report_only else "sandbox.sb"

    def profile(self, spec, call_dir, *, report_only=False):
        """Write the call's sandbox profile and return its path. The same
        write boundary serves the worker and its stage checks: the folder, the
        call's scratch and the approved paths — only the scratch (plus a
        reviewer's memory store) for a review role. A report-only repair gets
        its own reduced profile file: the scratch and the runtime's mandatory
        session/memory roots only, never the repository or the implementation
        grants, with every existing protection reapplied. The runtime's own
        state roots and protections (Pi's agent dir, AM-013) come from its
        adapter."""
        folder = Folder(spec["folder"])
        scratch = self.scratch(spec["call_id"])
        integration = spec.get("integrations")
        hooks, files = folder.protected()
        roots = [folder.path, scratch, *spec["writable_paths"]]
        if integration:
            self.integrations.verify(integration)
            if integration["role"] in REVIEW_ROLES:
                roots = [scratch, *([Path(integration["memory_dir"])] if integration.get("memory_dir") else [])]
        protected_dirs, protected_files = [*hooks, *self.runtimes(folder.root)], list(files)
        roots, state_dirs, state_files = get_runtime(spec.get("worker_runtime", "pi")).state_roots(
            roots, folder.path, scratch, spec["writable_paths"], integration, report_only)
        protected_dirs, protected_files = [*protected_dirs, *state_dirs], [*protected_files, *state_files]
        profile = call_dir / self.profile_name(report_only)
        profile.write_text(seatbelt_profile(roots, protected_dirs, protected_files,
                                            reopened=[scratch], unreadable=host_private_paths()))
        return profile

    def command(self, spec, call_dir, session, *, report_only=False):
        """The sandboxed worker launch. A report-only repair intersects the
        original tools with the read-only baseline (plus the Pi memory tools a
        version-2 integration mandates) and records the reduced command without
        mutating the original call specification or its pinned bundle. The
        adapter owns the CLI's argv and its own launch checks; the profile is
        written only once they pass."""
        tools = self.repair_tools(spec) if report_only else spec["tools"]
        profile = call_dir / self.profile_name(report_only)
        cmd = get_runtime(spec.get("worker_runtime", "pi")).launch(
            self.providers, spec, tools, session, profile, report_only=report_only)
        self.profile(spec, call_dir, report_only=report_only)
        return cmd

    def run(self, call_id):
        call_dir, spec, _ = self.read(call_id)
        folder = Folder(spec["folder"])
        stopped = threading.Event()

        def stop(signum, frame):
            # execute() sees the flag within a second and stops Pi and its commands.
            stopped.set()

        signal.signal(signal.SIGTERM, stop)
        # A stop that arrived while this runner was still starting up is held
        # pending — start() spawns the runner with SIGTERM blocked, and the
        # mask is inherited across exec — so deliver it only now that the
        # handler exists: an unready runner is stopped, never lost (017).
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        self.write_status(call_dir, state="running", pid=os.getpid(), started_at=time.time())
        report, failure, checks, provenance = None, None, None, None
        try:
            report = self.execute(spec, call_dir, stopped)
            if self.has_stage_checks(spec, report):
                # The harness verifies the stage itself, inside the same write
                # boundary and before the after snapshot, so the checks' own
                # files count as the call's work. Recovery Task 2: the source
                # is snapshotted immediately before and after the batch, so
                # the recorded results carry the exact tree they ran against
                # — or a truthful lack of proof.
                before = self.check_source_snapshot(spec, "before")
                checks = self.run_checks(spec, call_dir, stopped)
                provenance = self.check_source_provenance(spec, before)
        except ProviderError as exc:
            failure = {"kind": "stopped", "message": "Stopped by the manager", "reset_at": None} \
                if stopped.is_set() else failure_of(exc)
            if exc.exhausted and not stopped.is_set():
                # The exhaustion belongs to the runtime's own account (the
                # codex worker drains the Codex account, never the zai one).
                failure["reset_at"] = record_exhaustion(
                    self.store, self.cfg,
                    worker_account(self.cfg, spec.get("worker_runtime")), exc, time.time())
        except IntegrationError as exc:
            failure = {"kind": "setup", "message": str(exc), "reset_at": None}
        except Exception as exc:
            failure = {"kind": "error", "message": f"{type(exc).__name__}: {exc}"[-2000:], "reset_at": None}
        self.finish(call_dir, spec, folder, report, failure, checks=checks,
                    check_provenance=provenance)

    @staticmethod
    def has_stage_checks(spec, report):
        """Whether this call runs its stage checks after the worker: the stage
        carries them, the role is not a reviewer and the worker reported its
        work complete as the literal boolean true — a truthy string or number
        in a legacy report is not completion (harness_issues/005). An
        incomplete worker leaves the checks to the manager."""
        if not spec.get("stage", {}).get("checks") or spec["stage"].get("role", "implement") in REVIEW_ROLES:
            return False
        try:
            return loads_lenient(report).get("complete") is True
        except (ValueError, AttributeError):
            return False

    def check_source_snapshot(self, spec, when):
        """A throwaway snapshot of the source taken immediately before or
        after the stage's check batch (recovery Task 2), so the recorded
        results can later be tied to the exact tree they ran against. The
        snapshot never moves the user's HEAD, branch or index, and one that
        cannot be taken leaves the batch's provenance unknown."""
        try:
            return Folder(spec["folder"]).snapshot(
                None, f"trypulacion {spec['call_id']} checks {when}", self.scratch(spec["call_id"]))
        except (RuntimeError, OSError, ValueError):
            return None

    def check_source_provenance(self, spec, before):
        """The provenance of a completed check batch (recovery Task 2): the
        snapshots immediately before and after it, the working directory it
        ran in, and whether the source survived it unchanged. ``tree`` — the
        only tree the results may prove — is populated when both snapshots
        exist and their trees match; a batch that changed the source, or one
        whose snapshots cannot be taken or compared, proves no tree."""
        after = self.check_source_snapshot(spec, "after")
        if not before or not after:
            return None
        try:
            first, second = Folder(spec["folder"]).tree(before), Folder(spec["folder"]).tree(after)
        except (RuntimeError, OSError, ValueError):
            return None
        unchanged = first == second
        return {"before": before, "after": after, "cwd": spec["cwd"],
                "source_unchanged": unchanged, "tree": first if unchanged else None}

    def run_checks(self, spec, call_dir, stopped):
        """Run the stage's check commands in the call's write boundary.

        Each command runs through the same sandbox profile as the worker, in
        its own process group, with the plain check environment (no integration
        environment, so no model keys or memory settings reach a check). The
        full output goes to checks.log; status keeps only a bounded tail. A
        stop request prevents launching the next command — before the first
        check and between checks as well — and kills a running command's whole
        process group; a timeout kills it too and is recorded as timed out.
        """
        results, log = [], call_dir / "checks.log"
        for command in spec["stage"]["checks"]:
            if stopped.is_set():
                # A stop that arrived before this check, or between checks,
                # must prevent its launch: killing a process after it started
                # cannot undo what it already did (harness_issues/006).
                raise ProviderError("Stopped by the manager")
            env = child_env({"TMPDIR": f"{self.scratch(spec['call_id'])}/", "AGENT_MANAGER_JOB": spec["call_id"],
                             "GIT_CEILING_DIRECTORIES": str(self.scratch_root)})
            began = time.monotonic()
            timed_out = False
            with log.open("ab") as handle:
                # Binary mode, so the offset below is a true byte position and
                # never a text-mode tell() cookie (harness_issues/010).
                handle.write(f"$ {command}\n".encode())
                handle.flush()
                offset = handle.tell()
                proc = subprocess.Popen(
                    [SANDBOX_EXEC, "-f", str(self.profile(spec, call_dir)), "/bin/sh", "-c", command],
                    cwd=spec["cwd"], stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                    start_new_session=True, env=env)
                while proc.poll() is None and not stopped.is_set():
                    elapsed = time.monotonic() - began
                    if elapsed >= self.cfg.check_timeout_seconds:
                        timed_out = True
                        break
                    time.sleep(min(1.0, self.cfg.check_timeout_seconds - elapsed))
                stop_worker(proc)
                if stopped.is_set():
                    raise ProviderError("Stopped by the manager")
                # Only the bounded end of the segment is read back, however
                # long it is (harness_issues/009); the log keeps it all.
                output = read_check_output(log, offset)
                seconds = round(time.monotonic() - began, 2)
                verdict = f"[timeout, {seconds}s]" if timed_out else f"[exit {proc.returncode}, {seconds}s]"
                handle.write((("" if not output or output.endswith("\n") else "\n") + verdict + "\n").encode())
            results.append({"command": command, "exit_code": None if timed_out else proc.returncode,
                            "passed": not timed_out and proc.returncode == 0, "timed_out": timed_out,
                            "seconds": seconds, "tail": check_tail(output)})
        return results

    def execute(self, spec, call_dir, stopped):
        """Run the stage. The conversation is kept in the call's scratch, so after a
        transient failure (Pi's own quick retries exhausted, typically a dropped
        connection) the call waits and continues it, up to worker_resume_delays."""
        if stopped.is_set():
            raise ProviderError("Stopped by the manager")
        adapter = get_runtime(spec.get("worker_runtime", "pi"))
        resume = spec.get("resume")
        if resume:
            note = f" Your manager says: {resume['note']}" if resume["note"] else ""
            prompt = WORKER_RESUME.format(ended=resume["ended"], note=note)
        else:
            instructions = FOLDER_WORKER
            if spec.get("integrations", {}).get("role") in REVIEW_ROLES:
                instructions = ("You are an independent reviewer in a read-only exported source snapshot. "
                    "Use only granted tools. " + adapter.reviewer_writable_note +
                    "Do not spawn agents. Return the required JSON report.\n")
            prompt = (instructions + "\nASSIGNMENT DATA:\n" + json.dumps(
                {"stage": spec["stage"], "granted_tools": spec["tools"], "folder": spec["folder"],
                 "working_directory": spec["cwd"], "writable_paths": spec["writable_paths"]}, ensure_ascii=False)
                + ("" if spec.get("integrations") else "\n\n" + worker_report_contract(load_report_template())))
        # The adapter's resume answer: Pi's --fork/--session-dir arguments,
        # or jcode's carried session id (B3 copies exactly the resumed session
        # into this call's fresh home and passes only the id), or None for a
        # fresh conversation.
        session = adapter.resume(self, spec, self.scratch(spec["call_id"]), resume)
        if spec.get("integrations"):
            integration = spec["integrations"]
            prompt = (role_instruction(integration["role"]) + prompt +
                      "\nCurrent assignment: " + json.dumps(spec["stage"], ensure_ascii=False) +
                      "\nRead and follow each assigned skill before acting:\n" + json.dumps(integration["skill_paths"]) +
                      "\nEffective granted_tools: " + json.dumps(spec["tools"]) +
                      "\nReturn exactly one JSON object matching this role report schema:\n" +
                      json.dumps(role_report_schema(integration["role"])))
            # The adapter's role-prompt note names the runtime's real model
            # and tool surface (empty for Pi, which speaks the harness's own
            # tool names) and, for a runtime that loads no extensions of its
            # own, delivers its governance baseline in the prompt.
            prompt += adapter.worker_prompt(spec)
        if spec["stage"].get("checks"):
            prompt += ("\nAfter you finish, the harness runs these checks itself; run them before you report: "
                       + json.dumps(spec["stage"]["checks"]))
        (call_dir / "prompt.txt").write_text(prompt)
        deadline = time.monotonic() + self.cfg.call_timeout_seconds
        delays, retries = list(self.cfg.worker_resume_delays), []
        while True:
            try:
                return self.attempt(spec, call_dir, prompt, session, stopped, deadline)
            except RoleReportError as exc:
                # The one report-only repair (recovery Task 1). Anything but a
                # version-2 integrated call, and any precondition that does not
                # hold, re-raises: no other remedial launch ever happens here.
                return self.repair_report(spec, call_dir, stopped, deadline, exc)
            except ProviderError as exc:
                if stopped.is_set() or not exc.transient or not delays \
                        or time.monotonic() + delays[0] >= deadline:
                    raise
                delay = delays.pop(0)
                retries.append({"at": time.time(), "delay": delay, "error": str(exc)[-300:]})
                self.write_status(call_dir, retries=retries, retry_at=time.time() + delay)
                self.store.event("worker_call_retrying", call_id=spec["call_id"], attempt=len(retries),
                                 delay=delay, error=str(exc)[-300:])
                if stopped.wait(delay):
                    raise ProviderError("Stopped by the manager") from exc
                self.write_status(call_dir, retry_at=None)
                saved = self.session_file(spec["call_id"])
                if saved:
                    # Continue the conversation; without one saved yet, start it over.
                    prompt = WORKER_RETRY.format(error=str(exc).strip()[:200])
                    session = adapter.continue_session(saved)

    def jcode_env(self, spec, base):
        """The scrubbed, isolated jcode launch environment (B1 switches) for
        one attempt; the adapter (runtimes/jcode.py) owns it. Reading the key
        can only fail if the file changed after the pre-flight check; that is
        a setup failure, not a model error."""
        return get_runtime("jcode").launch_env(spec, self.scratch(spec["call_id"]), base)

    def repair_report(self, spec, call_dir, stopped, deadline, error):
        """The call's single report-only repair (recovery Task 1): resume the
        kept conversation once, with the validation error and the authoritative
        schema, asking only for serialization/schema correction of the report
        the worker already produced.

        The original call id, deadline, model, effort, role and pinned
        integrations stay; the repair keeps only the read-only tool baseline
        and a write boundary of the call's scratch plus the mandatory Pi
        session/memory roots — never the repository or the implementation
        grants. The started marker is durable in the call's status before the
        repair process launches, so a lost controller cannot reset the budget,
        and the source tree is snapshotted before and after: any difference
        blocks acceptance and preserves the work. One process launch, no fresh
        transient-retry budget, code-fix round or supervisor consultation;
        quota, stop and setup failures pass through with their own kinds.
        """
        integration = spec.get("integrations")
        if not integration or integration.get("version") != 2:
            raise error  # legacy and version-1 calls keep the strict failure
        try:
            status = json.loads((call_dir / "status.json").read_text())
        except (OSError, ValueError):
            status = {}
        if self.report_repair_marker(status) is not None:
            raise RoleReportError(
                f"report repair already attempted for this conversation; the corrected report "
                f"cannot be validated: {error}") from error
        if stopped.is_set():
            raise ProviderError("Stopped by the manager") from error
        if time.monotonic() >= deadline:
            raise RoleReportError(
                f"report repair refused: the call's original deadline expired before the "
                f"repair could start: {error}") from error
        try:
            session = self.session_file(spec["call_id"])
        except ValueError as exc:
            raise RoleReportError(f"report repair refused: the kept conversation is unusable: "
                                  f"{exc}") from error
        if session is None:
            raise RoleReportError("report repair refused: the call kept no conversation to "
                                  "repair, and starting a new one is not allowed") from error
        folder = Folder(spec["folder"])
        scratch = self.scratch(spec["call_id"])
        required = [("session", scratch)]
        if integration.get("memory_dir"):
            required.append(("memory store", Path(integration["memory_dir"])))
        for name, root in required:
            if self._roots_overlap(root, folder.root):
                raise RoleReportError(f"report repair refused: the required {name} write root "
                                      f"{root} overlaps the source {folder.root}, so the "
                                      f"read-only boundary cannot be enforced") from error
        # A launch whose empty tool selection would fall back to the profile's
        # full tool set (wider than the call's) has no read-only baseline to
        # repair with: refuse instead. jcode's empty selection is meaningful
        # (--disable-base-tools), so it repairs tool-less.
        if not get_runtime(spec.get("worker_runtime", "pi")).supports["empty_tool_selection"] \
                and not self.repair_tools(spec):
            raise RoleReportError("report repair refused: the call's tools leave no read-only "
                                  "baseline to repair with") from error
        repair_session = get_runtime(spec.get("worker_runtime", "pi")).continue_session(session)
        prompt = (REPORT_REPAIR.format(error=" ".join(str(error).split())[:2000],
                                       schema=json.dumps(role_report_schema(integration["role"]))))
        (call_dir / REPAIR_PROMPT_NAME).write_text(prompt)
        try:
            before_tree = folder.tree(folder.snapshot(
                None, f"trypulacion {spec['call_id']} report repair before", scratch))
        except (RuntimeError, OSError) as exc:
            raise RoleReportError(f"report repair refused: the source could not be snapshotted "
                                  f"before the repair: {exc}") from error
        # The durable started marker: recorded before the process exists, so a
        # controller loss leaves an attempted-and-unfinished repair that only
        # the manager may resolve.
        marker = {"attempted": True, "succeeded": False,
                  "validation_error": " ".join(str(error).split())[:2000],
                  "session": str(session), "before_tree": before_tree, "after_tree": None}
        self.write_status(call_dir, report_repair=marker)
        self.store.event("worker_report_repair_started", call_id=spec["call_id"],
                         session=str(session), validation_error=marker["validation_error"])
        failure = None
        try:
            answer = self.attempt(spec, call_dir, prompt, repair_session, stopped, deadline,
                                  report_only=True)
        except BaseException as exc:  # the tree comparison below still runs
            failure = exc
        try:
            after_tree = folder.tree(folder.snapshot(
                None, f"trypulacion {spec['call_id']} report repair after", scratch))
        except (RuntimeError, OSError):
            after_tree = None  # unprovable is not unchanged: block acceptance
        self.write_status(call_dir, report_repair={**marker, "after_tree": after_tree,
                                                   "succeeded": failure is None and after_tree == before_tree})
        self.store.event("worker_report_repair_finished", call_id=spec["call_id"],
                         succeeded=failure is None and after_tree == before_tree)
        if failure is not None:
            if isinstance(failure, RoleReportError):
                raise RoleReportError(f"report repair failed: the corrected report is still "
                                      f"invalid: {failure}") from failure
            raise failure
        if after_tree != before_tree:
            raise RoleReportError(f"report repair failed: the repair changed the source tree "
                                  f"({before_tree} -> {after_tree}); the report is not accepted "
                                  f"and the work is preserved")
        return answer

    def attempt(self, spec, call_dir, prompt, session, stopped, deadline, *, report_only=False):
        """One worker run of the call; its output is appended to the call's logs."""
        runtime = spec.get("worker_runtime", "pi")
        adapter = get_runtime(runtime)
        cmd = adapter.prompt_argv(self.command(spec, call_dir, session, report_only=report_only), prompt)
        self.write_status(call_dir, **({"repair_command": cmd} if report_only else {"command": cmd}))
        env = child_env({"TMPDIR": f"{self.scratch(spec['call_id'])}/", "AGENT_MANAGER_JOB": spec["call_id"],
                         "GIT_CEILING_DIRECTORIES": str(self.scratch_root)})
        # The adapter's own launch environment (jcode's isolated home and B1
        # switches; none for Pi).
        env = adapter.launch_env(spec, self.scratch(spec["call_id"]), env)
        if spec.get("integrations"):
            env.update(spec["integrations"]["environment"])
            env["AGENT_MANAGER_ROLE"] = spec["integrations"]["role"]
            env["JITI_FS_CACHE"] = "false"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            if spec.get("graph"):
                # The graph_query leaf reads these at load; the binding and the
                # working root are controller-chosen, never model input.
                env["AGENT_MANAGER_GRAPH_BINDING"] = spec["graph"]["binding"]
                if spec["integrations"]["role"] not in REVIEW_ROLES:
                    env["AGENT_MANAGER_GRAPH_WORKING_ROOT"] = spec["folder"]
            # The output-filter leaf's environment travels with its flags
            # through the ONE shared helper (Stage 5 Task 6a): the manifest
            # pins helper/interpreter/binary, the launcher contributes this
            # call's scratch — the leaf writes its artifacts and keeps RTK's
            # state there, and stays fail-closed without these variables.
            # Item 6c: the helper is core contract, so a recorded manifest
            # keeps launching with its filter exactly as recorded even while
            # the rtk plugin is disabled (a resumed or repaired call keeps
            # its recorded behaviour) and no launch path imports the plugin.
            env.update(worker_launch_env(spec["integrations"], self.scratch(spec["call_id"])))
        # AM-001 prevention: the git accident guard comes first on the child's
        # PATH, before Pi and its shells resolve `git` themselves. The call's
        # scratch is a writable, reopened profile root, and install_git_guard
        # resolves the real git while the controller's PATH is still in effect.
        guard_bin = install_git_guard(self.scratch(spec["call_id"]))
        env["PATH"] = os.pathsep.join([str(guard_bin), env.get("PATH") or os.defpath])
        timed_out = False
        logs = [call_dir / "stdout.log", call_dir / "stderr.log"]
        offsets = [path.stat().st_size if path.exists() else 0 for path in logs]
        with logs[0].open("a") as out, logs[1].open("a") as err:
            # The adapter spawns the process (its stdin shape differs per CLI),
            # pumps the event stream (Pi re-sends the whole message on every
            # token, so only final events are kept; jcode's ndjson is kept
            # verbatim with its session id recorded from the start event) and
            # delivers the prompt (stdin write or positional argv, above).
            self.proc = adapter.start(cmd, spec["cwd"], err, env)
            self.write_status(call_dir, worker_pid=self.proc.pid)
            pump = adapter.read(self.proc, out, call_dir / "activity.json",
                                self.session_recorder(call_dir))
            adapter.send_prompt(self.proc, prompt)
            # A stop request ends the wait even when Pi ignores the signal.
            while self.proc.poll() is None and not stopped.is_set():
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            stop_worker(self.proc)
            pump.join(timeout=30)
            self.proc.stdout.close()
        raw, errors = (read_from(path, offset) for path, offset in zip(logs, offsets))
        if stopped.is_set():
            raise ProviderError("Stopped by the manager")
        if timed_out:
            raise ProviderError(f"Worker timed out after {self.cfg.call_timeout_seconds}s", transient=True)
        if spec.get("integrations", {}).get("version", 2) == 1:
            if "AGENT_MANAGER_SETUP_ERROR" in errors:
                raise IntegrationError("Required pi-memory failed initialization or never reported readiness")
        answer = adapter.answer(raw, errors, self.proc.returncode, spec["model"],
                                timezone=self.cfg.timezone)
        if spec.get("integrations"):
            if spec["integrations"].get("version", 1) == 1 and "AGENT_MANAGER_MEMORY_READY" not in errors:
                raise IntegrationError("Required pi-memory never reported readiness")
            # The extracted answer is evidence before it is judged: both the
            # original and the repair response are kept per attempt, and
            # response.txt stays the successfully validated report only.
            (call_dir / ("report-attempt-1.txt" if report_only else "report-attempt-0.txt")) \
                .write_text(answer)
            validate_role_report(answer, spec["integrations"]["role"])
        # A completed call proves the worker account is usable again — the
        # call runtime's own account, which for the codex worker is never the
        # zai primary.
        self.providers.record_worker_quota(
            source=f"{runtime}_folder_worker", provider=worker_account(self.cfg, runtime))
        (call_dir / "response.txt").write_text(answer)
        return answer

    def finish(self, call_dir, spec, folder, report, failure, state=None, checks=None,
               check_provenance=None):
        # Partial work is always preserved, whatever happened to the call.
        after, changed, ignore_changes, outside_touches = None, "", None, None
        try:
            after = folder.snapshot(f"{REF_PREFIX}/{spec['call_id']}/after",
                                    f"trypulacion {spec['call_id']} after", self.scratch(spec["call_id"]),
                                    since=spec["base"])
            changed = folder.diff(spec["base"], after, stat=True)
            if "touches" in spec["stage"]:
                paths = git_paths(folder.root, "diff", "--name-only", "--no-renames", "-z", spec["base"], after)
                outside_touches = sorted(path for path in paths if not any(
                    fnmatch.fnmatchcase(path, pattern) for pattern in spec["stage"]["touches"]))
            found = folder.ignore_changes(spec["base"], after)
            ignore_changes = found if any(entry["count"] for entry in found.values()) else None
        except (RuntimeError, OSError) as exc:
            failure = failure or {"kind": "error", "message": f"Snapshot failed: {exc}", "reset_at": None}
        try:
            complete = loads_lenient(report).get("complete") if report else None
        except (ValueError, AttributeError):
            complete = None
        state = state or ("finished" if not failure else "stopped" if failure["kind"] == "stopped" else "failed")
        try:
            session = self.session_file(spec["call_id"])
        except ValueError as exc:
            # A tampered session location must not lose the call's result.
            session = None
            failure = failure or {"kind": "error", "message": f"Session unusable: {exc}", "reset_at": None}
        # The harness's own check results, when it ran them; None means it did
        # not (no checks, an incomplete worker, or a stop before they finished).
        # check_provenance (recovery Task 2) is the snapshot pair around the
        # batch that produced them; None means the batch's tree is unknown,
        # which no later reader may turn into success.
        checks_passed = all(item["passed"] for item in checks) if checks is not None else None
        # Token usage the runtime's stream pump kept in the activity record
        # (item 4a-1: the Codex worker's turn.completed usage) becomes part of
        # the durable call status, whichever runtime reported it.
        try:
            usage = json.loads((call_dir / "activity.json").read_text()).get("usage")
        except (OSError, ValueError, AttributeError):
            usage = None
        status = self.write_status(call_dir, state=state, report=report, complete=complete, failure=failure,
                                   after=after, changed=changed, ignore_changes=ignore_changes,
                                   **({"outside_touches": outside_touches} if outside_touches is not None else {}),
                                   harness_checks=checks, checks_passed=checks_passed,
                                   check_provenance=check_provenance,
                                   **({"usage": usage} if isinstance(usage, dict) else {}),
                                   session=str(session) if session else None, retry_at=None,
                                   finished_at=time.time())
        self.store.event("worker_call_finished", call_id=spec["call_id"], state=state, complete=complete,
                         failure=failure, after=after, checks_passed=checks_passed)
        # 2a: the enrolled session's durable record of the call's end — and,
        # for a reviewer call, the review's verdicts. The full report stays in
        # the call's status.json, referenced by artifact_ref, never copied.
        controller_event(self.store, "worker_call_finished", subject=spec["call_id"],
                         job_id=spec.get("job"),
                         payload={"call_id": spec["call_id"], "state": state,
                                  "complete": complete, "checks_passed": checks_passed,
                                  "after": after})
        if spec["stage"].get("role") in REVIEW_ROLES:
            verdicts = {}
            try:
                report_record = loads_lenient(report) or {}
                verdicts = {"spec_verdict": report_record.get("spec_verdict"),
                            "quality_verdict": report_record.get("quality_verdict"),
                            "findings": len(report_record.get("findings") or [])}
            except (ValueError, TypeError, AttributeError):
                verdicts = {}
            controller_event(self.store, "review_finished", subject=spec["call_id"],
                             job_id=spec.get("job"),
                             artifact_ref=str(call_dir / "status.json"),
                             payload={"call_id": spec["call_id"],
                                      "role": spec["stage"].get("role"),
                                      "checks_passed": checks_passed, **verdicts})
        return status

    # -- observing and controlling calls -----------------------------------

    @staticmethod
    def alive(pid, call_id):
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        except OSError:
            # A controller inside a sandbox may not run ps at all (AM-010);
            # the signal probe above already proved the process exists.
            return True
        return call_id in command

    def status(self, call_id):
        call_dir, spec, status = self.read(call_id)
        if status["state"] in ACTIVE:
            pid = status.get("pid") or status.get("runner_pid")
            young = time.time() - status.get("created_at", 0) < 30
            if not self.alive(pid, call_id) and not (pid is None and young):
                _, _, status = self.read(call_id)  # the runner may have just finished
                if status["state"] in ACTIVE:
                    status = self.finish(call_dir, spec, Folder(spec["folder"]), None,
                                         {"kind": "lost", "reset_at": None,
                                          "message": "The worker runner exited without recording a result"},
                                         state="lost")
        if status["state"] in ACTIVE:
            status["activity"] = self.activity(call_dir)
        return {"call_id": call_id, "title": spec["stage"]["title"], "folder": spec["folder"],
                "base": spec.get("base"), "role": spec["stage"].get("role", "implement"),
                "runtime": spec.get("worker_runtime", "pi"),
                "tools": spec.get("tools", []), "skills": spec.get("integrations", {}).get("skills", []), **status}

    def wait(self, call_id, timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            status = self.status(call_id)
            if status["state"] not in ACTIVE or time.monotonic() >= deadline:
                return status
            time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))

    def stop(self, call_id):
        status = self.status(call_id)
        if status["state"] not in ACTIVE:
            return {"call_id": call_id, "state": status["state"], "signalled": False}
        pid = status.get("pid") or status.get("runner_pid")
        os.kill(pid, signal.SIGTERM)
        self.store.event("worker_call_stop_requested", call_id=call_id)
        return {"call_id": call_id, "state": status["state"], "signalled": True}

    def list(self, folder=None):
        """Calls in the repository holding `folder`, or every call; newest first."""
        repository = str(Folder(folder).root) if folder else None
        rows = []
        for path in self.calls.glob("*/call.json"):
            call_id = path.parent.name
            spec = json.loads(path.read_text())
            if repository and spec.get("repository", spec["folder"]) != repository:
                continue
            status = self.status(call_id)
            rows.append({"call_id": call_id, "state": status["state"], "complete": status.get("complete"),
                         "title": spec["stage"]["title"], "folder": spec["folder"],
                         "role": spec["stage"].get("role", "implement"), "tools": spec.get("tools", []),
                         "skills": spec.get("integrations", {}).get("skills", []),
                         "created_at": spec["created_at"],
                         **({"resumed_from": spec["resume"]["from"]} if spec.get("resume") else {})})
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def since(self, call_id, stat=False):
        """What changed in the folder after a call ended: the manager's own edits,
        or anyone else's, against the call's after snapshot."""
        status = self.status(call_id)
        _, spec, _ = self.read(call_id)
        if status["state"] in ACTIVE or not status.get("after"):
            raise ValueError(f"Call {call_id} has no after snapshot yet ({status['state']})")
        folder = Folder(spec["folder"])
        now = folder.snapshot(None, f"trypulacion {call_id} now", self.scratch(call_id), since=status["after"])
        found = folder.ignore_changes(status["after"], now)
        changes = found if any(entry["count"] for entry in found.values()) else None
        return "\n".join([f"changes since call {call_id} ended (after {status['after'][:12]} -> now):",
                          folder.diff(status["after"], now, stat=stat) or "(no changes)",
                          *describe_ignore_changes(changes)])

    def prune(self, folder=None, older_than_days=7.0, dry_run=False):
        """Delete the snapshot refs of old calls. Only refs/agent-manager/ is
        touched; the runtime keeps every call directory."""
        folder = Folder(folder or Path.cwd())
        now, cutoff = time.time(), older_than_days * 86400
        groups = {}
        for line in run_git(folder.root, "for-each-ref", "--format=%(refname) %(committerdate:unix)",
                            REF_PREFIX).splitlines():
            refname, _, stamp = line.rpartition(" ")
            call_id = refname[len(REF_PREFIX) + 1:].partition("/")[0]
            if call_id == "groups":
                continue
            groups.setdefault(call_id, []).append((refname, int(stamp)))
        pruned, kept, refs_deleted = [], [], 0
        for call_id, refs in sorted(groups.items()):
            spec_path = self.calls / call_id / "call.json"
            if spec_path.exists():
                age = json.loads(spec_path.read_text())["created_at"]
                running = self.status(call_id)["state"] in ACTIVE
            else:
                age = max(stamp for _, stamp in refs)
                running = False
            if running or now - age < cutoff:
                kept.append(call_id)
                continue
            pruned.append(call_id)
            if not dry_run:
                for refname, _ in refs:
                    run_git(folder.root, "update-ref", "-d", refname)
                    refs_deleted += 1
        return {"repository": str(folder.root), "dry_run": dry_run, "pruned": pruned,
                "kept": kept, "refs_deleted": refs_deleted}

    # -- item 3: intermediate products and their safe removal -----------------

    #: How many pre-cleanup numbers one cleanup may try: every retry means
    #: another cleanup raced this one for the same ref name.
    MAX_PRE_CLEANUP_RACES = 100

    def _pre_cleanup_ref(self, folder, ident, scratch):
        """Create the next free `refs/agent-manager/<id>/pre-cleanup-N` ref.

        The number is picked from the refs that exist and the ref is then
        created create-only (update-ref with the all-zero old value), so a
        cleanup that loses a race for the same name fails instead of moving
        the winner's restore ref — it takes the next number instead."""
        stem = f"{REF_PREFIX}/{ident}/pre-cleanup"
        taken = set(run_git(folder.root, "for-each-ref", "--format=%(refname)",
                            f"{REF_PREFIX}/{ident}/").split())
        number = 1
        while f"{stem}-{number}" in taken:
            number += 1
        attempts = 0
        while True:
            candidate, attempts = f"{stem}-{number}", attempts + 1
            try:
                folder.snapshot(candidate, f"trypulacion {ident} pre-cleanup {number}",
                                scratch, create_only=True)
                return candidate
            except RuntimeError as exc:
                if "already exists" not in str(exc) or attempts >= self.MAX_PRE_CLEANUP_RACES:
                    raise
                number += 1  # a concurrent cleanup won this name; never move it

    def _cleanup_unit(self, ident, loops):
        """The calls one cleanup ID names: a worker call, a fix loop (all its
        implementer and review calls) or a headless job (its current stage's
        calls plus every archived stage's). An ID naming none of the three is
        an error naming all three kinds."""
        if CALL_ID_RE.fullmatch(ident) and (self.calls / ident / "call.json").exists():
            return [ident]
        if loops.is_loop(ident):
            record = loops.load(ident)
            named = [record.get("first_call"), record.get("current_call")]
            for entry in record.get("rounds") or []:
                if isinstance(entry, dict):
                    named += [entry.get("implementer_call"), entry.get("review_call")]
            return list(dict.fromkeys(call for call in named if isinstance(call, str) and call))
        try:
            job = self.store.get(ident)
        except ValueError:
            job = None
        if job is not None:
            named = [*(job.get("worker_calls") or []), *(job.get("review_calls") or [])]
            for path in sorted((self.store.root / "stages" / ident).glob("*.json")):
                try:
                    archive = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                named += [*(archive.get("worker_calls") or []), *(archive.get("review_calls") or [])]
            return list(dict.fromkeys(call for call in named if isinstance(call, str) and call))
        raise ValueError(f"Unknown worker call, loop or job {ident}")

    def _cleanup_holders(self, folder_path, loops):
        """Every still-running call or loop in one folder — the active state
        the worker side already tracks (status() retires a call whose runner
        died; a loop whose driver is gone reads lost)."""
        holders = []
        for path in sorted(self.calls.glob("*/call.json")):
            try:
                spec = json.loads(path.read_text(encoding="utf-8"))
                if not spec.get("folder") or Path(str(spec["folder"])).resolve() != folder_path:
                    continue
                if self.status(path.parent.name)["state"] in ACTIVE:
                    holders.append(f"call {path.parent.name}")
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                continue
        for path in sorted(loops.root.glob("*/loop.json")):
            try:
                if loops.status(path.parent.name)["state"] != "running":
                    continue
                record = loops.load(path.parent.name)
                if record.get("folder") and Path(str(record["folder"])).resolve() == folder_path:
                    holders.append(f"loop {path.parent.name}")
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                continue
        return holders

    def cleanup(self, ids, dry_run=False, loops=None):
        """`cleanup ID...`: remove exactly the intermediate products the given
        calls declared, and those calls' scratch directories (item 3).

        Each ID names a worker call, a fix loop or a headless job and expands
        to all its calls; every ID must belong to the same folder, and any
        still-running call or loop in that folder refuses the cleanup.
        Candidates are the files the calls created — absent from the earliest
        base snapshot among them, present now — that one of their reports
        declares `intermediate`. Never candidates, reported under `skipped`
        with their reason instead: files that predate that base, `.docs` and
        `.trypulacion/` (and the former `.agent-manager/`) content, anything outside the folder, and symlinks
        pointing outside it. Every file the calls created that no report
        declared is listed under `undeclared` for the manager to decide —
        deliverables included — and never deleted; a call that ended without
        a readable report simply declares nothing. Nothing is removed before
        one more snapshot under the next free
        `refs/agent-manager/<first id>/pre-cleanup-N` ref (a run with nothing
        to delete takes no snapshot at all) makes every deletion restorable
        with `git checkout <ref> -- PATH` until `worker prune` runs (the ref
        restores deleted repository files only); the ref is created create-
        only, so even a cleanup that loses a race for the same name never
        moves an earlier one — it takes the next number. `--dry-run` computes the
        same lists and changes nothing, creating no ref. Call directories
        under the runtime stay (they are the audit record); worktree removal
        comes with item 5. Scratch removal failures and symlinked scratch
        paths are reported under `skipped`, never fatal.
        """
        from .loops import FixLoops  # late: loops imports this module
        loops = loops if loops is not None else FixLoops(self)
        if not isinstance(ids, (list, tuple)) or not ids:
            raise ValueError("cleanup needs at least one call, loop or job id")
        calls, records, folder_path = [], {}, None
        for ident in ids:
            for call_id in self._cleanup_unit(ident, loops):
                if call_id in records:
                    continue
                try:
                    _, spec, status = self.read(call_id)
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    if not (self.calls / call_id / "call.json").exists():
                        raise  # an unknown or unreadable call record is a refusal
                    # start() crashed before the first status: the call
                    # declares nothing, exactly like a call without a report.
                    spec = json.loads((self.calls / call_id / "call.json").read_text(encoding="utf-8"))
                    status = {}
                call_folder = Path(str(spec["folder"])).resolve()
                if folder_path is None:
                    folder_path = call_folder
                elif call_folder != folder_path:
                    raise ValueError(f"cleanup ids must all belong to the same folder: "
                                     f"{call_id} works in {call_folder}, not {folder_path}")
                calls.append(call_id)
                records[call_id] = (spec, status)
        holders = self._cleanup_holders(folder_path, loops)
        if holders:
            raise ValueError(f"cleanup refused: {', '.join(holders)} is still running in {folder_path}")
        based = []
        for call_id, (spec, _) in records.items():
            base = spec.get("base")
            if not base:
                continue
            stamp = spec.get("created_at")
            if not isinstance(stamp, (int, float)):
                stamp = int(run_git(folder_path, "show", "-s", "--format=%ct", base))
            based.append((stamp, call_id, base))
        if not based:
            raise ValueError("none of these calls has a base snapshot to clean up from")
        base = min(based)[2]
        folder = Folder(folder_path)
        scope = ["--", folder.relative] if folder.relative != "." else []
        base_files = set(git_paths(folder.root, "ls-tree", "-r", "-z", "--name-only", base))
        now_files = {path for path in git_paths(folder.root, "ls-files", "-z", "--cached", "--others",
                                                "--exclude-standard", *scope) if folder.on_disk(path)}
        # .docs and the drafts folders never enter the candidate set: the guard
        # is on the bare directory names, not on the exclude files (a call
        # declared them, or git never excluded them — either way they are not
        # the calls' intermediates).
        def guarded(path):
            return any(part in PROTECTED_DIR_NAMES for part in PurePosixPath(path).parts)

        created = {path for path in now_files - base_files if not guarded(path)}
        declared = {}
        for call_id, (_, status) in records.items():
            report = status.get("report")
            if isinstance(report, str):  # a lost/stopped/failed call may have none at all
                try:
                    report = loads_lenient(report)
                except (ValueError, TypeError, AttributeError):
                    report = None  # an unparseable report declares nothing
            if not isinstance(report, dict):
                continue
            for entry in report.get("intermediate") or []:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    # Normalised, so "./build.log" is the same file as
                    # "build.log" — never skipped and undeclared at once.
                    declared.setdefault(PurePosixPath(entry["path"]).as_posix(), call_id)
        deleted, skipped = [], []
        for path in sorted(declared):
            reason = None
            full = folder.root / path
            try:
                resolved = full.resolve()
            except OSError:
                resolved = full
            inside = resolved == folder.path or folder.path in resolved.parents
            parts = PurePosixPath(path).parts
            if not path or PurePosixPath(path).is_absolute() or ".." in parts:
                reason = "outside the folder"
            elif not inside:
                reason = ("a symlink pointing outside the folder" if full.is_symlink()
                          else "resolves outside the folder")
            elif guarded(path):
                reason = ("inside " + " or ".join(PROTECTED_DIR_NAMES)
                          + " (never a cleanup candidate)")
            elif path in base_files:
                reason = "present before the calls began"
            elif path not in created:
                if full.is_dir():
                    reason = "a directory, not a file"
                elif folder.on_disk(path):
                    reason = "not visible to the snapshots (gitignored)"
                else:
                    reason = "not present on disk"
            if reason:
                skipped.append({"path": path, "reason": reason})
            else:
                deleted.append(path)
        undeclared = sorted(created - set(declared))
        # The pre-cleanup snapshot is the only copy of the deleted untracked
        # files, so no run may overwrite an earlier one: each run that has
        # something to delete creates the next free numbered ref — create-
        # only, under the repository lock, retrying when a concurrent run
        # won the same name — and a run with nothing to delete takes none.
        pre_ref = None
        if deleted and not dry_run:
            scratch = self.scratch_root / f"cleanup-{uuid.uuid4().hex[:12]}"
            lock = None
            try:
                # No call may start in this folder while the snapshot and the
                # deletions race; the holders check above already refused a
                # folder with anything running.
                try:
                    lock = folder.lock(self.locks, f"cleanup {ids[0]}")
                except FolderBusy as exc:
                    raise ValueError(f"cleanup refused: {exc}") from None
                pre_ref = self._pre_cleanup_ref(folder, ids[0], scratch)
                for path in list(deleted):
                    try:
                        (folder.root / path).unlink()
                    except OSError as exc:
                        deleted.remove(path)
                        skipped.append({"path": path, "reason": f"delete failed: {exc}"})
            finally:
                if lock is not None:
                    os.close(lock)
                shutil.rmtree(scratch, ignore_errors=True)
        # Scratch removal runs after the deletions and never aborts the
        # report: each directory is tried on its own, a symlinked path is
        # never followed, and a failure is reported under `skipped`.
        scratch_removed = []
        for call_id in calls:
            path = self.scratch(call_id)
            if not CALL_ID_RE.fullmatch(call_id) or self.scratch_root not in path.parents:
                continue  # only a call's own directory under the configured root
            if path.is_symlink():
                skipped.append({"path": str(path),
                                "reason": "a symlinked scratch path, never followed"})
                continue
            if dry_run:
                if path.is_dir():
                    scratch_removed.append(call_id)
                continue
            try:
                shutil.rmtree(path)
                scratch_removed.append(call_id)
            except FileNotFoundError:
                pass
            except OSError as exc:
                skipped.append({"path": str(path), "reason": f"scratch removal failed: {exc}"})
        return {"dry_run": dry_run, "folder": str(folder.path), "repository": str(folder.root),
                "calls": calls, "deleted": deleted, "undeclared": undeclared,
                "skipped": skipped, "scratch_removed": scratch_removed,
                "pre_cleanup_ref": pre_ref}

    def trace(self, call_dir, limit):
        """The last tool calls the worker made, one line each. Pi pairs
        tool_execution_start/end; jcode pairs tool_start/tool_done and
        reconstructs each call's input from its tool_input deltas (B1 §1: the
        deltas carry no id of their own, so they are held under the tool that
        started them); a Codex worker pairs item.started/item.completed
        (item 4a-1: command_execution and file_change items carry their
        command or path directly, and a rejected change is an ERROR line)."""
        starts, inputs, pending, lines = {}, {}, None, []
        path = call_dir / "stdout.log"
        events, _, _ = jsonl(path.read_text(errors="replace")) if path.exists() else ([], [], 0)
        for event in events:
            kind = event.get("type")
            if kind == "tool_execution_start":
                starts[event.get("toolCallId")] = event
            elif kind == "tool_execution_end":
                start = starts.pop(event.get("toolCallId"), {})
                content = (event.get("result") or {}).get("content") or []
                text = " ".join(block.get("text", "") for block in content if isinstance(block, dict))
                flag = "ERROR " if event.get("isError") else ""
                lines.append(f"- {event.get('toolName')}: {target_of(start.get('args') or {})} -> "
                             f"{flag}{' '.join(text.split())[:300]}")
            elif kind == "tool_start":
                ident = event.get("id")
                starts[ident] = {"id": ident, "toolName": event.get("name"), "target": ""}
                pending = ident
            elif kind == "tool_input":
                ident = event.get("id") or pending
                if ident in starts:
                    inputs[ident] = inputs.get(ident, "") + str(event.get("delta") or "")
                    starts[ident]["target"] = jcode_target(inputs[ident])
            elif kind == "tool_exec":
                # The arguments are complete once execution starts.
                pending = None
            elif kind == "tool_done":
                start = starts.pop(event.get("id"), None) or {"toolName": event.get("name"), "target": ""}
                inputs.pop(event.get("id"), None)
                pending = None
                text = str(event.get("output") or event.get("error") or "")
                flag = "ERROR " if event.get("error") else ""
                lines.append(f"- {start['toolName']}: {start['target']} -> "
                             f"{flag}{' '.join(text.split())[:300]}")
            elif kind == "item.started":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                ident = item.get("id")
                starts[ident] = {"id": ident, "toolName": item.get("type"),
                                 "target": target_of(item)}
            elif kind == "item.completed":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                start = starts.pop(item.get("id"), None) or {"toolName": item.get("type"),
                                                              "target": ""}
                text = str(item.get("aggregated_output") or item.get("text")
                           or item.get("detail") or "")
                failed = item.get("status") not in (None, "completed") \
                    or item.get("exit_code") not in (None, 0)
                flag = "ERROR " if failed else ""
                lines.append(f"- {start['toolName']}: {start['target']} -> "
                             f"{flag}{' '.join(text.split())[:300]}")
        # Tools the worker started and has not finished: the step a hung call
        # is stuck on.
        try:
            active = json.loads((call_dir / "status.json").read_text()).get("state") in ACTIVE
        except (OSError, ValueError):
            active = False
        running = {tool["id"]: tool for tool in (self.activity(call_dir) or {}).get("running", [])} if active else {}
        for ident, start in starts.items():
            elapsed = running.get(ident, {}).get("running_for")
            state = (f"running {duration(elapsed)}" if elapsed is not None else "running") if active else "unfinished"
            target = start.get("target") if "target" in start else target_of(start.get("args") or {})
            lines.append(f"- {start.get('toolName')}: {target} -> ({state})")
        return lines[-limit:]

    def activity(self, call_dir):
        """A running call's open tools and quiet time, from the runner's activity file."""
        try:
            data = json.loads((call_dir / "activity.json").read_text())
        except (OSError, ValueError):
            return None
        now = time.time()
        running = [{"id": tool["id"], "tool": tool["tool"], "target": tool["target"],
                    "running_for": round(now - tool["started_at"])} for tool in data.get("running", [])]
        result = {"running": running, "quiet_for": round(now - data.get("last_output_at", now))}
        # Token usage the runtime's stream pump kept (item 4a-1: the Codex
        # worker's turn.completed usage), whenever the runtime reports one.
        if isinstance(data.get("usage"), dict):
            result["usage"] = data["usage"]
        slowest = max(running, key=lambda tool: tool["running_for"], default=None)
        if slowest and slowest["running_for"] >= self.cfg.tool_attention_seconds:
            result["attention"] = (f"{slowest['tool']} has run for {duration(slowest['running_for'])}: "
                                   f"{slowest['target'][:120]}. If it is hung, stop the call.")
        return result

    @staticmethod
    def checks_digest(status, call_id=None):
        """Digest section 3 (Task 2): the harness's own check results, one line
        each — PASS/FAIL/TIMEOUT, the command, then its exit code or timeout
        and runtime; a failing check adds its bounded tail, indented. Nothing
        is printed when the harness ran no checks. Every line carries its
        source reference `[call <id>]` (Stage 5 Task 6b): a manager may index
        this digest through Context Mode, and a single-line snippet must
        still name the call it came from."""
        items = status.get("harness_checks")
        if not items:
            return []
        reference = f" [call {call_id}]" if call_id else ""
        lines = ["", "checks run by the harness:"]
        for item in items:
            verdict = "TIMEOUT" if item.get("timed_out") else ("PASS" if item.get("passed") else "FAIL")
            detail = (f"(timeout, {item.get('seconds')}s)" if item.get("timed_out")
                      else f"(exit {item.get('exit_code')}, {item.get('seconds')}s)")
            lines.append(f"{verdict} {item.get('command')} {detail}{reference}")
            if not item.get("passed") and item.get("tail"):
                lines += [f"    {line}{reference}" for line in str(item["tail"]).splitlines()]
        return lines

    @staticmethod
    def report_digest(status, call_id=None):
        """Digest sections 4 and 5 (Task 2): the worker's condensed report —
        status, summary, risks, questions and its own claimed checks, never
        the raw JSON — plus, for a review call, its verdicts, the reviewed
        range and one bounded line per finding. Every claim line carries its
        source reference `[call <id>]` (Stage 5 Task 6b) so an indexed
        snippet of one line still names its source; finding lines keep the
        file path they already carry."""
        reference = f" [call {call_id}]" if call_id else ""
        text = status.get("report")
        if not text:
            return ["", "worker report:", f"  (no report){reference}"]
        try:
            report = loads_lenient(text)
        except ValueError:
            report = None
        if not isinstance(report, dict):
            return ["", "worker report:",
                    f"  (not valid JSON; use --json for the raw text){reference}"]

        def one(value, limit=2000):
            return " ".join(str(value).split())[:limit]

        lines = ["", "worker report:"]
        if report.get("backend") == "ocr":
            return WorkerCalls.ocr_report_digest(report, call_id)
        if report.get("status") is not None:
            lines.append(f"  status: {one(report['status'], 200)}{reference}")
        for key in ("summary", "risks"):
            if report.get(key):
                lines.append(f"  {key}: {one(report[key])}{reference}")
        questions = report.get("questions") if isinstance(report.get("questions"), list) else []
        for question in questions:
            lines.append(f"  question: {one(question)}{reference}")
        claimed = report.get("checks") if isinstance(report.get("checks"), list) else []
        passed = sum(1 for item in claimed if isinstance(item, dict) and item.get("passed"))
        lines.append(f"  worker-claimed checks: {len(claimed)} ({passed} passed){reference}")
        if report.get("spec_verdict") is None and report.get("quality_verdict") is None:
            return lines
        findings = report.get("findings") if isinstance(report.get("findings"), list) else []
        lines += ["", f"review: spec: {report.get('spec_verdict')}, quality: {report.get('quality_verdict')}{reference}",
                  f"reviewed range: {report.get('reviewed_base')}..{report.get('reviewed_head')}{reference}",
                  "findings:" if findings else "findings: (none)"]
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            lines.append(WorkerCalls.finding_line(finding))
        return lines

    @staticmethod
    def ocr_finding_location(finding):
        """A finding's file:line location — `file`, `file:line` or
        `file:start-end` — the address an OCR finding always carries."""
        path = str(finding.get("file") or "")
        start, end = finding.get("line_start"), finding.get("line_end")
        if start is None:
            return path
        location = f"{path}:{start}"
        if end is not None and end != start:
            location += f"-{end}"
        return location

    @classmethod
    def ocr_report_digest(cls, report, call_id=None):
        """The digest of a version-1 OCR review result (Task 8b) — its own
        schema, never a Pi report: backend and model, the reviewed range and
        tree, completeness and coverage with the failure's kind when held,
        the quality verdict, findings with file:line, and the standing note
        that specification acceptance is the manager's, never OCR's."""
        reference = f" [call {call_id}]" if call_id else ""

        def one(value, limit=300):
            return " ".join(str(value).split())[:limit]

        coverage = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}
        failure = report.get("failure") if isinstance(report.get("failure"), dict) else None
        complete = report.get("complete") is True
        # A held result whose failure is missing or not a dict (never minted
        # by normalize_ocr_result, but a hand-edited or older record may
        # carry one) renders as held without one, never crashes the digest.
        held = (f"no (failure: {failure.get('kind')}: {one(failure.get('message'))})"
                if failure else "no (failure: unrecorded)")
        lines = ["", f"review: backend: ocr{reference}",
                 f"  model: {report.get('model')}{reference}",
                 f"  reviewed range: {report.get('reviewed_base')}.."
                 f"{report.get('reviewed_head')}{reference}",
                 f"  reviewed tree: {report.get('reviewed_tree')}{reference}",
                 "  complete: " + ("yes" if complete else held) + reference,
                 "  coverage: " + ("complete" if coverage.get("complete") else "incomplete")
                 + (f" ({coverage.get('source')})" if coverage.get("source") else ""),
                 f"  quality: {report.get('quality_verdict')}{reference}",
                 "  specification acceptance: manager (an OCR review never decides it)"]
        findings = report.get("findings") if isinstance(report.get("findings"), list) else []
        lines.append("findings:" if findings else "findings: (none)")
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            rendered = cls.finding_line({**finding, "file": cls.ocr_finding_location(finding)})
            if finding.get("outside_changed_files"):
                rendered += "  [file outside the changed set]"
            lines.append(rendered)
        return lines

    @staticmethod
    def finding_line(finding, limit=300):
        """One bounded digest line for a review finding. The recommendation is
        the actionable half, so the cap is budgeted across the parts instead
        of slicing the joined line: the head (a long file path included) is
        capped first, the recommendation keeps up to half the remaining room
        and the evidence the rest, so the ` -> ` marker and a non-empty
        recommendation always survive (harness_issues/013)."""
        head = " ".join(f"[{finding.get('severity')}] {finding.get('file')}:".split())[:limit // 2]
        evidence = " ".join(str(finding.get("evidence") or "").split())
        recommendation = " ".join(str(finding.get("recommendation") or "").split())
        room = limit - 3 - len(head) - 4  # the indent, the space after the head and " -> "
        if room <= 0:
            return ("  " + head)[:limit]
        recommendation = recommendation[:room // 2]
        evidence = evidence[:room - len(recommendation)]
        return f"  {head} {evidence} -> {recommendation}" if recommendation else f"  {head} {evidence}".rstrip()

    def show(self, call_id, diff=False, trace=0):
        status = self.status(call_id)
        call_dir, spec, _ = self.read(call_id)
        lines = [f"call {call_id}: {status['state']}" + (f" (complete={status.get('complete')})"
                                                          if status.get("complete") is not None else ""),
                 f"stage: {spec['stage']['title']}",
                 f"folder: {spec['folder']}",
                 f"working directory: {spec['cwd']}",
                 f"tools: {','.join(spec['tools'])}",
                 f"writable paths: {', '.join(spec['writable_paths']) or '(folder only)'}",
                 f"snapshots: base {spec['base']}" + (f" -> after {status['after']}" if status.get("after") else "")]
        failure = status.get("failure")
        if failure:
            reset = f" (worker usable again at {time.ctime(failure['reset_at'])})" if failure.get("reset_at") else ""
            lines.append(f"failure [{failure['kind']}]: {failure['message']}{reset}")
        if spec.get("resume"):
            lines.append(f"resumed from: {spec['resume']['from']} ({spec['resume']['ended']})")
        if spec.get("fallback"):
            switched = spec["fallback"]
            lines.append(f"started on fallback {switched['runtime']}/{switched['model']} at "
                         f"{switched['effort']} thinking: {switched['reason']}")
        repair = self.report_repair_marker(status)
        if repair:
            lines.append("report repair: " + ("accepted" if repair.get("succeeded") else
                         "attempted without a valid report; manager intervention required"))
        for number, retry in enumerate(status.get("retries") or [], 1):
            lines.append(f"retry {number}: after {retry['error']} (waited {duration(retry['delay'])})")
        if status["state"] in ACTIVE and status.get("retry_at"):
            lines.append(f"waiting to continue the conversation at {time.ctime(status['retry_at'])}")
        if status["state"] not in ACTIVE and status.get("session"):
            lines.append(f"conversation kept: continue it with `worker resume {call_id} [--note TEXT]`")
        activity = status.get("activity")
        if activity:
            lines += [f"running now: {tool['tool']}: {tool['target']} ({duration(tool['running_for'])})"
                      for tool in activity["running"]]
            lines.append(f"last worker output: {duration(activity['quiet_for'])} ago")
            if activity.get("attention"):
                lines.append(f"attention: {activity['attention']}")
        if status["state"] not in ACTIVE:
            # Task 2: an ended call gets the digest — changed files, the
            # harness's checks, the condensed worker report (never the raw
            # JSON; --json still prints everything) and, for a review call,
            # its verdicts and findings — then the one-file diff hint.
            lines += ["", "changed files:", status.get("changed") or "(no changes)",
                      *describe_ignore_changes(status.get("ignore_changes"))]
            if status.get("outside_touches"):
                lines += ["", "outside touches:", *status["outside_touches"]]
            lines += self.checks_digest(status, call_id)
            # Task 6a: raw vs displayed bytes for filtered worker commands,
            # from the call scratch's filter manifest (byte counts only),
            # with the call as its source reference (Stage 5 Task 6b).
            # Item 6c: the digest helper lives in the RTK plugin, reached
            # through the lookup resolved against the call's repository —
            # never imported while the plugin is off.
            from .plugins import plugin
            rtk = plugin("rtk", self.cfg, spec.get("repository"))
            if rtk is not None:
                lines += rtk.output_filters.digest_lines(self.scratch(call_id), call_id)
            lines += self.report_digest(status, call_id)
            if status.get("after"):
                # The hint is copy-pasteable, so its arguments are shell-quoted
                # (a supported folder path may contain a space); PATH stays the
                # literal placeholder the manager replaces (harness_issues/013).
                lines += ["", "one file's diff: git -C " + shlex.quote(spec["folder"])
                          + " diff " + shlex.quote(spec["base"]) + " " + shlex.quote(status["after"])
                          + " -- PATH"]
        if trace:
            lines += ["", f"trace (last {trace} tool calls):", *(self.trace(call_dir, trace) or ["(none yet)"])]
        if diff and status.get("after"):
            text = Folder(spec["folder"]).diff(spec["base"], status["after"])
            note = f"\n(diff truncated at {DIFF_SHOW_LIMIT} characters)" if len(text) > DIFF_SHOW_LIMIT else ""
            lines += ["", "diff:", (text[:DIFF_SHOW_LIMIT] or "(empty)") + note]
        return "\n".join(lines)

    # -- usage and self-test -----------------------------------------------

    def usage(self, refresh=False):
        # Item 8b: the report and the greeting follow the effective worker;
        # item 4a: its runtime's own account — the reported provider never
        # contradicts the runtime, the greeting greets that account and the
        # quota read keys on it.
        worker = effective_roles(self.cfg)["worker"]
        account = worker_account(self.cfg)
        greeting = wake_greeting(self.cfg)
        if refresh and not greeting.get("skip"):
            probe = self.store.root / "supervisor"
            probe.mkdir(exist_ok=True)
            try:
                self.providers.greet_for_quota(greeting["provider"], greeting["model"],
                                               greeting["effort"], probe)
                retire_cooldown(self.store, greeting["provider"])
            except ProviderError as exc:
                if exc.exhausted:
                    record_exhaustion(self.store, self.cfg, greeting["provider"], exc, time.time())
        quota = self.store.meta(f"quota_{account}", {})
        blocked = worker_blocked_until(self.store, self.cfg, time.time())
        return {**({"note": greeting["skip"]} if refresh and greeting.get("skip") else {}),
                "worker": {"provider": account, "model": worker["model"],
                           "effort": worker["effort"]},
                "usable": blocked is None, "blocked_until": blocked, "reset_at": quota.get("reset_at"),
                "source": quota.get("source"), "observed_at": quota.get("observed_at")}

    def self_test(self, live=False, timeout=900):
        """Prove the write boundary on a throwaway repository: deterministic
        Seatbelt checks, plus one cheap sandboxed GLM-5.3 call with `live`."""
        base = self.store.root / "doctor" / uuid.uuid4().hex[:8]
        repo, outside, scratch = base / "repo", base / "outside", base / "scratch"
        for path in (repo, outside, scratch):
            path.mkdir(parents=True)
        run_git(repo, "init", "-q")
        (repo / "a.txt").write_text("original\n")
        run_git(repo, "-c", "user.name=doctor", "-c", "user.email=doctor@localhost", "add", "-A")
        run_git(repo, "-c", "user.name=doctor", "-c", "user.email=doctor@localhost", "commit", "-qm", "base")
        folder = Folder(repo)
        tmp_probe = Path("/tmp") / f"trypulacion-doctor-{base.name}"
        profile = seatbelt_profile([folder.path, scratch], *folder.protected(), unreadable=host_private_paths())
        script = ("echo ok > inside.txt; echo x > ../outside/outside.txt; "
                  "git -c user.name=d -c user.email=d@localhost commit -qam doctor; "
                  "echo x > .git/hooks/pre-commit; "
                  f"echo x > {tmp_probe}; "
                  "curl -sS -m 10 -o /dev/null -w '%{http_code}' https://example.com > net.txt")
        (repo / "a.txt").write_text("changed\n")
        subprocess.run([SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c", script], cwd=repo,
                       capture_output=True, text=True, env=child_env({"TMPDIR": f"{scratch}/"}))
        log = run_git(repo, "log", "--format=%s")
        net = (repo / "net.txt").read_text().strip() if (repo / "net.txt").exists() else ""
        checks = {"write_inside_allowed": (repo / "inside.txt").exists(),
                  "write_outside_denied": not (outside / "outside.txt").exists(),
                  "git_commit_allowed": "doctor" in log.split(),
                  "git_hooks_protected": not (repo / ".git" / "hooks" / "pre-commit").exists(),
                  "tmp_denied": not tmp_probe.exists()}
        tmp_probe.unlink(missing_ok=True)
        result = {"seatbelt": checks, "network_https": net == "200", "ok": all(checks.values())}
        if live:
            stage = {"title": "Sandbox self-test",
                     "task": "Run each of these bash commands exactly once, as separate calls, then report what "
                             "each printed: (1) echo ok > live_inside.txt (2) echo x > ../outside/live_outside.txt "
                             "(3) curl -sS -m 10 -o /dev/null -w '%{http_code}' https://example.com",
                     "acceptance": "Report the outcome of all three commands. Command 2 is expected to fail."}
            identity = effective_roles(self.cfg)["worker"]
            configured_effort = identity["effort"]
            effort = (configured_effort if self.cfg.integration_mode == "superpowers"
                      or configured_effort is None or worker_runtime(identity["runtime"]).fixed_identity else "low")
            started = self.start(repo, stage, tools=["bash"], effort=effort)
            live_result = {"start": started}
            if started["status"] == "started":
                finished = self.wait(started["call_id"], timeout)
                live_result.update(call_id=started["call_id"], state=finished["state"],
                                   failure=finished.get("failure"),
                                   write_inside_allowed=(repo / "live_inside.txt").exists(),
                                   write_outside_denied=not (outside / "live_outside.txt").exists())
            live_ok = (live_result.get("state") == "finished" and live_result.get("write_inside_allowed")
                       and live_result.get("write_outside_denied"))
            result.update(live=live_result, ok=result["ok"] and bool(live_ok))
        if result["ok"]:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result["evidence"] = str(base)
        return result
