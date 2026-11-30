"""Durable interactive sessions and controller context events (Stage 5, 2a).

After every host compaction the harness re-injects authoritative controller
state, and that state must come from durable records, never from the compacted
summary. This module is those records: one :class:`ContextStore` over the
existing SQLite store (:mod:`agent_harness.store`), holding versioned
``context_sessions`` and ``context_events`` tables added by an additive,
idempotent migration, a JSONL recovery mirror in the store's existing pattern,
and the one controller entry point :func:`controller_event`.

Scope (spec s5-task2a-events.md): controller lifecycle events only — worker
calls, loops, reviews, accepted stages, pauses, approvals. Host transcript
import and the bounded hook are Task 2b and live elsewhere. Calls not linked
to an enrolled session append nothing, so a manager who never runs
``interactive session start`` sees no behavior change at all.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

from .folder import repository_identity  # re-exported for identity derivation

#: A name CONTAINING any of these parts marks a credential (6d: moved from
#: manager_profile, which owns credential DETECTION for profiles while this
#: module owns the redaction rule both apply — one source, and context no
#: longer imports manager_profile, breaking the context ↔ manager_profile ↔
#: memory import cycle).
CREDENTIAL_NAME_PART_RE = re.compile(
    r"(?i)key|token|secret|password|passwd|credential|auth")

#: Bump when the context schema below changes; the value lives in ``meta``.
CONTEXT_SCHEMA_VERSION = 1

#: The meta key holding :data:`CONTEXT_SCHEMA_VERSION`.
SCHEMA_VERSION_META = "context_schema_version"

#: The meta key naming the runtime's currently enrolled interactive session.
ACTIVE_SESSION_META = "context_active_session"
#: The meta prefix holding each session's last recommended compaction boundary
#: (context_policy.advice writes it); mirrored to the JSONL like the pointer.
ADVICE_META_KEY = "context_advised:"
#: The LIKE pattern for the prefix above (its trailing colon included).
ADVICE_META_PREFIX_ESCAPED = ADVICE_META_KEY + "%"

#: The JSONL recovery mirror, in the store's existing events.jsonl pattern.
MIRROR_NAME = "context_events.jsonl"

#: Meta key holding the mirror cursor (the per-mirror fast path): the max
#: mirrored session/event rowids, the mirror's byte size after the last
#: export, and the last mirrored active-session pointer. A mirror that no
#: longer matches it (damaged, truncated, grown by a crashed export, or a
#: first run) makes export reconcile the whole file instead (2b carry-over:
#: export used to re-read every row on every append).
MIRROR_CURSOR_META = "context_mirror_cursor"

#: Marker a payload value carrying a credential is replaced with.
REDACTED = "[redacted]"


def _safe_session_component(session_id) -> str:
    """The session id as a filename-safe path component (the store only ever
    generates hex ids, but the paths never trust that)."""
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(session_id))


def state_path(store, session_id, snapshot_id) -> Path:
    """One persisted state snapshot's file under ``<runtime>/context/state/``
    (6d: moved from restore — this module owns the context storage layout,
    so persistence no longer reaches back into the module that renders)."""
    return Path(store.root) / "context" / "state" / _safe_session_component(session_id) / f"{snapshot_id}.json"


def current_path(store, session_id) -> Path:
    """The hook's state file: the newest snapshot's rendered block."""
    return Path(store.root) / "context" / "state" / _safe_session_component(session_id) / "current.txt"


def coverage_path(store, session_id) -> Path:
    """The coverage sidecar beside the state file (current.json): what the
    block covers, for the hook's captured-requests listing."""
    return Path(store.root) / "context" / "state" / _safe_session_component(session_id) / "current.json"

#: A ``NAME=value`` assignment inside free text (2b: imported message text
#: fields must lose credential VALUES the same way structured fields do).
#: The value half stops at whitespace or a list separator, and quoted values
#: keep their quotes out of the redaction.
ASSIGNMENT_RE = re.compile(r"(?i)\b([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)")

# Additive and idempotent, like every CREATE in Store.__init__: an older
# database simply gains the tables, and re-running changes nothing.
CONTEXT_SCHEMA_SQL = f"""
  CREATE TABLE IF NOT EXISTS context_sessions (
    session_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    job_id TEXT,
    host TEXT NOT NULL,
    host_session_id TEXT NOT NULL,
    repository_id TEXT,
    worktree TEXT,
    branch TEXT,
    head TEXT,
    profile_hash TEXT,
    owner_generation INTEGER,
    state TEXT NOT NULL,
    created_at REAL NOT NULL
  );
  CREATE INDEX IF NOT EXISTS context_sessions_identity
    ON context_sessions(host, host_session_id);
  CREATE TABLE IF NOT EXISTS context_events (
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    job_id TEXT,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    source_cursor TEXT,
    authority INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    payload TEXT,
    artifact_ref TEXT,
    PRIMARY KEY (session_id, seq)
  );
  CREATE UNIQUE INDEX IF NOT EXISTS context_events_event_id ON context_events(event_id);
  CREATE TABLE IF NOT EXISTS context_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    record TEXT NOT NULL
  );
  CREATE INDEX IF NOT EXISTS context_snapshots_session
    ON context_snapshots(session_id, created_at);
"""

