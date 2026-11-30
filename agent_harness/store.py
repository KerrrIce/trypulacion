"""SQLite is authoritative. JSONL is a durable, replayable audit export."""
import fcntl
import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .context import ContextStore, controller_event
# Stage 5 Task 3b: the maintenance tables join the same additive pattern
# (no import cycle: maintenance imports context, context touches maintenance
# only inside functions).
from .maintenance import ensure_schema as ensure_maintenance_schema


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "state.sqlite3", timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, timestamp REAL, kind TEXT, data TEXT);
          CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, job_id TEXT, kind TEXT, payload TEXT,
            reason TEXT, status TEXT, requested_at REAL, decided_at REAL, note TEXT, applied INTEGER DEFAULT 0);
        """)
        # Stage 5 Task 2a: the context tables join the same additive,
        # idempotent pattern, plus their schema-version row in meta. Older
        # stores simply gain the tables; no existing row ever moves.
        ContextStore(self).ensure_schema()
        ensure_maintenance_schema(self)
        self.db.commit()

    @contextmanager
    def lock(self):
        with (self.root / "runner.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another manager owns this runtime") from exc
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def event(self, kind, **data):
        with self.db:
            self.db.execute("INSERT INTO events(timestamp,kind,data) VALUES(?,?,?)", (time.time(), kind, json.dumps(data)))
        self.export_events()

    def export_events(self):
        # Recover an interrupted JSONL tail; DB rows are never discarded.
        path = self.root / "events.jsonl"
        with path.open("a+b") as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            out.seek(0)
            last, valid_end = 0, 0
            for line in out:
                try:
                    row = json.loads(line)
                    if not line.endswith(b"\n"):
                        break
                    last, valid_end = row["id"], out.tell()
                except (ValueError, KeyError):
                    break
            out.truncate(valid_end)
            out.seek(valid_end)
            for eid, ts, kind, data in self.db.execute("SELECT * FROM events WHERE id>? ORDER BY id", (last,)):
                out.write((json.dumps({"id": eid, "timestamp": ts, "kind": kind, "data": json.loads(data)}) + "\n").encode())
            out.flush()
            os.fsync(out.fileno())

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def save(self, job):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (job["id"], json.dumps(job)))

    def jobs(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT state FROM jobs ORDER BY rowid")]

    def get(self, job_id):
        row = self.db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise ValueError(f"Unknown job {job_id}")
        return json.loads(row[0])

    # Approvals: requests only the user may decide, kept where no sandboxed
    # process can write.

    def add_approval(self, job_id, kind, payload, reason, status="pending", note=None):
        ident = uuid.uuid4().hex[:8]
        now = time.time()
        with self.db:
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,0)",
                            (ident, job_id, kind, json.dumps(payload), reason, status, now,
                             None if status == "pending" else now, note))
        self.event("approval_requested" if status == "pending" else "approval_decided", approval_id=ident,
                   job_id=job_id, request=kind, payload=payload, reason=reason, status=status, note=note)
        # 2a: approval requested/decided join the enrolled session's record.
        controller_event(self, "approval_requested" if status == "pending" else "approval_decided",
                         subject=ident, job_id=job_id,
                         payload={"approval_id": ident, "job_id": job_id, "request": kind,
                                  "status": status})
        return ident

    def approvals(self, job_id=None, status=None, applied=None):
        query, args = "SELECT * FROM approvals WHERE 1=1", []
        for column, value in (("job_id", job_id), ("status", status), ("applied", applied)):
            if value is not None:
                query += f" AND {column}=?"
                args.append(value)
        names = ("id", "job_id", "kind", "payload", "reason", "status", "requested_at", "decided_at", "note", "applied")
        rows = [dict(zip(names, row)) for row in self.db.execute(query + " ORDER BY requested_at", args)]
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def decide_approval(self, ident, status, note=None):
        with self.db:
            changed = self.db.execute("UPDATE approvals SET status=?, decided_at=?, note=? WHERE id=? AND status='pending'",
                                      (status, time.time(), note, ident)).rowcount
        if not changed:
            raise ValueError(f"No pending approval {ident}")
        self.event("approval_decided", approval_id=ident, status=status, note=note)
        # 2a: the decision joins the enrolled session's record.
        owner = self.db.execute("SELECT job_id FROM approvals WHERE id=?", (ident,)).fetchone()
        controller_event(self, "approval_decided", subject=ident,
                         job_id=owner[0] if owner else None,
                         payload={"approval_id": ident, "status": status})

    def mark_applied(self, ident):
        with self.db:
            self.db.execute("UPDATE approvals SET applied=1 WHERE id=?", (ident,))

    # Claims: the headless job that owns a repository. Snapshots cover the whole
    # repository, so two managers working in one would see each other's edits.

    @staticmethod
    def claim_key(repository):
        return "claim_" + hashlib.sha256(str(repository).encode()).hexdigest()[:16]

    def claim(self, repository):
        return (self.meta(self.claim_key(repository)) or {}).get("job")

    def set_claim(self, repository, job_id):
        self.set_meta(self.claim_key(repository), {"job": job_id, "repository": str(repository)} if job_id else None)
