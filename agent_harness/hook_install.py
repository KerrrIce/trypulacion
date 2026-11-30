"""Install and uninstall the trypulacion hook in the host user hook files
(hooks plan Task 5).

Claude Code keeps its hooks in ``~/.claude/settings.json`` and Codex in
``~/.codex/hooks.json``; both use the same protocol shape (``hooks`` object,
one list of matcher groups per event, each group holding ``command``
handlers). Edits are marker-scoped: only handlers whose command carries the
reserved marker (``trypulacion-hook-form=1``, or the former
``agent-manager-hook-form=1``) are ever added, matched, replaced or removed,
and every foreign handler, group, event and top-level key keeps its meaning
and order.

Publish 3: an entry of the former name that points at this checkout's former
script (``skills/agent-manager/bin/agent-manager-hook``) is replaced in place
by the new one on install — never left beside it — and removed on uninstall;
a former-name entry of another checkout is refused like any other
checkout's.

Safety rules (the plan's Task 5 "Rules", as corrected by issue 033):

- All selected files are prevalidated (the path is not a settings-file
  symlink, its link count is 1 — a settings file hardlinked under another
  name is refused like a symlink, JSON parses, the root is an object,
  ``hooks`` is an object when the key exists (``null`` included), no
  prefix-owned handler points at another checkout) before the first backup
  or write, so one invalid host file can never leave the other modified.
- Ownership of a hook command is the reserved prefix
  ``: trypulacion-hook-form=1;`` (or the former ``: agent-manager-hook-form=1;``)
  — exactly the command this module generates. A command that merely
  mentions a marker anywhere else is foreign text: never edited, never
  matched, never a cross-checkout refusal.
- An existing file is backed up once to ``<file>.bak-trypulacion-<stamp>``
  before its first change; a timestamp collision never overwrites the
  existing backup. Writes go to a temporary file in the same directory and
  land with ``os.replace``, keeping the original mode, so a failure
  partway through leaves each settings file fully old or fully new (a
  multi-file transaction is deliberately not built; backups cover that
  case). A missing file is created as ``{"hooks": {...}}`` with mode 0o600.
- Just before each write the file is re-checked against its preflight
  fingerprint — the SHA-256 of the exact bytes ``_load`` parsed, so the
  plan and its fingerprint can never describe two different reads: a
  settings file that changed, appeared, vanished or became unreadable (a
  directory, lost permissions) after the preflight read is refused
  instead of overwritten — the concurrent change wins and the user
  re-runs. Files already written earlier in the same run keep their
  writes.
- Uninstall applies the same prevalidation as install, removes only
  prefix-owned handlers (either name) that point at this checkout's script
  (either spelling), drops only the groups and event lists that that
  removal emptied, and never touches anything else.
- A settings file that is itself a symlink (dangling included) is refused:
  replacing it would destroy the user's link and leave its target stale.
  Symlinked parent directories are fine.
"""
import hashlib
import base64
import json
import os
import re
import shlex
import stat
import tempfile
import tomllib
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from .compat import COMPATIBILITY
from .skill import SKILL_SOURCE, _require_no_job

#: The standalone hook script this module installs, resolved like
#: ``skill.SKILL_SOURCE`` so it always names this checkout's copy.
HOOK_SCRIPT = SKILL_SOURCE / "bin" / "trypulacion-hook"

#: The marker every installed hook command carries (the same pattern as
#: Orca's ``orca-agent-hook-form=1``), and the former spelling still
#: recognised (Publish 3). Install and uninstall touch only handlers whose
#: command starts with one of the reserved prefixes below; a command that
#: merely mentions a marker is foreign text and stays untouched.
MARKER = "trypulacion-hook-form=1"
LEGACY_MARKER = "agent-manager-hook-form=1"

#: Ownership prefixes: exactly the start of the commands this module
#: generates (now, and as the former release did).
MARKER_PREFIX = ": " + MARKER + ";"
LEGACY_MARKER_PREFIX = ": " + LEGACY_MARKER + ";"
MARKER_PREFIXES = (MARKER_PREFIX, LEGACY_MARKER_PREFIX)


