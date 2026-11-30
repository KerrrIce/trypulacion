"""Import visible host messages and ingest the bounded capture spool (Stage 5, 2b).

The transcript half (:func:`import_events`) normalizes only what the host
shows — visible user messages (kept as the user's own words and flagged as
direct instructions), visible assistant messages, and tool calls/results as
short references whose oversized output becomes an artifact file, never a
copied payload — from Codex, Claude Code and Pi JSONL transcripts, or a
jcode snapshot and its companion journal. Private reasoning, encrypted
content, meta lines and sidechain lines are never imported. Only the given
``source`` and, for a jcode snapshot, its adjacent journal are opened.

The capture half (:func:`ingest_spool`, :func:`prompt_hook_state`) is the
controller side of the standalone hook's bounded prompt spool: the hook
appends one small JSON line per user prompt to a per-session file under
controller storage (no SQLite, no model, fail open), and the controller
ingests those lines here, idempotently, on the next harness command.

The usage half (Task 5) adapts each host's own usage telemetry — Codex
``token_count`` events and Claude assistant-message ``usage`` — into the
compaction-pressure policy's separated inputs: context size, the host's own
capacity or native compact threshold (with the source that vouches for it)
and never a quota. The subscription quota is deliberately not measured
here at all; :mod:`agent_harness.context_policy` never reads one.
"""
import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from .compat import COMPATIBILITY
from .context import ContextStore, redact_text
from .hook_install import hook_files, is_marked

#: The hosts whose transcript shapes are supported (spec 2b #1).
SUPPORTED_HOSTS = ("codex", "claude", "pi", "jcode")

#: Codex rollout response_item payload types that are tool calls and outputs
#: (the recorded probe shapes behind tests/token_test/measure.py).
CODEX_CALL_ITEMS = ("function_call", "custom_tool_call")
CODEX_OUTPUT_ITEMS = ("function_call_output", "custom_tool_call_output")

#: How many head bytes identify a transcript beside device+inode.
HEAD_BYTES = 4096

#: Tool output up to this length stays inline in the payload; anything
#: longer is stored as an artifact and referenced by path, never copied.
INLINE_OUTPUT_MAX = 256

#: Message text up to this length is kept in the payload (the user's own
#: words matter most); the overflow becomes an artifact.
MESSAGE_MAX_CHARS = 4000

#: The spool prompt bound (the hook caps at the same length).
SPOOL_PROMPT_MAX = 2000

#: The Claude Code hook event that carries a user prompt, and the Codex
#: equivalent: verified offline from the installed codex-cli 0.166.0 binary
#: (the HookEvents enum and the Claude-mirroring wire protocol both name
#: UserPromptSubmit).
PROMPT_HOOK_EVENT = "UserPromptSubmit"

#: The post-compaction re-injection capability, per host, verified offline
#: (Task 4): Claude Code's SessionStart hook fires with source "compact"
#: (the installed matcher covers it) and accepts additionalContext; the
#: installed codex-cli 0.166.0 carries the same SessionStart source enum
#: (startup|resume|clear|compact|fork) with SessionStartHookSpecificOutput
#: .additionalContext in session-start.command.output — so both hosts
#: support re-injection at a compact-session boundary. Codex's dedicated
#: mid-turn PostCompact event exists too, but its output schema
#: (post-compact.command.output: continue/stopReason/suppressOutput/
#: systemMessage) carries NO additionalContext, so a mid-turn compaction on
#: Codex can only record itself and rely on the harness-command notice.
COMPACT_SESSION_EVENT = "SessionStart"
COMPACT_SOURCE = "compact"
CODEX_POSTCOMPACT_EVENT = "PostCompact"
CODEX_VERIFIED_VERSION = COMPATIBILITY[("codex", "manager")][1][0]

#: The exact one-line notice every harness command prints while the newest
#: host_compaction event of the enrolled session is newer than its last
#: state_restored (spec item 5).
COMPACTION_NOTICE = ("Host context was compacted; run `trypulacion interactive state` "
                     "to re-read authoritative state.")


def _timestamp(value):
    """An ISO-8601 timestamp as epoch seconds, or None when unparseable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _file_identity(path):
    """The cursor's file identity: device, inode and a hash of the head."""
    stat = path.stat()
    with path.open("rb") as handle:
        head = handle.read(HEAD_BYTES)
    return {"dev": stat.st_dev, "ino": stat.st_ino,
            "head": hashlib.sha256(head).hexdigest()[:16], "size": stat.st_size}


def _artifact(artifact_dir, text):
    """`text` stored content-addressed under `artifact_dir`; its path.

    The artifact is a durable stored copy of a message text or tool output
    field that later context assembly reads, so credential ``NAME=value``
    assignments are redacted BEFORE storing — and the digest is computed on
    the redacted content, keeping content-addressing stable across
    re-imports of the same source.
    """
    stored = redact_text(text)
    digest = hashlib.sha256(stored.encode("utf-8")).hexdigest()[:16]
    path = artifact_dir / f"{digest}.txt"
    if not path.exists():
        artifact_dir.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(stored, encoding="utf-8")
        os.replace(temporary, path)
    return str(path)