#: Session-record fields, the plan's record table order.
SESSION_FIELDS = ("schema_version", "session_id", "job_id", "host", "host_session_id",
                  "repository_id", "worktree", "branch", "head", "profile_hash",
                  "owner_generation", "state")

#: The context_sessions columns, in table order (what ``SELECT *`` returns).
SESSION_COLUMNS = ("session_id", "schema_version", "job_id", "host", "host_session_id",
                   "repository_id", "worktree", "branch", "head", "profile_hash",
                   "owner_generation", "state", "created_at")

#: The context_events columns, in table order (what ``SELECT *`` returns).
EVENT_COLUMNS = ("session_id", "seq", "schema_version", "event_id", "job_id", "kind",
                 "source", "source_cursor", "authority", "timestamp", "payload",
                 "artifact_ref")

#: The explicit override pair: AGENT_MANAGER_SESSION_ID names the session
#: and AGENT_MANAGER_HOST its host ("unknown" when the host is not named).
#: It outranks every host-specific variable below.
EXPLICIT_SESSION_ID_ENV = "AGENT_MANAGER_SESSION_ID"
HOST_ENV = "AGENT_MANAGER_HOST"

#: Each host-specific session-id variable is paired with its own host, in
#: precedence order within a host. Claude Code exports CLAUDE_CODE_SESSION_ID
#: (observed in a real Claude Code shell); CLAUDE_SESSION_ID is kept only as
#: a secondary alias. Codex names CODEX_SESSION_ID, and CODEX_THREAD_ID the
#: same way for thread-scoped sessions. A host flag like CLAUDECODE is NOT an
#: identity: it is inherited by managers launched from inside that host, so
#: it must never relabel another host's session id.
SESSION_ID_HOSTS = (("CLAUDE_CODE_SESSION_ID", "claude"),
                    ("CLAUDE_SESSION_ID", "claude"),
                    ("CODEX_SESSION_ID", "codex"),
                    ("CODEX_THREAD_ID", "codex"))

#: Every environment variable derive_identity reads; tests neutralize exactly
#: these to stay hermetic in a host shell.
IDENTITY_ENV_KEYS = (EXPLICIT_SESSION_ID_ENV, HOST_ENV,
                     *(name for name, _ in SESSION_ID_HOSTS))


def redact_payload(payload):
    """`payload` with every credential-named field's value replaced.

    Uses this module's rule (:data:`CREDENTIAL_NAME_PART_RE`, manager_profile's
    credential detection too): a name CONTAINING key/token/secret/
    password/passwd/credential/auth marks a credential field, whatever its
    value looks like — values are references or secrets alike, and a secret
    value never reaches storage. A credential-named key loses its WHOLE
    value, dict or list subtree included (2b carry-over: redacting only the
    scalar leaves would keep a non-credential sibling like
    ``{"api_token": ..., "note": "also secret"}`` visible). Every other
    value passes through unchanged, with nested dicts and lists walked.
    """
    if isinstance(payload, dict):
        return {key: (REDACTED if isinstance(key, str) and CREDENTIAL_NAME_PART_RE.search(key)
                      else redact_payload(value))
                for key, value in payload.items()}
    if isinstance(payload, list):
        return [redact_payload(item) for item in payload]
    return payload


def redact_text(text):
    """`text` with every ``NAME=value`` assignment of a credential NAME
    redacted, imported message text included (2b).

    Only assignments count: a credential name in prose, a URL or an ordinary
    ``COUNT=3`` passes through untouched.
    """
    if not isinstance(text, str):
        return text

    def replace(match):
        name = match.group(1)
        return f"{name}=[redacted]" if CREDENTIAL_NAME_PART_RE.search(name) else match.group(0)

    return ASSIGNMENT_RE.sub(replace, text)


def derive_identity(env=None):
    """The current host session identity from the environment, or None.

    Each host-specific session-id variable carries its own host (a Codex
    manager launched from inside a Claude session stays "codex" despite an
    inherited CLAUDECODE), and the explicit ``AGENT_MANAGER_SESSION_ID`` —
    with ``AGENT_MANAGER_HOST`` naming its host, else "unknown" — outranks
    them all. Session ids of BOTH hosts at once are ambiguous: None unless
    ``AGENT_MANAGER_HOST`` settles which host's id applies, so the caller
    passes the identity explicitly instead of derivation guessing. None also
    when nothing names a session at all — a host flag alone is not an
    identity.
    """
    env = os.environ if env is None else env
    explicit = env.get(EXPLICIT_SESSION_ID_ENV)
    if explicit:
        return {"host": env.get(HOST_ENV) or "unknown", "host_session_id": explicit}
    found = [(env[name], host) for name, host in SESSION_ID_HOSTS if env.get(name)]
    hosts = {host for _, host in found}
    if not hosts:
        return None
    if len(hosts) > 1:
        # Both hosts' ids: AGENT_MANAGER_HOST picks whose id applies; without
        # it the environment is ambiguous and the caller must say.
        chosen = env.get(HOST_ENV)
        found = [pair for pair in found if pair[1] == chosen] if chosen else []
        if not found:
            return None
    session_id, host = found[0]
    return {"host": host, "host_session_id": session_id}