def is_marked(command):
    """Whether a hook command starts with one of the reserved prefixes."""
    return isinstance(command, str) and command.startswith(MARKER_PREFIXES)


def legacy_script(script):
    """The former spelling of this checkout's hook script:
    ``skills/agent-manager/bin/agent-manager-hook`` beside the current
    ``skills/trypulacion/bin/trypulacion-hook``."""
    return Path(script).resolve().parents[2] / "agent-manager" / "bin" / "agent-manager-hook"


#: (event, matcher) per host, in the order the plan lists the groups, plus
#: Stage 5 Task 2b's prompt-capture event. UserPromptSubmit is not a tool
#: event; the empty matcher keeps the one group shape both hosts parse
#: (Claude Code documents no matcher for it, Codex's MatcherGroup carries
#: one).
HOOK_GROUPS = (
    ("SessionStart", "startup|resume|clear|compact"),
    ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|apply_patch"),
    ("PreToolUse", "Bash"),
    ("PostToolUse", "Bash"),
    ("UserPromptSubmit", ""),
)

#: Stage 5 Task 6b: Context Mode's command-running MCP tools, so the
#: PreToolUse guards see commands run outside the Bash matcher. Tool names
#: verified offline: Claude Code prefixes plugin MCP tools
#: mcp__plugin_<plugin>_<server>__<tool> (the installed claude binary's own
#: plugin allow rules spell them mcp__plugin_claude-test_browser__...), and
#: codex-cli 0.166.0 keeps standard mcp__<server>__<tool> ids for
#: plugin-provided MCP tools (its own usage text, read from the binary).
#: Only the command runners are registered: ctx_execute reaches a shell for
#: language "shell", ctx_batch runs every command through one; the other
#: ctx_ tools (index/search/resume/stats/doctor/upgrade/purge) run no shell
#: command. The same names live in the standalone hook (which cannot import
#: this module) — keep the two in step.
CONTEXT_MODE_COMMAND_TOOLS = ("ctx_execute", "ctx_batch")
CLAUDE_CONTEXT_MODE_MATCHER = "|".join(
    "mcp__plugin_context-mode_context-mode__" + tool
    for tool in CONTEXT_MODE_COMMAND_TOOLS)
CODEX_CONTEXT_MODE_MATCHER = "|".join(
    "mcp__context-mode__" + tool for tool in CONTEXT_MODE_COMMAND_TOOLS)
CLAUDE_CONTEXT_MODE_GROUP = ("PreToolUse", CLAUDE_CONTEXT_MODE_MATCHER)
CODEX_CONTEXT_MODE_GROUP = ("PreToolUse", CODEX_CONTEXT_MODE_MATCHER)

#: The Codex-only group for the mid-turn PostCompact event (Stage 5 Task 5
#: carry-over): the installed codex-cli 0.166.0 accepts that event in the
#: hooks config — verified offline from its binary exactly as 2b did for the
#: other events (the hooks-config event enum HookEventsToml, mirrored into
#: the ~/.codex/hooks.json event_name values, includes PostCompact) — so the
#: hook's existing PostCompact handling (it records the compaction durably
#: and stays silent; post-compact.command.output carries no
#: additionalContext) finally gets registered. Claude Code names no such
#: event, so the group is Codex-only.
CODEX_POSTCOMPACT_GROUP = ("PostCompact", "")


def hook_groups(host):
    """The (event, matcher) groups one host's hook file receives. EVERY host
    gets the Context Mode command-runner matcher (Stage 5 Task 6b) inserted
    beside the Bash groups, so the PreToolUse guards see commands run through
    Context Mode's tools on both hosts; Codex additionally appends the
    PostCompact group after the shared groups. No host receives HOOK_GROUPS
    verbatim — the insertion is unconditional."""
    context_mode = (CODEX_CONTEXT_MODE_GROUP if host == "codex"
                   else CLAUDE_CONTEXT_MODE_GROUP)
    groups = HOOK_GROUPS[:3] + (context_mode,) + HOOK_GROUPS[3:]
    if host == "codex":
        return groups + (CODEX_POSTCOMPACT_GROUP,)
    return groups