def _content_text(content):
    """The visible text of a message content field (string or parts list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [part.get("text") for part in content
                 if isinstance(part, dict) and isinstance(part.get("text"), str)]
        if parts:
            return "\n".join(parts)
    return None


def _message_event(host, kind, text, *, event_id, authority, timestamp, artifact_dir=None):
    """One visible message event: the text (redacted, bounded), kept as the
    sender's own words; user messages are flagged as direct instructions.
    Text beyond the bound is stored as an artifact and referenced by path."""
    payload = {"text": redact_text(text[:MESSAGE_MAX_CHARS]), "direct": authority}
    artifact_ref = None
    if len(text) > MESSAGE_MAX_CHARS:
        payload["text_bytes"] = len(text)
        if artifact_dir is not None:
            artifact_ref = _artifact(artifact_dir, text)
    return {"event_id": event_id, "kind": kind, "source": host, "authority": authority,
            "timestamp": timestamp, "payload": payload, "artifact_ref": artifact_ref}


def _tool_reference(host, kind, payload_extra, *, event_id, timestamp, output=None,
                    artifact_dir=None):
    """One tool call/result reference: tool name, call id, exit status, and
    either a short inline output or an artifact path — never a large copy."""
    artifact_ref = None
    if output is not None:
        if len(output) <= INLINE_OUTPUT_MAX:
            payload_extra = {**payload_extra, "output": redact_text(output)}
        else:
            payload_extra = {**payload_extra, "output_bytes": len(output)}
            if artifact_dir is not None:
                artifact_ref = _artifact(artifact_dir, output)
    return {"event_id": event_id, "kind": kind, "source": host, "authority": False,
            "timestamp": timestamp, "payload": payload_extra, "artifact_ref": artifact_ref}


def _compaction_event(host, record, identity, offset):
    """One host compaction boundary as a host_compaction event. The payload
    deliberately carries no summary text: the compacted summary is never
    authority, so none of it is even copied."""
    marker = record.get("type") if isinstance(record.get("type"), str) else "summary"
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if payload.get("type") == "context_compacted":
        marker = "context_compacted"
    line_hash = f":{identity['line_hash']}" if host in ("claude", "codex") else ""
    return {"event_id": f"{host}:compaction:{identity['dev']}-{identity['ino']}@{offset}{line_hash}",
            "kind": "host_compaction", "source": host, "authority": False,
            "timestamp": _timestamp(record.get("timestamp")),
            "payload": {"via": "transcript", "boundary": marker}}


def _codex_event(record, identity, offset, artifact_dir):
    """One Codex rollout line as (event, skip_reason); (None, reason) skips.

    Only ``response_item`` records are visible transcript items: messages
    (user/assistant), tool calls and their outputs. ``reasoning`` items are
    the model's private reasoning (encrypted or not) and are never imported;
    ``turn_context``/``event_msg`` lines are metadata, not visible messages.
    A ``compacted`` rollout record (or an ``event_msg`` context_compacted
    marker) is the host's compaction boundary: it becomes a host_compaction
    event whose payload carries NO summary text — the summary is never
    authority and is never even copied.
    """
    if not isinstance(record, dict):
        return None, "metadata"
    if record.get("type") == "compacted":
        return _compaction_event("codex", record, identity, offset), None
    if record.get("type") != "response_item":
        payload = record.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "context_compacted":
            return _compaction_event("codex", record, identity, offset), None
        return None, "metadata"
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None, "metadata"
    item = payload.get("type")
    timestamp = _timestamp(record.get("timestamp"))
    item_id = payload.get("id")
    event_id = (f"codex:{item_id}" if isinstance(item_id, str) and item_id
                else f"codex:{identity['dev']}-{identity['ino']}@{offset}:{identity['line_hash']}")
    if item == "reasoning":
        return None, "private"
    if item == "message":
        text = _content_text(payload.get("content"))
        if text is None:
            return None, "metadata"
        if payload.get("role") == "user":
            return _message_event("codex", "user_message", text, event_id=event_id,
                                  authority=True, timestamp=timestamp,
                                  artifact_dir=artifact_dir), None
        if payload.get("role") == "assistant":
            return _message_event("codex", "assistant_message", text, event_id=event_id,
                                  authority=False, timestamp=timestamp,
                                  artifact_dir=artifact_dir), None
        return None, "metadata"
    if item in CODEX_CALL_ITEMS:
        return _tool_reference("codex", "tool_call",
                               {"tool": payload.get("name"), "call_id": payload.get("call_id"),
                                "status": payload.get("status")},
                               event_id=event_id, timestamp=timestamp), None
    if item in CODEX_OUTPUT_ITEMS:
        output = payload.get("output")
        return _tool_reference("codex", "tool_result",
                               {"call_id": payload.get("call_id")},
                               event_id=event_id, timestamp=timestamp,
                               output=output if isinstance(output, str) else None,
                               artifact_dir=artifact_dir), None
    return None, "unsupported"


def _claude_event(record, identity, offset, artifact_dir):
    """One Claude Code transcript line as (event, skip_reason).

    Sidechain lines (``isSidechain``) and meta user messages are not visible
    in this conversation; assistant ``thinking`` parts are private reasoning
    and never imported. A user line whose content is ``tool_result`` parts is
    a tool reference, not the user's words. A ``summary`` line is the compact
    boundary record Claude writes when it compacts: it becomes a
    host_compaction event, and its summary text is never imported.
    """
    if not isinstance(record, dict):
        return None, "metadata"
    if record.get("isSidechain") is True:
        return None, "hidden"
    rtype = record.get("type")
    if rtype == "summary":
        return _compaction_event("claude", record, identity, offset), None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    timestamp = _timestamp(record.get("timestamp"))
    uuid = record.get("uuid")
    event_id = (f"claude:{uuid}" if isinstance(uuid, str) and uuid
                else f"claude:{identity['dev']}-{identity['ino']}@{offset}:{identity['line_hash']}")
    if rtype == "user":
        if record.get("isMeta"):
            return None, "hidden"
        if isinstance(content, list):
            results = [part for part in content if isinstance(part, dict)
                       and part.get("type") == "tool_result"]
            if results:
                part = results[0]
                output = part.get("content")
                return _tool_reference("claude", "tool_result",
                                       {"call_id": part.get("tool_use_id"),
                                        "exit": not part.get("is_error", False)},
                                       event_id=event_id, timestamp=timestamp,
                                       output=output if isinstance(output, str) else None,
                                       artifact_dir=artifact_dir), None
        text = _content_text(content)
        if text is None:
            return None, "metadata"
        return _message_event("claude", "user_message", text, event_id=event_id,
                              authority=True, timestamp=timestamp,
                              artifact_dir=artifact_dir), None
    if rtype == "assistant":
        if isinstance(content, list):
            thinking = any(isinstance(part, dict) and part.get("type") == "thinking"
                           for part in content)
            uses = [part for part in content if isinstance(part, dict)
                    and part.get("type") == "tool_use"]
            text = _content_text(content)
            if text is not None:
                return _message_event("claude", "assistant_message", text, event_id=event_id,
                                      authority=False, timestamp=timestamp,
                                      artifact_dir=artifact_dir), None
            if uses:
                part = uses[0]
                return _tool_reference("claude", "tool_call",
                                       {"tool": part.get("name"), "call_id": part.get("id")},
                                       event_id=event_id, timestamp=timestamp), None
            if thinking:
                return None, "private"
        return None, "metadata"
    return None, "metadata"


def _host_message_events(host, message, identity, offset, artifact_dir, timestamp=None, record_id=None):
    if not isinstance(message, dict) or message.get("display_role"):
        return []
    role = message.get("role")
    content = message.get("content")
    parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
    base = f"{host}:{identity['dev']}-{identity['ino']}-{identity['head']}@{offset}"
    if host == "pi":
        session = identity.get("pi_session") or f"{identity['dev']}-{identity['ino']}"
        base = f"pi:{session}:{record_id if isinstance(record_id, str) and record_id else offset}"
    elif host == "jcode":
        generation = identity.get("snapshot_generation") or f"{identity['dev']}-{identity['ino']}"
        base = f"jcode:{generation}@{offset}"
    if host == "jcode" and isinstance(message.get("id"), str) and message["id"]:
        digest = hashlib.sha256(json.dumps([role, content], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        base = f"jcode:message:{message['id']}:{digest}"
    events = []
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        event_id = f"{base}:{index}"
        if kind == "text" and role in ("user", "assistant") and isinstance(part.get("text"), str):
            events.append(_message_event(host, role + "_message", part["text"], event_id=event_id,
                                         authority=role == "user", timestamp=timestamp, artifact_dir=artifact_dir))
        elif kind in ("toolCall", "tool_use"):
            events.append(_tool_reference(host, "tool_call", {"tool": part.get("name"), "call_id": part.get("id")},
                                          event_id=event_id, timestamp=timestamp))
        elif kind == "tool_result":
            events.append(_tool_reference(host, "tool_result", {"call_id": part.get("tool_use_id"), "exit": not part.get("is_error", False)},
                                          event_id=event_id, timestamp=timestamp, output=_content_text(part.get("content")), artifact_dir=artifact_dir))
    if role == "toolResult":
        events.append(_tool_reference(host, "tool_result", {"tool": message.get("toolName"), "call_id": message.get("toolCallId"), "exit": not message.get("isError", False)},
                                      event_id=base, timestamp=timestamp, output=_content_text(content), artifact_dir=artifact_dir))
    return events


def _pi_event(record, identity, offset, artifact_dir):
    if not isinstance(record, dict):
        return None, "metadata"
    if record.get("type") == "compaction":
        event = _compaction_event("pi", record, identity, offset)
        session = identity.get("pi_session") or f"{identity['dev']}-{identity['ino']}"
        event["event_id"] = f"pi:compaction:{session}:{record.get('id') or offset}"
        return event, None
    if record.get("type") != "message":
        return None, "metadata"
    events = _host_message_events("pi", record.get("message"), identity, offset, artifact_dir,
                                  _timestamp(record.get("timestamp")), record.get("id"))
    return (events, None) if events else (None, "metadata")


def _jcode_event(record, identity, offset, artifact_dir):
    if not isinstance(record, dict):
        return None, "metadata"
    events = []
    messages = record.get("append_messages")
    for index, message in enumerate(messages if isinstance(messages, list) else []):
        if isinstance(message, dict):
            events.extend(_host_message_events("jcode", message, identity, f"{offset}:{index}", artifact_dir, _timestamp(message.get("timestamp"))))
    meta = record.get("meta") or {}
    if isinstance(meta, dict) and meta.get("compaction") is not None and not meta.get("compaction_unchanged"):
        event = _compaction_event("jcode", {"type": "compaction", "timestamp": meta.get("updated_at")}, identity, offset)
        event["event_id"] = f"jcode:compaction:{identity['dev']}-{identity['ino']}@{offset}"
        events.append(event)
    return (events, None) if events else (None, "metadata")


_PARSERS = {"codex": _codex_event, "claude": _claude_event, "pi": _pi_event, "jcode": _jcode_event}


# -- usage adapters (Task 5: the compaction-pressure policy's inputs) ------

#: Codex token_count events are the host's own usage telemetry: the rollout
#: shape the recorded probe (tests/token_test/measure.py) and the fixtures
#: use. ``info.last_token_usage`` is the LAST turn's usage (the context size
#: of the most recent request); ``info.total_token_usage`` is the cumulative
#: fallback for the single-turn shape whose ``last_token_usage`` is empty.
#: ``info.model_context_window`` is the host's own capacity statement — the
#: only reliable Codex limit, never a guess.
CODEX_TOKEN_COUNT_EVENT = "token_count"
CODEX_CONTEXT_FIELDS = ("input_tokens", "cached_input_tokens",
                        "cache_write_input_tokens")
CODEX_CAPACITY_SOURCE = "codex:model_context_window"

#: Claude context size is the input + cache read + cache creation tokens of
#: the latest assistant message (ECC strategic-compact's measurement).
CLAUDE_CONTEXT_FIELDS = ("input_tokens", "cache_read_input_tokens",
                         "cache_creation_input_tokens")

#: Claude capacity, verified offline from the installed Claude Code
#: (2.1.318, bundled hook docs and payload schemas): neither the session
#: transcript records nor any hook payload the harness consumes carries a
#: context-window or auto-compact limit — only the STATUSLINE payload does
#: (context_window_size), and the harness does not consume a statusline —
#: so Claude capacity stays unknown and Claude pressure is never a
#: percentage (docs/ECC_EXPERTISE_CATALOG.md records the qualification).
CLAUDE_CAPACITY_NOTE = ("Claude capacity is unknown: the installed Claude Code "
                        "exposes a context window only in the statusline payload, "
                        "not in the transcript or any hook payload the harness "
                        "consumes; a percentage is never guessed")


def _counted_int(value):
    return value if type(value) is int and value >= 0 else None


def _usage_context(mapping, fields):
    """The context-size sum of one host usage mapping: every named field
    that is a non-negative integer counts (a usage record always names its
    input tokens); a mapping without any of them is no measurement."""
    if not isinstance(mapping, dict):
        return None
    total, seen = 0, False
    for field in fields:
        value = _counted_int(mapping.get(field))
        if value is None:
            continue
        total += value
        seen = True
    return total if seen else None


def codex_usage_measurement(record):
    """One Codex rollout line as a usage measurement, or None (only
    ``token_count`` events measure; numbers and sources only, never text)."""
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) \
            or payload.get("type") != CODEX_TOKEN_COUNT_EVENT:
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    context = _usage_context(info.get("last_token_usage"), CODEX_CONTEXT_FIELDS)
    if context is None:
        context = _usage_context(info.get("total_token_usage"), CODEX_CONTEXT_FIELDS)
    if context is None:
        return None
    window = _counted_int(info.get("model_context_window"))
    return {"context_tokens": context,
            "capacity_tokens": ({"tokens": window, "source": CODEX_CAPACITY_SOURCE}
                                if window else None),
            "compact_threshold_tokens": None,
            "via": "token_count"}


def claude_usage_measurement(record):
    """One Claude transcript line as a usage measurement, or None: the
    latest assistant message's own ``usage``. Capacity stays None — see
    :data:`CLAUDE_CAPACITY_NOTE`; a sidechain message is never a measure."""
    if not isinstance(record, dict) or record.get("isSidechain") is True:
        return None
    if record.get("type") != "assistant":
        return None
    message = record.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    context = _usage_context(usage, CLAUDE_CONTEXT_FIELDS)
    if context is None:
        return None
    return {"context_tokens": context, "capacity_tokens": None,
            "compact_threshold_tokens": None, "via": "assistant_usage"}


def pi_usage_measurement(record):
    message = record.get("message") if isinstance(record, dict) and record.get("type") == "message" else None
    usage = message.get("usage") if isinstance(message, dict) and message.get("role") == "assistant" else None
    context = _usage_context(usage, ("input", "cacheRead", "cacheWrite"))
    return None if context is None else {"context_tokens": context, "capacity_tokens": None,
                                          "compact_threshold_tokens": None, "via": "assistant_usage"}


def jcode_usage_measurement(record):
    messages = record.get("append_messages") if isinstance(record, dict) else None
    for message in reversed(messages if isinstance(messages, list) else []):
        usage = message.get("token_usage") if isinstance(message, dict) else None
        context = _counted_int(usage.get("prompt_tokens")) if isinstance(usage, dict) else None
        if context is not None:
            return {"context_tokens": context, "capacity_tokens": None,
                    "compact_threshold_tokens": None, "via": "prompt_tokens"}
    return None


_USAGE_MEASUREMENTS = {"codex": codex_usage_measurement, "claude": claude_usage_measurement,
                       "pi": pi_usage_measurement, "jcode": jcode_usage_measurement}


def usage_from_transcript(host, source):
    """The newest usage measurement of one host transcript JSONL, or None
    when the transcript carries no usage telemetry. Only the ``source`` the
    caller passes is ever opened; nothing under ``~/.codex`` or ``~/.claude``
    is ever read. Returns numbers and their sources only — context size,
    the host-provided capacity and the native compact threshold — plus the
    byte offset the measurement came from (idempotent event ids)."""
    result = import_events(host, source)
    usage = result.get("usage")
    return usage if isinstance(usage, dict) else None


def _import_jcode_snapshot(source, cursor, artifact_dir):
    try:
        identity = _file_identity(source)
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read jcode transcript {source}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError(f"invalid jcode transcript {source}")
    session = data.get("id")
    messages = data["messages"]
    same = isinstance(cursor, dict) and cursor.get("session") == session
    start = cursor.get("message_count", 0) if same else 0
    def message_hash(items):
        return hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    replaced = same and start <= len(messages) and cursor.get("messages_hash") != message_hash(messages[:start])
    complete = {"complete": True, "missing": [], "limitations": [], "skipped": {}}
    if cursor and (not same or replaced or start > len(messages)):
        complete["complete"] = False
        complete["missing"].append({"from": start, "to": None, "reason": "truncated" if same and not replaced and start > len(messages) else "rotated"})
        start = len(messages) if same and not replaced and start > len(messages) else 0
    generation = cursor.get("generation") if same and not replaced else message_hash(messages)
    stable = {"dev": 0, "ino": 0, "head": f"{session}-{generation}"}
    prefix = hashlib.sha256()
    identities = []
    for message in messages:
        prefix.update(json.dumps(message, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\0")
        identities.append({**stable, "snapshot_generation": f"{session}-{prefix.hexdigest()}"})
    events = []
    for index, message in enumerate(messages[start:], start):
        if isinstance(message, dict):
            events.extend(_host_message_events("jcode", message, identities[index], index, artifact_dir, _timestamp(message.get("timestamp"))))
    compact = data.get("compaction")
    count = compact.get("compacted_count") if isinstance(compact, dict) else None
    if count is not None and (not same or replaced or cursor.get("compacted_count") != count):
        event = _compaction_event("jcode", {"type": "compaction", "timestamp": data.get("updated_at")}, stable, len(messages))
        event["event_id"] = f"jcode:compaction:{session}:{count}"
        events.append(event)
    for event in events:
        event["source_cursor"] = source.name
    usage = jcode_usage_measurement({"append_messages": messages[start:]})
    if usage is not None:
        usage.update(source_offset=start, measured_at=_timestamp(data.get("updated_at")))
    journal_cursor = None
    journal = source.with_name(source.stem + ".journal.jsonl")
    if journal.exists():
        prior = cursor.get("journal") if isinstance(cursor, dict) else None
        imported = import_events("jcode", journal, prior, artifact_dir=artifact_dir)
        journal_cursor = imported["cursor"]
        snapshot_ids = set()
        for index, message in enumerate(messages):
            if isinstance(message, dict):
                snapshot_ids.update(item["event_id"] for item in _host_message_events(
                    "jcode", message, identities[index], index, None, _timestamp(message.get("timestamp"))))
        events.extend(item for item in imported["events"] if item["event_id"] not in snapshot_ids)
        if imported["usage"] is not None:
            usage = imported["usage"]
        if not imported["completeness"]["complete"]:
            complete["complete"] = False
            complete["missing"].extend(imported["completeness"]["missing"])
            complete["limitations"].extend(imported["completeness"]["limitations"])
    return {"events": events, "usage": usage,
            "cursor": {**identity, "session": session, "message_count": len(messages), "compacted_count": count,
                       "messages_hash": message_hash(messages), "generation": generation, "journal": journal_cursor},
            "completeness": complete}


def _pi_active_branch(source, size):
    parents = {}
    leaf = None
    session = None
    with source.open("rb") as stream:
        while stream.tell() < size:
            line = stream.readline(size - stream.tell())
            if not line.endswith(b"\n"):
                break
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("type") == "session" and isinstance(record.get("id"), str):
                session = record["id"]
            if isinstance(record, dict) and "parentId" in record and isinstance(record.get("id"), str):
                leaf = record["id"]
                parents[leaf] = record["parentId"]
    active = set()
    current = leaf
    while isinstance(current, str) and current in parents and current not in active:
        active.add(current)
        current = parents[current]
    return active, leaf, session


def import_events(host, source, cursor=None, *, artifact_dir=None):
    """Normalize the visible messages of one host transcript.

    ``host`` is ``codex``, ``claude``, ``pi`` or ``jcode``. Returns
    ``{"events": [...], "cursor": {...},
    "completeness": {...}}``: normalized events in transcript order, the
    cursor to pass next time, and completeness diagnostics. The cursor
    identifies the file (device, inode, head hash) and the byte offset of
    its last complete line; an incomplete last line is not consumed, a
    rotated or truncated file is recorded as a missing interval — never
    silently restarted from zero as if complete. Each event's ``event_id``
    is derived from the host, the file identity and the line offset (or the
    host's own message id), so re-importing the same range inserts nothing.
    """
    if host not in SUPPORTED_HOSTS:
        raise ValueError(f"Unsupported host {host!r}; choose one of {', '.join(SUPPORTED_HOSTS)}")
    source = Path(source)
    if host == "jcode" and source.suffix == ".json":
        return _import_jcode_snapshot(source, cursor, artifact_dir)
    try:
        identity = _file_identity(source)
    except OSError as exc:
        raise ValueError(f"cannot read {host} transcript {source}: {exc}") from exc
    completeness = {"complete": True, "missing": [], "limitations": [], "skipped": {}}
    active, leaf = (None, None)
    branch_changed = False
    branch_switched = False
    seen = set(cursor.get("pi_seen", [])) if host == "pi" and isinstance(cursor, dict) else set()
    if host == "pi":
        try:
            active, leaf, session = _pi_active_branch(source, identity["size"])
        except OSError as exc:
            raise ValueError(f"cannot read pi transcript {source}: {exc}") from exc
        old_leaf = cursor.get("pi_leaf") if isinstance(cursor, dict) else None
        identity["pi_session"] = session
        if isinstance(cursor, dict) and (cursor.get("pi_session") != session
                                         or cursor.get("dev") != identity["dev"]
                                         or cursor.get("ino") != identity["ino"]):
            seen.clear()
        branch_switched = bool(old_leaf and old_leaf not in active)
        branch_changed = bool(branch_switched
                              or (isinstance(cursor, dict) and cursor.get("pi_branch_changed")))
        if branch_changed:
            completeness["complete"] = False
            completeness["limitations"].append("Pi changed branch; previously imported events remain in the context session")
    start = 0
    if isinstance(cursor, dict):
        same_file = (cursor.get("dev") == identity["dev"]
                     and cursor.get("ino") == identity["ino"]
                     and cursor.get("head") == identity["head"])
        if not same_file and cursor.get("dev") == identity["dev"] \
                and cursor.get("ino") == identity["ino"] and isinstance(cursor.get("size"), int) \
                and identity["size"] >= cursor["size"]:
            with source.open("rb") as handle:
                head = handle.read(min(cursor["size"], HEAD_BYTES))
            same_file = hashlib.sha256(head).hexdigest()[:16] == cursor.get("head")
        offset = cursor.get("offset")
        if same_file and isinstance(offset, int) and offset > 0:
            start = offset
            if identity["size"] < start:
                # Same file, shorter: the consumed tail is gone. Record the
                # missing interval and resume at the (new) end, never
                # pretending the gap was seen.
                completeness["missing"].append({"from": identity["size"], "to": start,
                                                 "reason": "truncated"})
                completeness["complete"] = False
                start = identity["size"]
        elif isinstance(offset, int) and offset > 0:
            # A different file at this source: everything after the old
            # cursor in the old file is an unknown interval. Import the new
            # file from zero, with the gap recorded.
            completeness["missing"].append({"from": offset, "to": None, "reason": "rotated"})
            completeness["complete"] = False
    if host == "pi" and branch_switched:
        start = 0
    parse = _PARSERS[host]
    measure_usage = _USAGE_MEASUREMENTS[host]
    events = []
    usage = None
    try:
        with source.open("rb") as handle:
            handle.seek(start)
            position = start
            for line in handle:
                if not line.endswith(b"\n"):
                    break  # an incomplete last line is not consumed
                end = position + len(line)
                if host == "pi" and end > identity["size"]:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    completeness["skipped"]["unparsed"] = \
                        completeness["skipped"].get("unparsed", 0) + 1
                    completeness["limitations"].append(f"unparsable line at byte {position}")
                    completeness["complete"] = False
                    position = end
                    continue
                if host == "pi" and active and isinstance(record, dict) and "parentId" in record \
                        and record.get("id") not in active:
                    completeness["skipped"]["inactive_branch"] = completeness["skipped"].get("inactive_branch", 0) + 1
                    position = end
                    continue
                record_id = record.get("id") if isinstance(record, dict) else None
                if host == "pi" and isinstance(record_id, str) and record_id in seen:
                    position = end
                    continue
                line_identity = ({**identity, "line_hash": hashlib.sha256(line).hexdigest()[:16]}
                                 if host in ("claude", "codex") else identity)
                event, reason = parse(record, line_identity, position, artifact_dir)
                measurement = measure_usage(record)
                if measurement is not None:
                    # Task 5: the newest usage telemetry of the imported range
                    # (numbers and sources only; byte counts never measure).
                    # The host-provided limit entries are sticky — a host that
                    # stated its window once keeps it until it states a new
                    # one; an event without the field is not a withdrawal —
                    # while the context size always follows the newest event.
                    for key in ("capacity_tokens", "compact_threshold_tokens"):
                        if measurement.get(key) is None:
                            measurement[key] = (usage or {}).get(key)
                    usage = {**measurement, "source_offset": position,
                             "measured_at": _timestamp(record.get("timestamp"))}
                if event is not None:
                    for item in event if isinstance(event, list) else [event]:
                        item["source_cursor"] = f"{source.name}:{position}"
                        events.append(item)
                    if host == "pi" and isinstance(record_id, str):
                        seen.add(record_id)
                elif reason:
                    completeness["skipped"][reason] = completeness["skipped"].get(reason, 0) + 1
                position = end
    except OSError as exc:
        raise ValueError(f"cannot read {host} transcript {source}: {exc}") from exc
    return {"events": events, "usage": usage,
            "cursor": {**identity, "offset": position, **({"pi_leaf": leaf, "pi_branch_changed": branch_changed, "pi_seen": sorted(seen)} if host == "pi" else {})},
            "completeness": completeness}


def ingest_spool(store):
    """Ingest the hook's prompt spool into the sessions' context events.

    Idempotent twice over: each spool file is read only past the consumed
    byte offset recorded in ``meta``, and every line becomes an event whose
    ``event_id`` (session-scoped) the store already dedupes. Never raises:
    a malformed line or an unknown session becomes a report entry.
    """
    contexts = ContextStore(store)
    report = {"sessions": 0, "appended": 0, "malformed": 0, "limitations": []}
    directory = store.root / "context" / "spool"
    if not directory.is_dir():
        return report
    for path in sorted(directory.glob("*.jsonl")):
        session_id = path.stem
        if contexts.session(session_id) is None:
            report["limitations"].append(f"spool for unknown session {session_id}")
            continue
        report["sessions"] += 1
        state = store.meta(f"context_spool:{session_id}") or {}
        offset = state.get("offset") or 0
        try:
            if path.stat().st_size < offset:
                # The spool was truncated or replaced: re-scan from zero;
                # event ids keep the re-ingest idempotent.
                report["limitations"].append(f"spool {path.name} truncated; re-scanned")
                offset = 0
            appended = malformed = 0
            with path.open("rb") as handle:
                handle.seek(offset)
                position = offset
                for line in handle:
                    if not line.endswith(b"\n"):
                        break  # an incomplete tail is not consumed
                    end = position + len(line)
                    try:
                        row = json.loads(line)
                    except ValueError:
                        row = None
                    if not isinstance(row, dict) \
                            or not isinstance(row.get("event_id"), str) \
                            or not isinstance(row.get("host"), str) \
                            or row.get("session_id") != session_id:
                        malformed += 1
                        position = end
                        continue
                    if row.get("record") == "host_compaction":
                        # The hook's post-compaction record (SessionStart with
                        # source compact, or Codex PostCompact): one durable
                        # host_compaction event, no payload text at all.
                        contexts.append_event(session_id, {
                            "kind": "host_compaction",
                            "event_id": f"{session_id}:{row['event_id']}",
                            "source": row["host"], "authority": False,
                            "timestamp": row.get("timestamp"),
                            "payload": {"via": "hook",
                                        "trigger": row.get("trigger")},
                            "source_cursor": f"spool:{position}"})
                        appended += 1
                        position = end
                        continue
                    if row.get("record") == "advice_shown":
                        # Task 5: the hook's own delivery memory (which advice
                        # boundary it already showed). Hook-local bookkeeping,
                        # never a context event — it must not count malformed.
                        position = end
                        continue
                    if not isinstance(row.get("prompt"), str):
                        malformed += 1
                        position = end
                        continue
                    prompt = redact_text(row["prompt"][:SPOOL_PROMPT_MAX])
                    contexts.append_event(session_id, {
                        "kind": "user_message",
                        "event_id": f"{session_id}:{row['event_id']}",
                        "source": row["host"], "authority": True,
                        "timestamp": row.get("timestamp"),
                        "payload": {"text": prompt, "direct": True, "via": "hook"},
                        "source_cursor": f"spool:{position}"})
                    appended += 1
                    position = end
        except OSError as exc:
            report["limitations"].append(f"spool {path.name} unreadable: {exc}")
            continue
        store.set_meta(f"context_spool:{session_id}",
                       {"offset": position, "ingested_at": time.time(),
                        "appended_total": (state.get("appended_total") or 0) + appended})
        report["appended"] += appended
        report["malformed"] += malformed
    return report


def compaction_pending(store) -> bool:
    """Whether the enrolled session's newest host_compaction event is newer
    than its last state_restored: the host compacted and the harness has not
    re-read its authoritative state since. The CLI prints the notice while
    this holds; `interactive state` clears it."""
    if not hasattr(store, "meta") or getattr(store, "db", None) is None:
        return False
    contexts = ContextStore(store)
    session = contexts.current_session()
    if session is None:
        return False
    session_id = session["session_id"]
    def last_seq(kind):
        row = store.db.execute(
            "SELECT MAX(seq) FROM context_events WHERE session_id=? AND kind=?",
            (session_id, kind)).fetchone()
        return row[0] or 0
    try:
        return last_seq("host_compaction") > last_seq("state_restored")
    except sqlite3.Error:
        return False


def compaction_reinjection_state(host, home=None):
    """Whether the host can re-inject the state block right after a
    compaction, and why not when it cannot.

    The protocol half is static, verified offline (see COMPACT_* above): both
    hosts fire SessionStart with source "compact" and accept additionalContext.
    The installation half is checked like ``prompt_hook_state``: a marked
    trypulacion SessionStart hook (either marker) whose matcher covers "compact" must be
    installed, otherwise re-injection is unsupported and compaction relies
    on the harness-command notice naming `interactive state`.
    """
    if host not in SUPPORTED_HOSTS:
        raise ValueError(f"Unsupported host {host!r}; choose one of {', '.join(SUPPORTED_HOSTS)}")
    if host in ("pi", "jcode"):
        return {"host": host, "supported": False, "version": None,
                "reason": "No compaction reinjection hook is installed; run interactive state after compaction.",
                "summary": f"unsupported ({host}: run interactive state after compaction)"}
    (path,) = [p for name, p in hook_files(claude=host == "claude", codex=host == "codex",
                                           home=home)]
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        document = {}
    hooks = document.get("hooks") if isinstance(document, dict) else None
    installed = False
    if isinstance(hooks, dict) and isinstance(hooks.get(COMPACT_SESSION_EVENT), list):
        for group in hooks[COMPACT_SESSION_EVENT]:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            if COMPACT_SOURCE not in str(group.get("matcher") or ""):
                continue
            for handler in group["hooks"]:
                command = handler.get("command") if isinstance(handler, dict) else None
                if isinstance(command, str) and is_marked(command):
                    installed = True
    protocol_reason = None
    version = None
    if host == "codex":
        version = CODEX_VERIFIED_VERSION
        protocol_reason = (f"SessionStart source compact carries additionalContext; the "
                           f"mid-turn {CODEX_POSTCOMPACT_EVENT} event exists but its output "
                           f"schema carries no additionalContext, so a mid-turn compaction "
                           f"relies on the harness-command notice")
    if not installed:
        return {"host": host, "supported": False, "version": version, "reason": (
            f"no marked trypulacion {COMPACT_SESSION_EVENT} hook covering {COMPACT_SOURCE} "
            f"is installed for {host}; compaction re-injection relies on the "
            f"harness-command notice — run `trypulacion interactive state` after every "
            f"compaction"),
            "summary": f"unsupported ({host}{f' {version}' if version else ''}: no marked "
                       f"{COMPACT_SESSION_EVENT} compact hook installed; the notice names "
                       f"`interactive state`)"}
    return {"host": host, "supported": True, "version": version,
            "reason": protocol_reason,
            "summary": f"supported ({host}{f' {version}' if version else ''}: "
                       + (protocol_reason or "SessionStart source compact re-injects the block")
                       + ")"}


def prompt_hook_state(host, home=None):
    """Whether the host's prompt-capture hook is installed and trusted.

    Marker-scoped like the installer's ownership rule (the reserved command
    prefix, never a substring mention). Claude Code runs settings-resident
    hooks without a separate trust grant; Codex runs hooks only after the
    user trusts them and exposes no trust state offline, so an installed
    Codex hook is reported as a limitation, never as proven capture.
    """
    if host not in SUPPORTED_HOSTS:
        raise ValueError(f"Unsupported host {host!r}; choose one of {', '.join(SUPPORTED_HOSTS)}")
    if host in ("pi", "jcode"):
        return {"host": host, "event": PROMPT_HOOK_EVENT, "installed": False, "trusted": False,
                "limitation": "Prompt capture is unavailable; import the transcript."}
    (path,) = [p for name, p in hook_files(claude=host == "claude", codex=host == "codex",
                                           home=home)]
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        document = {}
    hooks = document.get("hooks") if isinstance(document, dict) else None
    installed = False
    if isinstance(hooks, dict) and isinstance(hooks.get(PROMPT_HOOK_EVENT), list):
        for group in hooks[PROMPT_HOOK_EVENT]:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for handler in group["hooks"]:
                command = handler.get("command") if isinstance(handler, dict) else None
                if isinstance(command, str) and is_marked(command):
                    installed = True
    if not installed:
        return {"host": host, "event": PROMPT_HOOK_EVENT, "installed": False,
                "trusted": False,
                "limitation": (f"no marked trypulacion {PROMPT_HOOK_EVENT} hook is "
                               f"installed for {host}; user prompts reach the context "
                               f"session only through transcript import")}
    if host == "claude":
        return {"host": host, "event": PROMPT_HOOK_EVENT, "installed": True,
                "trusted": True, "limitation": None}
    return {"host": host, "event": PROMPT_HOOK_EVENT, "installed": True, "trusted": None,
            "limitation": (f"the {host} {PROMPT_HOOK_EVENT} hook is installed, but {host} runs "
                           f"hooks only after you trust them (/hooks) and the trust state is "
                           f"not exposed offline; prompt capture may not run")}