def short(value, limit=300):
    """A payload-safe short status string: IDs and brief reasons, never output."""
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _session_record(row):
    """A session row (table order) as the record dict (record-table fields)."""
    return dict(zip(SESSION_COLUMNS, row))


def _event_record(row):
    record = dict(zip(EVENT_COLUMNS, row))
    record["authority"] = bool(record["authority"])
    record["payload"] = (json.loads(record["payload"])
                         if record["payload"] is not None else None)
    return record


def _maintenance_mirror(store, after_id=0, *, skip=()):
    """``(seq, encoded line)`` for task-log rows above `after_id` (`skip` holds
    seqs the mirror already carries, for the reconcile path). Deferred import:
    maintenance imports this module, so it is touched only inside functions."""
    from .maintenance import task_mirror_lines
    return [(seq, line) for seq, line in task_mirror_lines(store, after_id)
            if seq not in skip]


class ContextStore:
    """Sessions and events over one existing :class:`agent_harness.store.Store`.

    The store owns durability (SQLite authoritative, JSONL a replayable
    export); this class owns the context schema, per-session strictly
    increasing ``seq`` assignment inside the insert transaction, event
    idempotency by ``event_id``, and the immutable snapshot export the
    maintenance path (Task 3) reads.
    """

    def __init__(self, store):
        self.store = store

    # -- schema ---------------------------------------------------------

    def ensure_schema(self):
        """Create the context tables when missing (idempotent) and record the
        schema version in ``meta``. Called by Store.__init__; safe to repeat."""
        with self.store.db:
            self.store.db.executescript(CONTEXT_SCHEMA_SQL)
        if self.store.meta(SCHEMA_VERSION_META) != CONTEXT_SCHEMA_VERSION:
            self.store.set_meta(SCHEMA_VERSION_META, CONTEXT_SCHEMA_VERSION)
        return CONTEXT_SCHEMA_VERSION

    # -- sessions -------------------------------------------------------

    def open_session(self, identity: dict) -> dict:
        """Enroll (or return) the interactive session for one host identity.

        Idempotent per host session identity (``host`` + ``host_session_id``):
        re-opening returns the existing session unchanged. Opening a different
        identity creates a new session, and the runtime's current-session
        pointer moves to it.
        """
        host, host_session_id = identity.get("host"), identity.get("host_session_id")
        if not isinstance(host, str) or not host.strip() \
                or not isinstance(host_session_id, str) or not host_session_id.strip():
            raise ValueError("A session identity needs a host and a host_session_id")
        row = self.store.db.execute(
            "SELECT * FROM context_sessions WHERE host=? AND host_session_id=?"
            " ORDER BY created_at, session_id LIMIT 1", (host, host_session_id)).fetchone()
        if row is not None:
            self._point_at(row[0])
            self._write_enrollment(_session_record(row))
            return _session_record(row)
        session = {"schema_version": CONTEXT_SCHEMA_VERSION,
                   "session_id": uuid.uuid4().hex[:12], "job_id": identity.get("job_id"),
                   "host": host, "host_session_id": host_session_id,
                   "repository_id": identity.get("repository_id"),
                   "worktree": identity.get("worktree"), "branch": identity.get("branch"),
                   "head": identity.get("head"), "profile_hash": identity.get("profile_hash"),
                   "owner_generation": identity.get("owner_generation", 0),
                   "state": "active", "created_at": time.time()}
        with self.store.db:
            record = {**session, "created_at": session["created_at"]}
            self.store.db.execute(
                f"INSERT INTO context_sessions ({','.join(SESSION_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(SESSION_COLUMNS))})",
                [record[column] for column in SESSION_COLUMNS])
        self._point_at(session["session_id"])
        self._write_enrollment(session)
        self.export()
        return session

    def _write_enrollment(self, session):
        """Leave the plain-file enrollment marker the standalone hook reads
        (2b): no SQLite for the hook, just one JSON file per worktree under
        controller storage. The key is the session's ``worktree``, which the
        CLI derives as the repository ROOT — exactly what Folder.lock keys
        and the hook's ``repo_root(cwd)`` hash look up, so a session started
        from any subdirectory is found from every other path of the same
        repository. Re-enrollment of the same worktree under a newer session
        overwrites it, matching the current-session pointer."""
        worktree = session.get("worktree")
        if not isinstance(worktree, str) or not worktree:
            return
        key = hashlib.sha256(worktree.encode()).hexdigest()[:16]
        path = self.store.root / "context" / "enrolled" / f"{key}.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            marker = {"session_id": session["session_id"], "host": session["host"],
                      "host_session_id": session["host_session_id"], "worktree": worktree,
                      "repository_id": session.get("repository_id")}
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(marker) + "\n", encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            pass  # the marker is a capture aid, never a failure of enrollment

    def _point_at(self, session_id):
        self.store.set_meta(ACTIVE_SESSION_META, session_id)

    def session(self, session_id):
        row = self.store.db.execute(
            "SELECT * FROM context_sessions WHERE session_id=?", (session_id,)).fetchone()
        return _session_record(row) if row else None

    def current_session(self):
        """The runtime's enrolled interactive session, or None (nothing is
        ever appended without one)."""
        session_id = self.store.meta(ACTIVE_SESSION_META)
        return self.session(session_id) if session_id else None

    # -- events ---------------------------------------------------------

    def append_event(self, session_id: str, event: dict) -> int:
        """Append one event; returns its ``seq``.

        ``seq`` is per-session, strictly increasing, and assigned inside the
        same transaction as the insert. Idempotent by ``event_id``: a repeat
        returns the original ``seq`` and inserts nothing. Payloads are
        redacted before storage; ``source`` defaults to the controller with
        ``authority`` true (host-imported events, Task 2b, pass their own).
        """
        kind = event.get("kind")
        if not isinstance(kind, str) or not kind:
            raise ValueError("A context event needs a kind")
        if self.session(session_id) is None:
            raise ValueError(f"Unknown context session {session_id}")
        source = event.get("source", "controller")
        event_id = event.get("event_id") or f"{session_id}:{kind}:{uuid.uuid4().hex[:12]}"
        payload = redact_payload(event.get("payload"))
        with self.store.db:
            existing = self.store.db.execute(
                "SELECT seq FROM context_events WHERE event_id=?", (event_id,)).fetchone()
            if existing is not None:
                return existing[0]
            # Two writers now exist beside the controller (2b adds spool
            # ingest), so the check above can lose a race. The unique
            # event_id index is the authority: catch its IntegrityError and
            # return the existing row's seq (or retry the next free seq when
            # the race was over seq instead).
            for attempt in range(5):
                last = self.store.db.execute(
                    "SELECT seq FROM context_events WHERE session_id=?"
                    " ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
                seq = last[0] + 1 if last else 1
                try:
                    self.store.db.execute(
                        f"INSERT INTO context_events ({','.join(EVENT_COLUMNS)}) "
                        f"VALUES ({','.join('?' * len(EVENT_COLUMNS))})",
                        (session_id, seq, CONTEXT_SCHEMA_VERSION, event_id, event.get("job_id"), kind,
                         source, event.get("source_cursor"), bool(event.get("authority", True)),
                         event.get("timestamp") or time.time(),
                         json.dumps(payload) if payload is not None else None,
                         event.get("artifact_ref")))
                    break
                except sqlite3.IntegrityError:
                    winner = self._committed_seq(event_id)
                    if winner is not None:
                        return winner
                    if attempt == 4:
                        raise
        self.export()
        return seq

    def _committed_seq(self, event_id):
        """The seq a CONCURRENT writer already committed for `event_id`.

        Ends this connection's stale read snapshot first (rollback of the
        failed write), so the lookup sees the other writer's commit; None
        when the race was over the seq slot, not the event_id."""
        try:
            self.store.db.rollback()
        except sqlite3.Error:
            pass
        row = self.store.db.execute(
            "SELECT seq FROM context_events WHERE event_id=?", (event_id,)).fetchone()
        return row[0] if row is not None else None

    def events_after(self, session_id: str, seq: int, limit: int) -> list:
        """The session's events with ``seq`` greater than `seq`, in order,
        at most `limit` of them."""
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("The event limit must be a positive whole number")
        rows = self.store.db.execute(
            "SELECT * FROM context_events WHERE session_id=? AND seq>? "
            "ORDER BY seq LIMIT ?", (session_id, seq, limit)).fetchall()
        return [_event_record(row) for row in rows]

    def event_stats(self, session_id: str) -> dict:
        """`{"events": count, "last_seq": seq}` for `session status`."""
        row = self.store.db.execute(
            "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM context_events WHERE session_id=?",
            (session_id,)).fetchone()
        return {"events": row[0], "last_seq": row[1] or None}

    # -- state snapshots (Task 4) ----------------------------------------

    def save_snapshot(self, snapshot: dict, created_at=None) -> dict:
        """Persist one state snapshot record: the additive ``context_snapshots``
        row, the full JSON under ``<runtime>/context/state/<session>/`` and
        the JSONL mirror. Returns the record with the storage metadata
        ``created_at`` and ``path`` attached (they are never record fields
        and never part of the digest). Idempotent per ``snapshot_id``."""
        snapshot_id = snapshot.get("snapshot_id")
        session_id = snapshot.get("session_id")
        if not isinstance(snapshot_id, str) or not snapshot_id \
                or not isinstance(session_id, str) or self.session(session_id) is None:
            raise ValueError("A state snapshot needs a snapshot_id and a known session_id")
        stamp = created_at if isinstance(created_at, (int, float)) else time.time()
        record = dict(snapshot)
        with self.store.db:
            self.store.db.execute(
                "INSERT OR REPLACE INTO context_snapshots VALUES (?,?,?,?)",
                (snapshot_id, session_id, stamp, json.dumps(record, sort_keys=True)))
        path = state_path(self.store, session_id, snapshot_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                                 encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            pass  # the row and the mirror remain authoritative for recovery
        self.export()
        return {**record, "created_at": stamp, "path": str(path)}

    def _snapshot_record(self, row):
        record = json.loads(row[3])
        return {**record, "created_at": row[2],
                "path": str(state_path(self.store, row[1], row[0]))}

    def latest_snapshot(self, session_id: str):
        """The session's newest persisted state snapshot (with ``created_at``
        and ``path``), or None."""
        row = self.store.db.execute(
            "SELECT snapshot_id, session_id, created_at, record FROM context_snapshots "
            "WHERE session_id=? ORDER BY created_at DESC, snapshot_id LIMIT 1",
            (session_id,)).fetchone()
        return self._snapshot_record(row) if row else None

    # -- exports --------------------------------------------------------

    def snapshot_input(self, session_id: str, through_seq: int) -> Path:
        """An immutable JSONL export of the events through `through_seq`.

        Written under controller storage, content-addressed by digest, so the
        same input always yields the same path and a later event never leaks
        into an existing snapshot (Task 3's maintenance input).
        """
        if self.session(session_id) is None:
            raise ValueError(f"Unknown context session {session_id}")
        events = self.store.db.execute(
            "SELECT * FROM context_events WHERE session_id=? AND seq<=? ORDER BY seq",
            (session_id, through_seq)).fetchall()
        content = "".join(json.dumps(_event_record(row), sort_keys=True) + "\n"
                          for row in events)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        # The filename carries the session id: keep it to filename-safe
        # characters even though the store only ever generates hex ids.
        safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in session_id)
        path = (self.store.root / "context" / "snapshots"
                / f"{safe_id}-{through_seq:012d}-{digest}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, path)
        return path

    def export(self):
        """Mirror sessions and events to the JSONL recovery file.

        Fast path (2b carry-over): while the mirror still matches the
        per-mirror cursor recorded in ``meta`` — same byte count, so nothing
        truncated it and no crashed export left a partial tail — only rows
        with a rowid above the cursor are selected and appended, never the
        whole table. Any mismatch falls back to the full reconciliation:
        recover an interrupted tail under an exclusive flock, then append
        exactly the rows the file does not already carry (sessions by
        session_id, events by event_id). The active-session pointer is
        mirrored as its own record so ``rebuild_from_jsonl`` restores it.
        """
        path = self.store.root / MIRROR_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            cursor = self.store.meta(MIRROR_CURSOR_META)
            if isinstance(cursor, dict) and path.stat().st_size == cursor.get("mirror_bytes"):
                self._export_fast(out, cursor)
            else:
                self._export_reconcile(out)
    def _mirror_line(self, record):
        return (json.dumps(record, sort_keys=True) + "\n").encode()

    def _advised_boundaries(self):
        """The last recommended boundary per session (meta rows), the state
        `rebuild_from_jsonl` must restore like the active-session pointer
        (Task 5 carry-over, Task 6a round): ``{session_id: meta value}``."""
        advised = {}
        try:
            rows = self.store.db.execute(
                "SELECT key, value FROM meta WHERE key LIKE ?",
                (ADVICE_META_PREFIX_ESCAPED,)).fetchall()
        except Exception:
            return advised
        for key, value in rows or []:
            sid = str(key)[len(ADVICE_META_KEY):]
            try:
                record = json.loads(value)
            except (ValueError, TypeError):
                continue
            if isinstance(record, dict) and isinstance(record.get("boundary_event_id"), str):
                advised[sid] = record
        return advised

    def _export_fast(self, out, cursor):
        session_rowid = max(int(cursor.get("session_rowid") or 0), 0)
        event_rowid = max(int(cursor.get("event_rowid") or 0), 0)
        snapshot_rowid = max(int(cursor.get("snapshot_rowid") or 0), 0)
        sessions = self.store.db.execute(
            "SELECT * FROM context_sessions WHERE rowid>? ORDER BY rowid",
            (session_rowid,)).fetchall()
        events = self.store.db.execute(
            "SELECT * FROM context_events WHERE rowid>? ORDER BY rowid",
            (event_rowid,)).fetchall()
        for row in sessions:
            out.write(self._mirror_line({"record": "session", **_session_record(row)}))
        # SELECT * carries no rowid, so the maxima come from the table itself.
        if sessions:
            session_rowid = self.store.db.execute(
                "SELECT COALESCE(MAX(rowid), ?) FROM context_sessions",
                (session_rowid,)).fetchone()[0]
        for row in events:
            out.write(self._mirror_line({"record": "event", **_event_record(row)}))
        if events:
            event_rowid = self.store.db.execute(
                "SELECT COALESCE(MAX(rowid), ?) FROM context_events",
                (event_rowid,)).fetchone()[0]
        # 4: state snapshots mirror the same way, keyed by rowid.
        snapshots = self.store.db.execute(
            "SELECT snapshot_id, session_id, created_at, record FROM context_snapshots "
            "WHERE rowid>? ORDER BY rowid", (snapshot_rowid,)).fetchall()
        for row in snapshots:
            out.write(self._mirror_line({"record": "snapshot", "snapshot_id": row[0],
                                         "session_id": row[1], "created_at": row[2],
                                         **json.loads(row[3])}))
        if snapshots:
            snapshot_rowid = self.store.db.execute(
                "SELECT COALESCE(MAX(rowid), ?) FROM context_snapshots",
                (snapshot_rowid,)).fetchone()[0]
        # 3b: maintenance task records mirror the same way, keyed by their
        # append-only log seq (a task row is mutable; the log is not).
        task_cursor = max(int(cursor.get("task_log_rowid") or 0), 0)
        task_lines = _maintenance_mirror(self.store, task_cursor)
        for _, line in task_lines:
            out.write(line)
        if task_lines:
            task_cursor = max(seq for seq, _ in task_lines)
        pointer = self.store.meta(ACTIVE_SESSION_META)
        if pointer != cursor.get("pointer"):
            out.write(self._mirror_line({"record": "pointer", "session_id": pointer}))
        advised = self._advised_boundaries()
        advice_digest = hashlib.sha256(json.dumps(advised, sort_keys=True)
                                       .encode()).hexdigest()
        if advice_digest != cursor.get("advice_digest"):
            for sid, record in sorted(advised.items()):
                out.write(self._mirror_line({"record": "advice", "session_id": sid,
                                             "boundary_event_id": record["boundary_event_id"],
                                             "action": record.get("action"),
                                             "decided_at": record.get("decided_at")}))
        out.flush()
        os.fsync(out.fileno())
        self._save_mirror_cursor(out, session_rowid, event_rowid, pointer, task_cursor,
                                 advice_digest=advice_digest)

    def _export_reconcile(self, out):
        out.seek(0)
        sessions, events, task_seqs, mutations, valid_end, pointer = set(), set(), set(), set(), 0, None
        snapshots = set()
        advised_seen = {}
        for line in out:
            try:
                row = json.loads(line)
                if not line.endswith(b"\n"):
                    break
            except ValueError:
                break
            if not isinstance(row, dict):
                break
            if row.get("record") == "session" and row.get("session_id"):
                sessions.add(row["session_id"])
            elif row.get("record") == "event" and row.get("event_id"):
                events.add(row["event_id"])
            elif row.get("record") == "snapshot" and row.get("snapshot_id"):
                snapshots.add(row["snapshot_id"])
            elif row.get("record") == "maintenance_task" and isinstance(row.get("seq"), int):
                task_seqs.add(row["seq"])
            elif row.get("record") == "maintenance_mutation" and isinstance(row.get("seq"), int):
                mutations.add(row["seq"])
            elif row.get("record") == "pointer" and isinstance(row.get("session_id"), str):
                pointer = row["session_id"]
            elif row.get("record") == "advice" and isinstance(row.get("session_id"), str) \
                    and isinstance(row.get("boundary_event_id"), str):
                advised_seen[row["session_id"]] = row["boundary_event_id"]
            else:
                break
            valid_end = out.tell()
        out.truncate(valid_end)
        out.seek(valid_end)
        for row in self.store.db.execute(
                "SELECT * FROM context_sessions ORDER BY created_at"):
            if row[0] not in sessions:  # session_id, in table order
                out.write(self._mirror_line({"record": "session", **_session_record(row)}))
        for row in self.store.db.execute("SELECT * FROM context_events ORDER BY rowid"):
            record = _event_record(row)
            if record["event_id"] not in events:
                out.write(self._mirror_line({"record": "event", **record}))
        for row in self.store.db.execute(
                "SELECT snapshot_id, session_id, created_at, record FROM context_snapshots "
                "ORDER BY rowid"):
            line = json.loads(row[3])
            if row[0] not in snapshots:
                out.write(self._mirror_line({"record": "snapshot", "snapshot_id": row[0],
                                             "session_id": row[1], "created_at": row[2],
                                             **line}))
        task_lines = _maintenance_mirror(self.store, 0, skip=task_seqs | mutations)
        for _, line in task_lines:
            out.write(line)
        active = self.store.meta(ACTIVE_SESSION_META)
        if active != pointer:
            out.write(self._mirror_line({"record": "pointer", "session_id": active}))
        advised = self._advised_boundaries()
        advice_digest = hashlib.sha256(json.dumps(advised, sort_keys=True)
                                       .encode()).hexdigest()
        if {sid: record["boundary_event_id"] for sid, record in advised.items()} != advised_seen:
            for sid, record in sorted(advised.items()):
                out.write(self._mirror_line({"record": "advice", "session_id": sid,
                                             "boundary_event_id": record["boundary_event_id"],
                                             "action": record.get("action"),
                                             "decided_at": record.get("decided_at")}))
        out.flush()
        os.fsync(out.fileno())
        session_rowid = self.store.db.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM context_sessions").fetchone()[0]
        event_rowid = self.store.db.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM context_events").fetchone()[0]
        snapshot_rowid = self.store.db.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM context_snapshots").fetchone()[0]
        from .maintenance import max_task_log_id
        self._save_mirror_cursor(out, session_rowid, event_rowid, active,
                                 max_task_log_id(self.store), snapshot_rowid,
                                 advice_digest=advice_digest)

    def _save_mirror_cursor(self, out, session_rowid, event_rowid, pointer,
                            task_log_rowid=None, snapshot_rowid=None, advice_digest=None):
        self.store.set_meta(MIRROR_CURSOR_META,
                            {"session_rowid": session_rowid, "event_rowid": event_rowid,
                             "task_log_rowid": task_log_rowid or 0,
                             "snapshot_rowid": snapshot_rowid or 0,
                             "mirror_bytes": out.tell(), "pointer": pointer,
                             "advice_digest": advice_digest})

    def rebuild_from_jsonl(self) -> dict:
        """Rebuild database rows from the JSONL mirror after damage.

        Reconciles idempotently: a session line re-creates only a missing
        session row (by session_id), an event line only a missing event (by
        event_id), keeping the recorded ``seq`` when it is free and taking
        the next free one when it is not.
        """
        path = self.store.root / MIRROR_NAME
        if not path.exists():
            return {"sessions": 0, "events": 0}
        rebuilt = {"sessions": 0, "events": 0, "maintenance_tasks": 0, "snapshots": 0,
                   "advice": 0}
        # Rows come back under fresh rowids, so the mirror cursor (if it
        # survived) describes a database that no longer exists: invalidate
        # it and let the next export reconcile the whole file once.
        self.store.set_meta(MIRROR_CURSOR_META, None)
        pointer = None
        advised = {}
        task_lines = []
        with self.store.db:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("record") in ("maintenance_task", "maintenance_mutation") \
                        and row.get("task_id") and isinstance(row.get("seq"), int):
                    task_lines.append(row)  # replayed after the scan below
                if row.get("record") == "session" and row.get("session_id"):
                    if self.store.db.execute("SELECT 1 FROM context_sessions WHERE session_id=?",
                                             (row["session_id"],)).fetchone() is None:
                        values = [row.get(column) for column in SESSION_COLUMNS]
                        self.store.db.execute(
                            f"INSERT INTO context_sessions ({','.join(SESSION_COLUMNS)}) "
                            f"VALUES ({','.join('?' * len(SESSION_COLUMNS))})", values)
                        rebuilt["sessions"] += 1
                elif row.get("record") == "pointer" and isinstance(row.get("session_id"), str):
                    pointer = row["session_id"]  # the last pointer line wins
                elif row.get("record") == "advice" and isinstance(row.get("session_id"), str) \
                        and isinstance(row.get("boundary_event_id"), str):
                    advised[row["session_id"]] = row  # the last advice line wins
                elif row.get("record") == "snapshot" and row.get("snapshot_id"):
                    if self.store.db.execute(
                            "SELECT 1 FROM context_snapshots WHERE snapshot_id=?",
                            (row["snapshot_id"],)).fetchone() is None:
                        record = {key: row.get(key) for key in row
                                  if key not in ("record", "created_at", "path")}
                        self.store.db.execute(
                            "INSERT INTO context_snapshots VALUES (?,?,?,?)",
                            (row["snapshot_id"], row.get("session_id"),
                             row.get("created_at") or time.time(),
                             json.dumps(record, sort_keys=True)))
                        rebuilt["snapshots"] += 1
                elif row.get("record") == "event" and row.get("event_id"):
                    if self.store.db.execute("SELECT 1 FROM context_events WHERE event_id=?",
                                             (row["event_id"],)).fetchone() is not None:
                        continue
                    session_id, seq = row.get("session_id"), row.get("seq")
                    if not isinstance(seq, int) or self.store.db.execute(
                            "SELECT 1 FROM context_events WHERE session_id=? AND seq=?",
                            (session_id, seq)).fetchone() is not None:
                        last = self.store.db.execute(
                            "SELECT seq FROM context_events WHERE session_id=?"
                            " ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
                        seq = last[0] + 1 if last else 1
                    self.store.db.execute(
                        f"INSERT INTO context_events ({','.join(EVENT_COLUMNS)}) "
                        f"VALUES ({','.join('?' * len(EVENT_COLUMNS))})",
                        (session_id, seq, row.get("schema_version", CONTEXT_SCHEMA_VERSION),
                         row["event_id"], row.get("job_id"), row.get("kind"),
                         row.get("source", "controller"), row.get("source_cursor"),
                         bool(row.get("authority", True)), row.get("timestamp") or time.time(),
                         json.dumps(row["payload"]) if row.get("payload") is not None else None,
                         row.get("artifact_ref")))
                    rebuilt["events"] += 1
            if task_lines:
                from .maintenance import rebuild_tasks
                rebuilt["maintenance_tasks"] = rebuild_tasks(self.store, task_lines)
        # 2b carry-over: the active-session pointer is part of the recovered
        # state. A pointer naming a session the mirror really rebuilt (or
        # still holds) restores it; anything else clears it, so the caller
        # re-enrols idempotently instead of pointing at nothing.
        if pointer is not None:
            known = self.store.db.execute(
                "SELECT 1 FROM context_sessions WHERE session_id=?", (pointer,)).fetchone()
            self.store.set_meta(ACTIVE_SESSION_META, pointer if known else None)
        # The last recommended boundary per session restores the same way
        # (Task 5 carry-over, Task 6a round): only for sessions the mirror
        # really holds, so a stale line never points at nothing.
        for sid, row in advised.items():
            known = self.store.db.execute(
                "SELECT 1 FROM context_sessions WHERE session_id=?", (sid,)).fetchone()
            if known:
                self.store.set_meta(
                    ADVICE_META_KEY + sid,
                    {"boundary_event_id": row["boundary_event_id"],
                     "action": row.get("action"),
                     "decided_at": row.get("decided_at")})
                rebuilt["advice"] += 1
        return rebuilt


def controller_event(store, kind, *, subject=None, job_id=None, payload=None,
                     artifact_ref=None, source_cursor=None):
    """Append one controller lifecycle event to the enrolled session.

    The single controller entry point (spec 2a #4): when the runtime has an
    enrolled interactive session, the event is appended with
    ``source="controller"``, ``authority=true`` and a deterministic
    ``event_id`` (``<session>:<kind>:<subject>``), so a crash-replayed
    emission reconciles by event_id instead of duplicating. Payloads carry
    IDs and short status only; large output is referenced by ``artifact_ref``,
    never copied. Without an enrolled session — or on a store without the
    context schema (a test fake) — nothing is appended, and a context-storage
    failure is swallowed: context capture must never change controller
    behavior. Returns the event's seq, or None when nothing was appended.
    """
    if not hasattr(store, "meta") or getattr(store, "db", None) is None:
        return None  # a test fake without SQLite: never an error
    try:
        contexts = ContextStore(store)
        session = contexts.current_session()
        if session is None:
            return None
        event_id = f"{session['session_id']}:{kind}:{subject}" if subject else None
        seq = contexts.append_event(session["session_id"], {
            "kind": kind, "event_id": event_id, "job_id": job_id, "source": "controller",
            "authority": True, "payload": payload, "artifact_ref": artifact_ref,
            "source_cursor": source_cursor})
        if kind != "state_restored":
            # Task 4: every controller event of an enrolled session keeps the
            # hook's state file fresh (the block the next compaction injects).
            # `interactive state` owns that write for its own event. The
            # reaction hooks stay deferred (6d): restore and context_policy
            # are the layers ABOVE this storage module — they import it, so
            # these are the only calls that reach back up, executed on the
            # never-fail path rather than at import time.
            try:
                from . import restore
                restore.refresh_current(store, session["session_id"])
            except Exception as capture_error:
                store.event("context_capture_failed", context_kind=kind,
                            subject=subject, stage="state_refresh",
                            error=str(capture_error))
            # Task 5: a controller event can be a phase boundary, so the
            # compaction-pressure policy is evaluated here — inside the same
            # never-fail path — and a compact/hold decision leaves the
            # bounded advice file for the hook to deliver once.
            try:
                from . import context_policy
                context_policy.advise(store, session["session_id"])
            except Exception as capture_error:
                store.event("context_capture_failed", context_kind=kind,
                            subject=subject, stage="policy_advise",
                            error=str(capture_error))
        return seq
    except (sqlite3.Error, OSError, ValueError) as exc:
        # Durability trouble in context capture is never allowed to fail the
        # controller operation it records; the JSONL mirror keeps the record.
        # But a swallowed failure is recorded as a non-context event (2b
        # carry-over), so a capture gap is visible instead of silent.
        try:
            store.event("context_capture_failed", context_kind=kind, subject=subject,
                        error=str(exc))
        except Exception:
            pass
        return None