#: Mode for a settings file this module has to create; existing files keep
#: their own mode.
NEW_FILE_MODE = 0o600

TRUST_NOTE = "Codex runs new hooks only after you trust them: open Codex and run /hooks."

#: The interactive hosts' extension names (Pi) and the former spelling.
PI_EXTENSION = "trypulacion.js"
LEGACY_PI_EXTENSION = "agent-manager.js"


class InteractivePlan(NamedTuple):
    """One interactive host file's plan: its preflight fingerprint (of the
    current file), its state (``"absent"`` / ``"current"`` / ``"legacy"``:
    installed under the new or the former name), the content to write (the
    file is removed when ``remove_file``), and the former-name file to remove
    when replacing, with its own preflight fingerprint."""
    before: object
    state: str
    content: str
    legacy_path: object = None
    remove_file: bool = False
    legacy_before: object = None


def hook_files(claude=True, codex=True, home=None, pi=False, jcode=False):
    """The user hook files to edit: ``[("claude", ...settings.json),
    ("codex", ...hooks.json)]`` under ``home`` (default: the real home)."""
    home = Path.home() if home is None else Path(home)
    files = []
    if claude:
        files.append(("claude", home / ".claude" / "settings.json"))
    if codex:
        files.append(("codex", home / ".codex" / "hooks.json"))
    if pi:
        files.append(("pi", home / ".pi" / "agent" / "extensions" / PI_EXTENSION))
    if jcode:
        files.append(("jcode", home / ".jcode" / "config.toml"))
    return files


def hook_command(script, host, event, marker=MARKER):
    """The exact command the plan specifies for an installed handler."""
    return ": " + marker + "; " + shlex.quote(str(script)) + " --host " + host + " " + event


def _handler(script, host, event):
    return {"type": "command", "command": hook_command(script, host, event), "timeout": 5}


def _group(script, host, event, matcher):
    return {"matcher": matcher, "hooks": [_handler(script, host, event)]}


def _marked_parts(command):
    """``(script, host, event, legacy)`` of a command this module generated
    (now or as the former release did), or ``(None, None, None, False)`` for
    any other command. Ownership is a reserved prefix: a command that merely
    mentions a marker (an echo, a printf, anything) is foreign and
    untouched. A prefix-owned command we cannot parse is an error: this
    module never edits a hook it cannot read."""
    for prefix, legacy in ((MARKER_PREFIX, False), (LEGACY_MARKER_PREFIX, True)):
        if not command.startswith(prefix):
            continue
        rest = command[len(prefix):].lstrip()
        try:
            tokens = shlex.split(rest)
        except ValueError as exc:
            raise ValueError(f"cannot read the trypulacion hook command {command!r}") from exc
        if not tokens:
            raise ValueError(f"cannot read the trypulacion hook command {command!r}")
        # The generated shape is ``<script> --host <host> <event>``.
        shaped = len(tokens) == 4 and tokens[1] == "--host"
        return tokens[0], tokens[2] if shaped else None, tokens[3] if shaped else None, legacy
    return None, None, None, False


def _marked_script(command):
    """The script path of a command this module generated, or None for any
    other command (either marker)."""
    return _marked_parts(command)[0]


def _same_script(found, script):
    if found == str(script):
        return True
    try:
        return Path(found).resolve() == script
    except OSError:
        return False


def _is_ours(handler, script):
    """A prefix-owned handler (either marker) pointing at this checkout's
    script under either spelling."""
    if not isinstance(handler, dict):
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    found = _marked_script(command)
    return found is not None and (_same_script(found, script) or _same_script(found, legacy_script(script)))


def _load(path):
    """Read and shape-check one settings file; ``(None, None)`` when it is
    missing. Returns ``(settings, digest)``, where digest is the SHA-256
    of the exact bytes parsed — the value the caller's just-before-write
    stale check must compare against, so the plan and its fingerprint can
    never come from two different reads.

    Refuses (ValueError, changing nothing) when the file path is a symlink
    (dangling included — replacing it would destroy the link), when the path
    is a directory, when the file has more than one hard link (rewriting one
    name would leave the other names on the stale old inode), when the file
    is not valid UTF-8-encoded JSON, is not an object, has a ``hooks`` key
    whose value is not an object (``null`` included), or has an event value
    that is not a list of groups."""
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refusing to replace the link (its target "
                         f"would go stale). Point the host at a regular file or edit the "
                         f"target yourself")
    if not path.exists():
        return None, None
    if path.is_dir():
        raise ValueError(f"{path} is a directory; refusing to change it. Point the host at a "
                         f"regular settings file")
    links = path.stat().st_nlink
    if links > 1:
        raise ValueError(f"{path} has {links} hard links; refusing to rewrite one name and "
                         f"leave the others stale. Remove the extra names (or edit the file "
                         f"directly) and re-run")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{path} cannot be read ({exc}); refusing to change it") from exc
    digest = hashlib.sha256(data).hexdigest()
    try:
        settings = json.loads(data.decode("utf-8"))  # explicit UTF-8, never BOM auto-detection
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); refusing to change it") from exc
    if not isinstance(settings, dict):
        raise ValueError(f"{path} is not a JSON object; refusing to change it")
    if "hooks" in settings and not isinstance(settings["hooks"], dict):
        raise ValueError(f"{path}: 'hooks' must be an object; refusing to change it")
    for event, groups in settings.get("hooks", {}).items():
        if not isinstance(groups, list):
            raise ValueError(f"{path}: hooks.{event} must be a list of matcher groups; "
                             f"refusing to change it")
    return settings, digest


def _check_foreign_checkout(path, settings, script):
    """Refuse when a marked handler (either name) points at another
    checkout's script (either spelling)."""
    for event, groups in (settings.get("hooks") or {}).items():
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for handler in group["hooks"]:
                if not isinstance(handler, dict):
                    continue
                command = handler.get("command")
                if not isinstance(command, str):
                    continue
                found = _marked_script(command)
                if found is not None and not (_same_script(found, script)
                                              or _same_script(found, legacy_script(script))):
                    raise ValueError(
                        f"{path}: an installed trypulacion hook points at {found}; "
                        f"uninstall from that checkout first (this checkout's script is {script})")


def _missing_groups(settings, script, host):
    """The (event, matcher) groups absent from an already-valid document."""
    hooks = settings.get("hooks") or {}
    missing = []
    for event, matcher in hook_groups(host):
        command = hook_command(script, host, event)
        present = any(
            isinstance(group, dict) and group.get("matcher") == matcher
            and isinstance(group.get("hooks"), list)
            and any(isinstance(handler, dict) and handler.get("command") == command
                    for handler in group["hooks"])
            for group in hooks.get(event) or [])
        if not present:
            missing.append((event, matcher))
    return missing


def _replace_legacy(settings, script):
    """Rewrite every former-name handler of this checkout in place with the
    current command for the same host and event; returns how many. The
    group, its position and its timeout stay, so a foreign document's order
    is kept and the new name is never listed beside the old one."""
    replaced = 0
    for groups in (settings.get("hooks") or {}).values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for handler in group["hooks"]:
                if not isinstance(handler, dict) or not isinstance(handler.get("command"), str):
                    continue
                found, host, event, legacy = _marked_parts(handler["command"])
                if not legacy or not _same_script(found, legacy_script(script)):
                    continue
                handler["command"] = hook_command(script, host, event)
                replaced += 1
    return replaced


def _apply_missing(settings, script, host, missing):
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        settings["hooks"] = hooks
    for event, matcher in missing:
        hooks.setdefault(event, []).append(_group(script, host, event, matcher))


def _has_marked_ours(settings, script):
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    return any(_is_ours(handler, script)
               for groups in hooks.values() if isinstance(groups, list)
               for group in groups
               if isinstance(group, dict) and isinstance(group.get("hooks"), list)
               for handler in group["hooks"])


def _remove_marked(settings, script):
    """Remove our marked handlers (either name), then only the groups and
    event lists that that removal emptied; empty foreign groups and events
    are configuration and stay."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in list(hooks):
        kept_groups = []
        removed_in_event = False
        for group in hooks[event]:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                kept_handlers = [handler for handler in group["hooks"]
                                 if not _is_ours(handler, script)]
                if len(kept_handlers) != len(group["hooks"]):
                    removed_in_event = True
                    if not kept_handlers:
                        continue  # the group is empty because we emptied it
                    group["hooks"] = kept_handlers
            kept_groups.append(group)
        if removed_in_event:
            if kept_groups:
                hooks[event] = kept_groups
            else:
                del hooks[event]


def _backup(path):
    """Copy the pre-change file next to itself, never overwriting an
    existing backup even when the timestamp collides."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    data = path.read_bytes()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    stem = f"{path.name}.bak-trypulacion-{stamp}"
    attempt = 1
    while True:
        candidate = path.parent / (stem if attempt == 1 else f"{stem}-{attempt}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            attempt += 1
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(candidate, mode)
        return candidate


def _fingerprint(path):
    """The file's identity for the just-before-write re-check: ``None``
    when absent, ``("link", target)`` for a symlink (refused at preflight;
    one appearing later is a change), ``("file", sha256)`` of the bytes it
    holds now, or ``("unreadable",)`` when the path cannot be read at all
    (a directory, lost permissions, ...) — a value no preflight state can
    equal, so it reads as changed and is refused."""
    try:
        if path.is_symlink():
            return ("link", os.readlink(path))
        return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    except FileNotFoundError:
        return None
    except OSError:
        return ("unreadable",)


def _refuse_if_stale(path, before):
    """Detect-and-refuse the stale-plan race: a file that no longer holds
    exactly the state the preflight read validated is never overwritten;
    the concurrent edit wins and the user re-runs the command."""
    if _fingerprint(path) != before:
        raise ValueError(f"{path} changed since the preflight read; refusing to overwrite the "
                         f"newer edit. Re-run the command to plan from the new content")


def _write(path, settings, existed):
    """Back up an existing file once, then replace it atomically with the
    new document, keeping (or creating with) its mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if existed:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        _backup(path)
    else:
        mode = NEW_FILE_MODE
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def _read_interactive(path):
    """``(before, data)`` for an interactive host file: its preflight
    fingerprint (refusing a link or non-regular file) and its text."""
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError(f"{path}: refusing to replace a link or non-regular file")
    raw = path.read_bytes() if path.exists() else None
    data = raw.decode("utf-8") if raw is not None else ""
    before = ("file", hashlib.sha256(raw).hexdigest()) if raw is not None else None
    return before, data


def _jcode_plan(data, script, remove):
    """``(state, content)`` for jcode's config.toml text: ``state`` is
    ``"absent"``, ``"current"`` (our marker line) or ``"legacy"`` (the former
    marker line); ``content`` is the file after the requested change — the
    entry added, kept or removed, a former entry replaced by the current
    one, every foreign line byte-for-byte. The marker line stores the
    assignment it replaced, base64-encoded, so removal restores it."""
    parsed = tomllib.loads(data)
    hooks = parsed.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks must be a table")
    marker = None
    for candidate in (MARKER, LEGACY_MARKER):
        marker = re.search(r"(?m)^# " + re.escape(candidate) + r" ([A-Za-z0-9+/=]+)\n", data)
        if marker:
            legacy = candidate == LEGACY_MARKER
            break
    current = hooks.get("pre_tool", [])
    current = [current] if isinstance(current, str) else current
    if not isinstance(current, list) or not all(isinstance(item, str) for item in current):
        raise ValueError("pre_tool must be a string or list of strings")
    if marker:
        try:
            original = base64.b64decode(marker.group(1), validate=True).decode("utf-8")
            if original == "\x00":
                original = ""
            old = tomllib.loads("[hooks]\n" + original).get("hooks", {}).get("pre_tool", [])
        except (ValueError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError("invalid trypulacion marker") from exc
        old = [old] if isinstance(old, str) else old
        marked = LEGACY_MARKER if legacy else MARKER
        marked_script = legacy_script(script) if legacy else script
        command = shlex.quote(str(marked_script)) + " --host jcode PreToolUse " + marked
        if current != old + [command]:
            raise ValueError("trypulacion pre_tool was changed or belongs to another checkout")
        match = re.match(r'pre_tool = [^\n]*\n', data[marker.end():])
        if not match:
            raise ValueError("cannot safely remove trypulacion pre_tool")
        restored = data[:marker.start()] + original + data[marker.end() + match.end():]
        if remove or not legacy:
            return ("legacy" if legacy else "current"), restored
        # A former entry, installing: the same file as if it had never been
        # there, then the current entry added.
        return "legacy", _jcode_plan(restored, script, False)[1]
    if remove:
        return "absent", data
    section = re.search(r"(?m)^[ \t]*\[hooks\][ \t]*(?:\#.*)?$", data)
    if section is None:
        if "hooks" in parsed:
            raise ValueError("cannot safely edit inline hooks table")
        data += ("\n" if data and not data.endswith("\n") else "") + "[hooks]\n"
        start = end = len(data)
        original = ""
    else:
        start_section = section.end()
        next_section = re.search(r"(?m)^[ \t]*\[", data[start_section:])
        end_section = start_section + next_section.start() if next_section else len(data)
        block = data[start_section:end_section]
        assignment = re.search(r"(?m)^[ \t]*pre_tool[ \t]*=", block)
        if "pre_tool" in hooks and assignment is None:
            raise ValueError("cannot safely find pre_tool")
        start = start_section + assignment.start() if assignment else end_section
        end = start
        original = ""
        if assignment:
            for line in data[start:end_section].splitlines(keepends=True):
                original += line
                end += len(line)
                try:
                    tomllib.loads("[hooks]\n" + original)
                    break
                except tomllib.TOMLDecodeError:
                    continue
            else:
                raise ValueError("cannot safely parse pre_tool")
    encoded = base64.b64encode(original.encode()).decode() or "AA=="
    # A NUL sentinel distinguishes an absent assignment from an empty marker.
    marker_line = f"# {MARKER} {encoded}\n"
    command = shlex.quote(str(script)) + " --host jcode PreToolUse " + MARKER
    replacement = marker_line + "pre_tool = " + json.dumps(current + [command], ensure_ascii=False) + "\n"
    prefix = data[:start]
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return "absent", prefix + replacement + data[end:]


def _pi_extension(script, legacy=False):
    marker = LEGACY_MARKER if legacy else MARKER
    return '''// MARKER
import { spawnSync } from "node:child_process";
export function decision(event, cwd) {
  const payload = {cwd, tool_name: event.toolName, tool_input: event.input};
  const result = spawnSync(SCRIPT, ["--host", "pi", "PreToolUse"], {input: JSON.stringify(payload), encoding: "utf8", timeout: 5000});
  try {
    const output = JSON.parse(result.stdout || "{}").hookSpecificOutput;
    if (output && output.permissionDecision === "deny") return {block: true, reason: output.permissionDecisionReason};
  } catch (_) {}
}
export default function(pi) { pi.on("tool_call", (event, ctx) => decision(event, ctx.cwd)); }
'''.replace("MARKER", marker).replace("SCRIPT", json.dumps(str(script)))


def _pi_plan(path, script, remove):
    """The Pi extension's plan: the current file at ``path``, or the former
    ``agent-manager.js`` beside it (replaced on install, removed on
    uninstall; a former copy beside a current one goes too, so the two names
    are never both installed); any other content at either path is foreign
    and refused."""
    before, data = _read_interactive(path)
    legacy_path = path.with_name(LEGACY_PI_EXTENSION)
    legacy_content = _pi_extension(legacy_script(script), legacy=True)
    legacy_before, legacy_data = _read_interactive(legacy_path)
    legacy_ours = legacy_before is not None and legacy_data == legacy_content
    if before is not None:
        if data != _pi_extension(script):
            raise ValueError(f"{path}: foreign Pi extension; refusing to replace it")
        if legacy_ours:
            return InteractivePlan(before, "current", data, legacy_path, remove, legacy_before)
        return InteractivePlan(before, "current", data, path, remove)
    if legacy_before is not None:
        if not legacy_ours:
            raise ValueError(f"{legacy_path}: foreign Pi extension; refusing to replace it")
        return InteractivePlan(None, "legacy", _pi_extension(script), legacy_path, remove,
                               legacy_before)
    return InteractivePlan(None, "absent", _pi_extension(script), None, False)


def _interactive_plan(host, path, script, remove):
    """One interactive host file's plan (see InteractivePlan); a file that
    changed after this preflight read is refused just before its write."""
    if host == "pi":
        return _pi_plan(Path(path), script, remove)
    path = Path(path)
    before, data = _read_interactive(path)
    state, content = _jcode_plan(data, script, remove)
    return InteractivePlan(before, state, content, None, False, before)


def _write_interactive(path, data, before, remove_file=False):
    _refuse_if_stale(path, before)
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    mode = stat.S_IMODE(path.stat().st_mode) if existed else NEW_FILE_MODE
    if existed:
        _backup(path)
    if remove_file:
        path.unlink()
        return
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def _apply_interactive(path, plan):
    """Land an interactive plan: the former-name file goes first (backed up),
    then the current one is written or removed, each checked against its own
    preflight fingerprint."""
    if plan.legacy_path is not None and plan.legacy_path != Path(path):
        _write_interactive(plan.legacy_path, None, plan.legacy_before, remove_file=True)
        # Removing: a current file also goes (below); a former-only install is
        # done. Installing: the current file is already right, only the former
        # copy had to go.
        if plan.state == "current" and not plan.remove_file:
            return
        if plan.state == "legacy" and plan.remove_file:
            return
    if plan.remove_file:
        _write_interactive(path, None, plan.before, remove_file=True)
    else:
        _write_interactive(path, plan.content, plan.before)


def interactive_guard_report(home=None):
    report = {}
    for host, path in hook_files(home=home, pi=True, jcode=True):
        installed = False
        try:
            if host in ("pi", "jcode"):
                installed = _interactive_plan(host, path, HOOK_SCRIPT.resolve(), True).state != "absent"
            else:
                settings, _ = _load(path)
                missing = _missing_groups(settings or {}, HOOK_SCRIPT.resolve(), host)
                installed = HOOK_GROUPS[1] not in missing
        except (OSError, ValueError):
            pass
        report[host] = {"tier": COMPATIBILITY[(host, "manager")][0],
                        "edit_guard": "enforced" if installed else "instruction only"}
    return report


def _action(would, changed, dry_run):
    """``already_installed`` when nothing would change, else the dry-run or
    real action."""
    if not changed:
        return "already_installed"
    return would if dry_run else "installed"


class SettingsPlan(NamedTuple):
    """A Claude Code / Codex file's install plan: the parsed document (None
    when absent), the groups missing after any in-place replacement, how many
    former-name handlers were replaced, and the preflight fingerprint."""
    host: str
    path: Path
    settings: object
    missing: list
    replaced: int
    before: object


class InteractiveEntry(NamedTuple):
    host: str
    path: Path
    plan: InteractivePlan


def install_hooks(files, script=HOOK_SCRIPT, dry_run=False):
    """Add the marked hook groups (per host; Codex adds PostCompact) to every
    listed file, replacing this checkout's former-name entries in place.

    Returns ``[{"file", "host", "action", ...}, ...]`` with the actions
    ``installed`` / ``replaced`` / ``already_installed`` / ``would_install`` /
    ``would_replace`` (``replaced``: only former-name entries were upgraded;
    ``"replaced"`` counts them on an ``installed`` file, or names the former
    Pi extension file). Raises ValueError (changing nothing anywhere) when any
    selected file is unparseable, misshapen, symlinked, hardlinked (another
    name shares its inode), or holds a marked handler from another checkout,
    or when called from inside a job. A file that changed after the preflight
    read is refused just before its write (files written earlier in the same
    run keep their writes)."""
    _require_no_job()
    script = Path(script).resolve()
    plans = []
    for host, path in files:
        path = Path(path)
        if host in ("pi", "jcode"):
            plans.append(InteractiveEntry(host, path, _interactive_plan(host, path, script, False)))
            continue
        settings, digest = _load(path)
        if settings is not None:
            _check_foreign_checkout(path, settings, script)
        replaced = _replace_legacy(settings, script) if settings is not None else 0
        missing = _missing_groups(settings or {}, script, host)
        before = None if digest is None else ("file", digest)
        plans.append(SettingsPlan(host, path, settings, missing, replaced, before))
    results = []
    for plan in plans:
        entry = {"file": str(plan.path), "host": plan.host}
        if isinstance(plan, InteractiveEntry):
            state = plan.plan.state
            duplicate = (state == "current" and plan.plan.legacy_path is not None
                         and plan.plan.legacy_path != plan.path)
            if state == "absent":
                entry["action"] = "would_install" if dry_run else "installed"
            elif state == "current" and not duplicate:
                entry["action"] = "already_installed"
            else:
                # A former-name entry (alone, or beside a current Pi copy):
                # replaced, never left beside the new one.
                entry["action"] = "would_replace" if dry_run else "replaced"
                entry["replaced"] = str(plan.plan.legacy_path)
            if entry["action"] in ("installed", "replaced"):
                _apply_interactive(plan.path, plan.plan)
            results.append(entry)
            continue
        entry["action"] = _action("would_install", bool(plan.missing), dry_run)
        if plan.replaced and not plan.missing:
            entry["action"] = "would_replace" if dry_run else "replaced"
        if plan.replaced:
            entry["replaced"] = plan.replaced
        if entry["action"] in ("installed", "replaced"):
            settings = plan.settings if plan.settings is not None else {}
            _apply_missing(settings, script, plan.host, plan.missing)
            _refuse_if_stale(plan.path, plan.before)
            _write(plan.path, settings, plan.path.exists())
        results.append(entry)
    return results


def uninstall_hooks(files, script=HOOK_SCRIPT, dry_run=False):
    """Remove this checkout's marked hook handlers (either name) from every
    listed file.

    Returns ``[{"file", "host", "action"}, ...]`` with the actions
    ``removed`` / ``not_installed`` / ``would_remove``. The same prevalidation
    as for install applies to every selected file before any write: symlinks,
    hard links, unparseable or misshapen documents, a non-object ``hooks``
    value (``null`` included) and prefix-owned handlers of another checkout
    all refuse with nothing changed (issue 033), and a file that changed
    after the preflight read is refused just before its write instead of
    being overwritten."""
    _require_no_job()
    script = Path(script).resolve()
    plans = []
    for host, path in files:
        path = Path(path)
        if host in ("pi", "jcode"):
            plans.append(InteractiveEntry(host, path, _interactive_plan(host, path, script, True)))
            continue
        settings, digest = _load(path)
        if settings is not None:
            _check_foreign_checkout(path, settings, script)
        had_ours = settings is not None and _has_marked_ours(settings, script)
        before = None if digest is None else ("file", digest)
        plans.append(SettingsPlan(host, path, settings, had_ours, 0, before))
    results = []
    for plan in plans:
        entry = {"file": str(plan.path), "host": plan.host}
        if isinstance(plan, InteractiveEntry):
            present = plan.plan.state != "absent"
            entry["action"] = "not_installed" if not present else "would_remove" if dry_run else "removed"
            if entry["action"] == "removed":
                _apply_interactive(plan.path, plan.plan)
            results.append(entry)
            continue
        if not plan.missing:  # here: whether any of our handlers was present
            entry["action"] = "not_installed"
        elif dry_run:
            entry["action"] = "would_remove"
        else:
            _remove_marked(plan.settings, script)
            _refuse_if_stale(plan.path, plan.before)
            _write(plan.path, plan.settings, True)
            entry["action"] = "removed"
        results.append(entry)
    return results
