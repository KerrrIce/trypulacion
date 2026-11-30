"""Graph retention A1/A2: expiring references, usage stamps, the exact dry-run
and the real prune.

Covers stages A1 and A2 of docs/plans/GRAPHIFY_PRUNE_AND_VERSION_PLAN.md
(Part A, "expire finished history"): every ready ``GraphStore.prepare``
records a last-use stamp under the per-artifact lock
(``graphs/.usage/<graph_id>``, never failing the preparation, never written
by the read-only paths), the pure
:func:`agent_harness.graph.retention_plan` decides — for every published
artifact, binding file, staging entry, trash leftover, usage stamp and build
lock — ``keep`` (with reasons) or ``delete``, ``graph prune --dry-run``
prints exactly that plan while deleting nothing, and ``graph prune`` without
``--dry-run`` executes it for real (stage A2).

Protection rules under test, one rule at a time for protection and expiry:
an unfinished job (a paused or queued job protects, a completed or cancelled
one is history), a stage archive of an unfinished job (an unknown job is
history), a worker call that is active or ended less than ``--older-than``
days ago (``finished_at``, else the status file mtime, else ``created_at``),
a binding file newer than the cutoff (mtime, else ``captured_at``), and
recent use — with the one-hour floor that covers the prepare/prune race even
under ``--older-than 0``. Deletion additionally requires the artifact itself
to be older than the cutoff.

The real prune (A2) deletes exactly the dry-run list: every artifact is
renamed into ``graphs/.trash`` under its own build lock after a fresh
re-check (and renamed back if a new protecting reference appeared), a
prune-wide flock makes a concurrent prune report ``busy``, crash leftovers
(trash entries, orphan usage stamps and lock files) are cleaned by the next
run, symlinks planted under ``graphs/`` are never followed, a held lock file
is never deleted, and a per-item ``OSError`` is reported while the run
continues. Nothing outside ``<runtime>/graphs/`` changes — a hash of every
other runtime file proves it — and a prepare racing with a prune is never
left with a fresh binding pointing at a deleted graph.

The retention/prune CLI tests here were moved from tests/test_graph_review.py
(the stage-5 preview they replaced). All fixture repositories and runtimes
live under ``.test-tmp``; builds use the fake builder/toolchain patterns (no
Graphify interpreter is launched), and every age is a controlled ``now``
value plus ``os.utime`` — nothing sleeps needlessly.
"""

import contextlib
import fcntl
import io
import json
import os
import shutil
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# The sibling test modules (graph fixtures) are plain top-level modules,
# importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_graph_query as graph_tests
from agent_harness import cli
from agent_harness import graph as graph_module
from agent_harness import graph_query
from agent_harness.folder import Folder
from agent_harness.graph import (
    BINDING_SCHEMA,
    BINDINGS_DIR_NAME,
    TRASH_DIR_NAME,
    USAGE_DIR_NAME,
    GraphStore,
    GraphifySettings,
    remove_frozen_tree,
    repository_identity,
    retention_plan,
    scope_directory_name,
)
from agent_harness.store import Store
from agent_harness.worker import ACTIVE

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-prune"
#: Fixed "now" for the pure plan tests: every age is derived from it.
NOW = 1_900_000_000.0
DAY = 86400.0


def dir_size(path):
    """Total bytes of the files under ``path`` (mirrors the plan's sizing)."""
    return sum(entry.stat().st_size for entry in Path(path).rglob("*")
               if entry.is_file() and not entry.is_symlink())


def run_cli(argv):
    """Run the real CLI, capturing stdout; returns (exit code, output)."""
    output = io.StringIO()
    code = None
    with contextlib.redirect_stdout(output):
        try:
            cli.main(argv)
        except SystemExit as exit_request:
            code = exit_request.code
    return code, output.getvalue()


# --------------------------------------------------------------------------
# Usage stamps: written by prepare, never by the read-only paths
# --------------------------------------------------------------------------


class UsageStampTests(unittest.TestCase):
    """The ``graphs/.usage`` stamps a ready preparation writes."""

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = graph_tests.make_repo(self.dir / "repo")
        self.runtime = self.dir / "runtime"
        self.builds = 0
        self.graphs = GraphStore(self.runtime,
                                 GraphifySettings(enabled=True, python=sys.executable),
                                 toolchain=dict(graph_tests.FAKE_TOOLCHAIN), builder=self.builder)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def builder(self, source, out_dir):
        self.builds += 1
        return graph_tests.write_fake_build(graph_tests.fake_graph(Path(source)), Path(out_dir))

    def test_usage_stamp_written_on_build_and_reuse_under_the_lock(self):
        started = time.time()
        folder = Folder(self.repo)
        seen = {}
        original = GraphStore._artifact_lock

        @contextlib.contextmanager
        def instrumented(self, graph_id):
            with original(self, graph_id):
                yield
                # Still under the lock: on both the fresh-build and the reuse
                # path the stamp must exist before the lock is released.
                seen.setdefault(graph_id, []).append(
                    (self.root / USAGE_DIR_NAME / graph_id).is_file())

        with mock.patch.object(GraphStore, "_artifact_lock", instrumented):
            first = self.graphs.prepare(folder)
            self.assertEqual(first["status"], "ready", first)
            self.assertFalse(first["reused"])
            second = self.graphs.prepare(folder)  # identical corpus: reuse
            self.assertEqual(second["status"], "ready", second)
            self.assertTrue(second["reused"])
        self.assertEqual(self.builds, 1)
        self.assertEqual(first["graph_id"], second["graph_id"])
        self.assertEqual(seen, {first["graph_id"]: [True, True]})

        graph_id = first["graph_id"]
        stamp = json.loads((self.runtime / "graphs" / USAGE_DIR_NAME / graph_id).read_text())
        self.assertEqual(set(stamp), {"graph_id", "last_used", "repository", "scope"})
        self.assertEqual(stamp["graph_id"], graph_id)
        self.assertEqual(stamp["repository"], repository_identity(folder))
        self.assertEqual(stamp["scope"], ".")
        self.assertGreaterEqual(stamp["last_used"], started)
        self.assertLessEqual(stamp["last_used"], time.time())
        # A reuse refreshes the stamp: age it, reuse, and see it young again.
        aged = time.time() - 3600
        stamp_path = self.runtime / "graphs" / USAGE_DIR_NAME / graph_id
        stamp_path.write_text(json.dumps({**stamp, "last_used": aged}))
        third = self.graphs.prepare(folder)
        self.assertEqual(third["status"], "ready", third)
        self.assertTrue(third["reused"])
        refreshed = json.loads(stamp_path.read_text())
        self.assertGreater(refreshed["last_used"], aged)
        self.assertEqual(self.builds, 1)  # reuse, never a rebuild

    def test_a_failed_stamp_never_fails_the_preparation(self):
        # A regular file where the .usage directory belongs: the stamp's
        # mkdir fails, and the preparation must still succeed.
        graphs_root = self.runtime / "graphs"
        graphs_root.mkdir(parents=True)
        (graphs_root / USAGE_DIR_NAME).write_text("not a directory")
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        self.assertFalse(result["reused"])
        self.assertEqual(self.builds, 1)
        self.assertTrue(Path(result["artifact"]).is_dir())

    def test_query_and_status_never_write_usage(self):
        home = graph_tests.make_home(self.dir / "home",
                                     graphify={"enabled": True, "python": sys.executable})
        graphs = GraphStore(home / ".runtime",
                            GraphifySettings(enabled=True, python=sys.executable),
                            toolchain=dict(graph_tests.FAKE_TOOLCHAIN), builder=self.builder)
        result = graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        binding = graphs.write_binding(result)
        usage_dir = home / ".runtime" / "graphs" / USAGE_DIR_NAME
        self.assertTrue((usage_dir / result["graph_id"]).is_file())
        shutil.rmtree(usage_dir)

        before = graph_tests.tree_state(home / ".runtime")
        with graph_tests.fake_adapter():
            code, output = run_cli(["--home", str(home), "graph", "query", "--binding",
                                    str(binding), "--question", "how does cli use core"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["status"], "ok")
        self.assertFalse(usage_dir.exists())
        code, output = run_cli(["--home", str(home), "graph", "status",
                                "--folder", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(output)["enabled"] is None)  # a payload came back
        self.assertFalse(usage_dir.exists())
        # Nothing else in the runtime changed either: both commands are pure
        # reads, dispatched before any Store is even constructed.
        self.assertEqual(graph_tests.tree_state(home / ".runtime"), before)


# --------------------------------------------------------------------------
# The pure retention plan
# --------------------------------------------------------------------------


class RetentionPlanTests(unittest.TestCase):
    """The pure retention plan over hand-built fixture runtimes.

    Every age is the controlled ``NOW`` plus explicit timestamps, so no test
    sleeps or depends on the wall clock.
    """

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.runtime = self.dir / "runtime"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- fixture builders -------------------------------------------------

    def artifact(self, name, created_at, *, repository="r-fixture", scope="."):
        directory = self.runtime / "graphs" / repository / scope_directory_name(scope) / name
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(json.dumps({
            "schema": "agent-manager-graph/1", "graph_id": name, "status": "complete",
            "created_at": created_at, "repository": {"id": repository},
            "scope": {"relative": scope}}))
        (directory / "graph.json").write_text("{}")
        return directory

    def usage(self, graph_id, last_used):
        directory = self.runtime / "graphs" / USAGE_DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / graph_id
        path.write_text(json.dumps({"graph_id": graph_id, "last_used": last_used,
                                    "repository": "r-fixture", "scope": "."}))
        return path

    def binding_file(self, name, graph_id, artifact=None, *, mtime=None, captured_at=None,
                     content=None):
        directory = self.runtime / "graphs" / BINDINGS_DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.json"
        if content is None:
            document = {"schema": BINDING_SCHEMA, "binding_id": name, "graph_id": graph_id,
                        "artifact": str(artifact) if artifact is not None else None}
            if captured_at is not None:
                document["captured_at"] = captured_at
            content = json.dumps(document)
        path.write_text(content)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def staging_entry(self, name, mtime):
        path = self.runtime / "graphs" / ".staging" / name
        path.mkdir(parents=True)
        (path / "corpus").mkdir()
        os.utime(path, (mtime, mtime))
        return path

    def trash_entry(self, name, mtime=None):
        path = self.runtime / "graphs" / TRASH_DIR_NAME / name
        path.mkdir(parents=True)
        (path / "manifest.json").write_text("{}")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def lock_file(self, graph_id):
        directory = self.runtime / "graphs" / ".locks"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"graph-{graph_id}.lock"
        path.write_text("")
        return path

    # -- reference records (the collector's contract) ---------------------

    def job_ref(self, job_id="j00000000001", status="running", binding=None):
        return {"kind": "job", "where": f"job {job_id} (graph)", "job_id": job_id,
                "status": status, "binding": binding}

    def archive_ref(self, job_id="j00000000001", job_status="running"):
        return {"kind": "stage_archive", "where": f"stages/{job_id}/001.json",
                "job_id": job_id, "job_status": job_status}

    def call_ref(self, call_id="aaaaaaaaaaaa", state="finished", ended_at=None, binding=None):
        return {"kind": "call", "where": f"call {call_id}", "call_id": call_id,
                "state": state, "active": state in ACTIVE, "ended_at": ended_at,
                "binding": binding}

    def binding_ref(self, path, mtime, captured_at=None):
        return {"kind": "binding", "where": str(path), "path": str(path),
                "mtime": mtime, "captured_at": captured_at}

    def plan(self, references, older_than=7.0, *, build_timeout=120.0, now=NOW):
        return retention_plan(self.runtime, references, now, older_than,
                              build_timeout_seconds=build_timeout)

    def decisions(self, references, **kwargs):
        report = self.plan(references, **kwargs)
        return report, {entry["graph_id"]: entry for entry in report["artifacts"]}

    # -- the report itself --------------------------------------------------

    def test_report_shape_and_threshold_fields(self):
        self.artifact("g-one", NOW - 30 * DAY)
        report = self.plan({"g-one": [self.job_ref()]})
        self.assertEqual(report["schema"], "agent-manager-graph-retention/2")
        self.assertEqual(report["runtime"], str(self.runtime))
        self.assertEqual(report["older_than_days"], 7.0)
        self.assertEqual(report["cutoff"], NOW - 7 * DAY)
        self.assertEqual(report["use_window_seconds"], 7 * DAY)
        self.assertEqual(report["staging_timeout_seconds"], 240.0)
        self.assertTrue(report["dry_run"] and report["deletes_nothing"])
        entry = report["artifacts"][0]
        for key in ("graph_id", "repository", "scope", "path", "size_bytes",
                    "created_at", "last_used", "references", "decision", "reasons"):
            self.assertIn(key, entry)
        self.assertEqual(entry["repository"], "r-fixture")
        self.assertEqual(entry["scope"], ".")
        self.assertGreater(entry["size_bytes"], 0)

    # -- one protection rule at a time: protects, and expires ----------------

    def test_job_reference_protects_until_the_job_finishes(self):
        for name in ("g-running", "g-paused", "g-completed", "g-cancelled"):
            self.artifact(name, NOW - 30 * DAY)
        references = {
            "g-running": [self.job_ref(status="running")],
            "g-paused": [self.job_ref(status="paused_usage")],
            "g-completed": [self.job_ref(status="completed")],
            "g-cancelled": [self.job_ref(status="cancelled")],
        }
        report, entries = self.decisions(references)
        self.assertEqual(entries["g-running"]["decision"], "keep")
        self.assertTrue(entries["g-running"]["references"][0]["protecting"])
        self.assertIn("job j00000000001 is running", entries["g-running"]["reasons"])
        self.assertEqual(entries["g-paused"]["decision"], "keep")
        for gone in ("g-completed", "g-cancelled"):
            self.assertEqual(entries[gone]["decision"], "delete")
            self.assertFalse(entries[gone]["references"][0]["protecting"])
            self.assertIn("is completed" if "completed" in gone else "is cancelled",
                          entries[gone]["references"][0]["reason"])
        self.assertEqual(report["counts"]["artifacts_delete"], 2)

    def test_archive_reference_follows_its_job_status(self):
        for name in ("g-arch-running", "g-arch-completed", "g-arch-unknown"):
            self.artifact(name, NOW - 30 * DAY)
        references = {
            "g-arch-running": [self.archive_ref(job_status="running")],
            "g-arch-completed": [self.archive_ref(job_status="completed")],
            "g-arch-unknown": [self.archive_ref(job_status=None)],
        }
        _, entries = self.decisions(references)
        self.assertEqual(entries["g-arch-running"]["decision"], "keep")
        self.assertTrue(entries["g-arch-running"]["references"][0]["protecting"])
        self.assertEqual(entries["g-arch-completed"]["decision"], "delete")
        self.assertFalse(entries["g-arch-completed"]["references"][0]["protecting"])
        self.assertEqual(entries["g-arch-unknown"]["decision"], "delete")
        self.assertIn("unknown", entries["g-arch-unknown"]["references"][0]["reason"])

    def test_call_reference_protects_while_active_or_recently_ended(self):
        for name in ("g-call-running", "g-call-starting", "g-call-recent", "g-call-old"):
            self.artifact(name, NOW - 30 * DAY)
        references = {
            "g-call-running": [self.call_ref(state="running")],
            "g-call-starting": [self.call_ref(state="starting")],
            "g-call-recent": [self.call_ref(state="finished", ended_at=NOW - 1 * DAY)],
            "g-call-old": [self.call_ref(state="finished", ended_at=NOW - 8 * DAY)],
        }
        _, entries = self.decisions(references)
        self.assertEqual(entries["g-call-running"]["decision"], "keep")
        self.assertTrue(entries["g-call-running"]["references"][0]["protecting"])
        self.assertEqual(entries["g-call-starting"]["decision"], "keep")
        self.assertEqual(entries["g-call-recent"]["decision"], "keep")
        self.assertIn("ended less than 7 days ago", entries["g-call-recent"]["reasons"][0])
        self.assertEqual(entries["g-call-old"]["decision"], "delete")
        self.assertIn("ended more than 7 days ago",
                      entries["g-call-old"]["references"][0]["reason"])

    def test_binding_reference_protects_while_newer_than_the_cutoff(self):
        for name in ("g-fresh", "g-old", "g-captured", "g-timeless"):
            self.artifact(name, NOW - 30 * DAY)
        fresh = self.binding_file("b-fresh", "g-fresh")
        old = self.binding_file("b-old", "g-old")
        captured = self.binding_file("b-captured", "g-captured")
        timeless = self.binding_file("b-timeless", "g-timeless")
        references = {
            "g-fresh": [self.binding_ref(fresh, NOW - 1 * DAY)],
            "g-old": [self.binding_ref(old, NOW - 8 * DAY)],
            "g-captured": [self.binding_ref(captured, None, captured_at=NOW - 2 * DAY)],
            "g-timeless": [self.binding_ref(timeless, None)],
        }
        _, entries = self.decisions(references)
        self.assertEqual(entries["g-fresh"]["decision"], "keep")
        self.assertTrue(entries["g-fresh"]["references"][0]["protecting"])
        self.assertIn("b-fresh.json is newer than the cutoff",
                      entries["g-fresh"]["reasons"][0])
        self.assertEqual(entries["g-captured"]["decision"], "keep")  # captured_at fallback
        self.assertEqual(entries["g-old"]["decision"], "delete")
        self.assertEqual(entries["g-timeless"]["decision"], "delete")

    def test_recent_use_protects_with_a_one_hour_floor(self):
        self.artifact("g-half-hour", NOW - 30 * DAY)
        self.artifact("g-two-hours", NOW - 30 * DAY)
        self.usage("g-half-hour", NOW - 30 * 60)
        self.usage("g-two-hours", NOW - 2 * 3600)
        report, entries = self.decisions({}, older_than=0)
        self.assertEqual(report["cutoff"], NOW)
        self.assertEqual(report["use_window_seconds"], 3600.0)
        self.assertEqual(entries["g-half-hour"]["decision"], "keep")
        self.assertIn("recent use: last used less than 1 hour ago",
                      entries["g-half-hour"]["reasons"])
        self.assertEqual(entries["g-two-hours"]["decision"], "delete")
        self.assertEqual(entries["g-two-hours"]["last_used"], NOW - 2 * 3600)
        self.assertEqual(entries["g-two-hours"]["last_used_from"], "usage")

    def test_recent_use_window_widens_with_the_threshold(self):
        self.artifact("g-days-ago", NOW - 30 * DAY)
        self.usage("g-days-ago", NOW - 3 * DAY)
        report, entries = self.decisions({})
        self.assertEqual(report["use_window_seconds"], 7 * DAY)
        self.assertEqual(entries["g-days-ago"]["decision"], "keep")
        self.assertIn("recent use: last used less than 7 days ago",
                      entries["g-days-ago"]["reasons"])

    def test_last_used_falls_back_to_created_at_without_a_usage_stamp(self):
        self.artifact("g-young", NOW - 1 * DAY)
        self.artifact("g-old", NOW - 30 * DAY)
        _, entries = self.decisions({})
        self.assertEqual(entries["g-young"]["last_used"], NOW - 1 * DAY)
        self.assertEqual(entries["g-young"]["last_used_from"], "created_at")
        self.assertEqual(entries["g-young"]["decision"], "keep")
        self.assertEqual(entries["g-old"]["last_used"], NOW - 30 * DAY)
        self.assertEqual(entries["g-old"]["decision"], "delete")

    # -- artifact decisions ---------------------------------------------------

    def test_unreferenced_young_artifact_is_kept(self):
        self.artifact("g-young", NOW - 1 * DAY)
        report, entries = self.decisions({})
        entry = entries["g-young"]
        self.assertEqual(entry["decision"], "keep")
        self.assertEqual(entry["references"], [])
        # Young means both protections at once: too new to delete and (via the
        # created_at fallback for last_used) inside the recent-use window.
        self.assertTrue(any("younger than the cutoff" in reason for reason in entry["reasons"]),
                        entry["reasons"])
        self.assertTrue(any("recent use" in reason for reason in entry["reasons"]),
                        entry["reasons"])
        self.assertEqual(report["counts"]["artifacts_delete"], 0)

    def test_old_unreferenced_artifact_is_deleted_with_its_usage_and_lock(self):
        directory = self.artifact("g-gone", NOW - 30 * DAY)
        usage = self.usage("g-gone", NOW - 30 * DAY)
        lock = self.lock_file("g-gone")
        report, entries = self.decisions({})
        self.assertEqual(entries["g-gone"]["decision"], "delete")
        self.assertEqual(entries["g-gone"]["reasons"],
                         ["no protecting reference and older than the cutoff"])
        self.assertEqual([entry["path"] for entry in report["usage_files"]], [str(usage)])
        self.assertEqual(report["usage_files"][0]["graph_id"], "g-gone")
        self.assertEqual([entry["path"] for entry in report["lock_files"]], [str(lock)])
        self.assertEqual(report["bytes_would_free"],
                         dir_size(directory) + usage.stat().st_size + lock.stat().st_size)
        self.assertEqual(report["counts"]["artifacts_delete"], 1)

    def test_a_corrupt_manifest_falls_back_to_its_mtime(self):
        directory = self.runtime / "graphs" / "r-fixture" / "_root" / "g-broken"
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text("{not json")
        (directory / "graph.json").write_text("{}")
        os.utime(directory / "manifest.json", (NOW - 30 * DAY, NOW - 30 * DAY))
        report = self.plan({})
        entry = report["artifacts"][0]
        self.assertEqual(entry["graph_id"], "g-broken")
        self.assertEqual(entry["created_at"], NOW - 30 * DAY)
        self.assertIn("manifest_error", entry)
        self.assertEqual(entry["decision"], "delete")

    def test_without_a_threshold_nothing_is_deletable(self):
        self.artifact("g-any", NOW - 365 * DAY)
        self.usage("g-any", NOW - 365 * DAY)
        report = self.plan({}, older_than=None)
        self.assertIsNone(report["older_than_days"])
        self.assertIsNone(report["cutoff"])
        self.assertEqual(report["use_window_seconds"], 3600.0)
        entry = report["artifacts"][0]
        self.assertEqual(entry["decision"], "keep")
        self.assertIn("no age threshold", entry["reasons"][0])
        self.assertEqual(report["counts"]["artifacts_delete"], 0)

    # -- binding file decisions ------------------------------------------------

    def test_dangling_bindings_follow_their_own_age(self):
        missing = self.runtime / "graphs" / "r-fixture" / "_root" / "g-missing"
        self.binding_file("b-gone-old", "g-missing", missing, mtime=NOW - 30 * DAY)
        self.binding_file("b-gone-young", "g-missing", missing, mtime=NOW - 1 * DAY)
        self.binding_file("b-unreadable", None, None, mtime=NOW - 30 * DAY,
                          content="{not json")
        self.binding_file("b-no-artifact", "g-x", None, mtime=NOW - 30 * DAY)
        report = self.plan({})
        decisions = {Path(entry["binding"]).name: entry for entry in report["bindings"]}
        self.assertEqual(decisions["b-gone-old.json"]["decision"], "delete")
        self.assertIn("artifact directory is missing",
                      decisions["b-gone-old.json"]["reasons"][0])
        self.assertEqual(decisions["b-gone-young.json"]["decision"], "keep")
        self.assertIn("not provably older than the cutoff",
                      decisions["b-gone-young.json"]["reasons"][0])
        self.assertEqual(decisions["b-unreadable.json"]["decision"], "delete")
        self.assertIn("unreadable binding", decisions["b-unreadable.json"]["reasons"][0])
        self.assertEqual(decisions["b-no-artifact.json"]["decision"], "delete")
        self.assertIn("binding names no artifact",
                      decisions["b-no-artifact.json"]["reasons"][0])

    def test_old_bindings_survive_only_when_a_protecting_reference_names_them(self):
        artifact = self.artifact("g-live", NOW - 30 * DAY)
        self.usage("g-live", NOW - 10 * 60)  # recent use keeps the artifact itself
        named = self.binding_file("b-named", "g-live", artifact, mtime=NOW - 30 * DAY)
        expired = self.binding_file("b-expired", "g-live", artifact, mtime=NOW - 30 * DAY)
        self.binding_file("b-unnamed", "g-live", artifact, mtime=NOW - 30 * DAY)
        self.binding_file("b-fresh", "g-live", artifact, mtime=NOW - 1 * DAY)
        references = {
            "g-live": [
                self.job_ref(status="paused_usage", binding=str(named)),
                self.job_ref(job_id="j00000000002", status="completed", binding=str(expired)),
            ],
        }
        report = self.plan(references)
        decisions = {Path(entry["binding"]).name: entry for entry in report["bindings"]}
        self.assertEqual(decisions["b-named.json"]["decision"], "keep")
        self.assertIn("named by a protecting call/job/stage-binding reference",
                      decisions["b-named.json"]["reasons"][0])
        self.assertEqual(decisions["b-expired.json"]["decision"], "delete")
        self.assertEqual(decisions["b-unnamed.json"]["decision"], "delete")
        self.assertEqual(decisions["b-fresh.json"]["decision"], "keep")
        self.assertIn("binding is newer than the cutoff",
                      decisions["b-fresh.json"]["reasons"][0])
        # The artifact survives on recent use, but its old unnamed binding goes.
        self.assertEqual({entry["decision"] for entry in report["artifacts"]}, {"keep"})

    # -- staging, trash, counts ------------------------------------------------

    def test_staging_is_stale_only_beyond_twice_the_build_timeout(self):
        self.staging_entry("prep-stale", NOW - 241)
        self.staging_entry("prep-live", NOW - 239)
        report = self.plan({}, build_timeout=120.0)
        self.assertEqual(report["staging_timeout_seconds"], 240.0)
        decisions = {Path(entry["path"]).name: entry for entry in report["staging"]}
        self.assertEqual(decisions["prep-stale"]["decision"], "delete")
        self.assertIn("twice the build timeout", decisions["prep-stale"]["reason"])
        self.assertEqual(decisions["prep-live"]["decision"], "keep")
        self.assertIn("live preparation", decisions["prep-live"]["reason"])
        self.assertEqual(report["counts"]["staging_delete"], 1)

    def test_trash_entries_are_always_deleted(self):
        fresh = self.trash_entry("g-fresh", mtime=NOW)
        old = self.trash_entry("g-old", mtime=NOW - 400 * DAY)
        report = self.plan({})
        self.assertEqual([entry["path"] for entry in report["trash"]],
                         [str(fresh), str(old)])
        self.assertTrue(all(entry["decision"] == "delete" for entry in report["trash"]))
        self.assertEqual(report["counts"]["trash"], 2)

    def test_counts_and_bytes_cover_every_delete_list(self):
        gone = self.artifact("g-gone", NOW - 30 * DAY)
        self.artifact("g-kept", NOW - 1 * DAY)
        missing = self.runtime / "nowhere"
        binding = self.binding_file("b-gone", "g-gone", missing, mtime=NOW - 30 * DAY)
        stale = self.staging_entry("prep-stale", NOW - 10 * DAY)
        trash = self.trash_entry("g-trashed")
        usage = self.usage("g-gone", NOW - 30 * DAY)
        lock = self.lock_file("g-gone")
        report = self.plan({})
        self.assertEqual(report["counts"], {
            "artifacts": 2, "artifacts_keep": 1, "artifacts_delete": 1,
            "bindings": 1, "bindings_delete": 1,
            "staging": 1, "staging_delete": 1,
            "trash": 1, "usage_files": 1, "lock_files": 1,
        })
        self.assertEqual(report["bytes_would_free"],
                         dir_size(gone) + binding.stat().st_size + dir_size(stale)
                         + dir_size(trash) + usage.stat().st_size + lock.stat().st_size)

    def test_stage_binding_snapshot_and_task_references_protect(self):
        """Task 7b's three protection facts: the newest stage binding per
        worktree, a state snapshot of an active session, an unfinished
        maintenance task."""
        for name in ("g-stage", "g-snap", "g-task", "g-task-done"):
            self.artifact(name, NOW - 30 * DAY)
        references = {
            "g-stage": [{"kind": "stage_binding",
                         "where": str(self.runtime / "graphs" / "stage-bindings"
                                       / "mt-new.json"),
                         "worktree": "/worktrees/one", "task_id": "mt-new"}],
            "g-snap": [{"kind": "snapshot", "where": "snapshot s1 of session hs1",
                        "session_id": "hs1", "session_active": True}],
            "g-task": [{"kind": "maintenance_task", "where": "task mt-queued",
                        "task_id": "mt-queued", "state": "queued",
                        "unfinished": True}],
            "g-task-done": [{"kind": "maintenance_task", "where": "task mt-failed",
                             "task_id": "mt-failed", "state": "failed",
                             "unfinished": False}],
        }
        _, entries = self.decisions(references)
        self.assertEqual(entries["g-stage"]["decision"], "keep")
        self.assertTrue(entries["g-stage"]["references"][0]["protecting"])
        self.assertIn("newest stage binding of /worktrees/one",
                      entries["g-stage"]["references"][0]["reason"])
        self.assertEqual(entries["g-snap"]["decision"], "keep")
        self.assertIn("active session hs1", entries["g-snap"]["references"][0]["reason"])
        self.assertEqual(entries["g-task"]["decision"], "keep")
        self.assertIn("task mt-queued is queued", entries["g-task"]["references"][0]["reason"])
        self.assertEqual(entries["g-task-done"]["decision"], "delete")
        self.assertFalse(entries["g-task-done"]["references"][0]["protecting"])
        self.assertIn("mt-failed is failed", entries["g-task-done"]["references"][0]["reason"])

    def test_stage_export_sweep_follows_the_task_facts(self):
        """Task 7b: `graph prune` sweeps a settled task's leftover export and
        orphaned exports older than the threshold, keeping every export a
        live or retryable task still needs."""
        exports = self.runtime / "graphs" / ".staging" / "exports"
        for name, mtime in (("mt-gone", NOW - 30 * DAY), ("mt-young", NOW - 1 * DAY),
                            ("mt-done", NOW), ("mt-held", NOW), ("mt-run", NOW)):
            directory = exports / name
            directory.mkdir(parents=True)
            (directory / "lib").mkdir()
            (directory / "lib" / "core.py").write_text("x = 1\n")
            os.utime(directory, (mtime, mtime))
        export_tasks = {"mt-done": {"state": "done", "protected": False},
                        "mt-held": {"state": "held", "protected": True},
                        "mt-run": {"state": "running", "protected": True}}
        report = retention_plan(self.runtime, {}, NOW, 7.0, build_timeout_seconds=120.0,
                                export_tasks=export_tasks)
        decisions = {Path(entry["path"]).name: entry for entry in report["staging"]}
        self.assertEqual(decisions["exports"]["decision"], "keep")  # the parent
        self.assertEqual(decisions["mt-gone"]["decision"], "delete")
        self.assertIn("orphan", decisions["mt-gone"]["reason"])
        self.assertEqual(decisions["mt-young"]["decision"], "keep")
        self.assertEqual(decisions["mt-done"]["decision"], "delete")
        self.assertIn("settled", decisions["mt-done"]["reason"])
        self.assertEqual(decisions["mt-held"]["decision"], "keep")
        self.assertIn("retried", decisions["mt-held"]["reason"])
        self.assertEqual(decisions["mt-run"]["decision"], "keep")
        self.assertIn("unfinished", decisions["mt-run"]["reason"])
        self.assertEqual(report["counts"]["staging_delete"], 2)
        # Without task facts every export is an orphan: age decides alone.
        report = retention_plan(self.runtime, {}, NOW, 7.0, build_timeout_seconds=120.0)
        decisions = {Path(entry["path"]).name: entry for entry in report["staging"]}
        self.assertEqual(decisions["mt-gone"]["decision"], "delete")
        self.assertEqual({name: decisions[name]["decision"]
                          for name in ("mt-young", "mt-done", "mt-held", "mt-run")},
                         {name: "keep" for name in ("mt-young", "mt-done", "mt-held", "mt-run")})


# --------------------------------------------------------------------------
# The read-only references collector
# --------------------------------------------------------------------------


class RetentionReferencesTests(unittest.TestCase):
    """The facts ``graph_retention_references`` gathers, and that it reads only."""

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.home = graph_tests.make_home(self.dir / "home")
        self.store = Store(self.home / ".runtime")
        self.runtime = self.store.root

    def tearDown(self):
        self.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_call(self, call_id, graph_id, binding, *, status=None, created_at=1000.0,
                   status_mtime=None):
        call_dir = self.runtime / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        spec = {"call_id": call_id, "created_at": created_at}
        if graph_id is not None:
            spec["graph"] = {"graph_id": graph_id, "binding": binding}
        (call_dir / "call.json").write_text(json.dumps(spec))
        if status is not None:
            path = call_dir / "status.json"
            path.write_text(json.dumps(status))
            if status_mtime is not None:
                os.utime(path, (status_mtime, status_mtime))
        return call_dir

    def test_jobs_carry_status_and_their_pinned_binding(self):
        binding = str(self.runtime / "graphs" / "bindings" / "b-one.json")
        self.store.save({"id": "jrunning00001", "status": "paused_usage",
                         "review_retry_graph": {"graph_id": "g-one", "binding": binding}})
        self.store.save({"id": "jdone00000001", "status": "completed",
                         "graph": {"graph_id": "g-two", "binding": binding}})
        references = cli.graph_retention_references(self.store)
        self.assertEqual(references["g-one"], [{
            "kind": "job", "where": "job jrunning00001 (review_retry_graph)",
            "job_id": "jrunning00001", "status": "paused_usage", "binding": binding}])
        self.assertEqual(references["g-two"], [{
            "kind": "job", "where": "job jdone00000001 (graph)",
            "job_id": "jdone00000001", "status": "completed", "binding": binding}])

    def test_archives_carry_their_job_id_and_that_jobs_status(self):
        for job_id in ("jrunning00001", "jdone00000001", "jgone00000001"):
            (self.runtime / "stages" / job_id).mkdir(parents=True)
        running = self.runtime / "stages" / "jrunning00001" / "001.json"
        running.write_text(json.dumps({"graphs": [{"graph_id": "g-one"}],
                                       "job_graph": {"graph_id": "g-three"}}))
        (self.runtime / "stages" / "jdone00000001" / "001.json").write_text(
            json.dumps({"job_graph": {"graph_id": "g-two"}}))
        (self.runtime / "stages" / "jgone00000001" / "001.json").write_text(
            json.dumps({"job_graph": {"graph_id": "g-four"}}))
        self.store.save({"id": "jrunning00001", "status": "running"})
        self.store.save({"id": "jdone00000001", "status": "completed"})
        references = cli.graph_retention_references(self.store)
        self.assertEqual(references["g-one"], [{
            "kind": "stage_archive", "where": str(running),
            "job_id": "jrunning00001", "job_status": "running"}])
        self.assertEqual(references["g-three"][0]["job_status"], "running")
        self.assertEqual(references["g-two"][0]["job_status"], "completed")
        self.assertIsNone(references["g-four"][0]["job_status"])

    def test_calls_carry_state_activity_and_the_end_time_fallbacks(self):
        binding = str(self.runtime / "graphs" / "bindings" / "b.json")
        self.write_call("aaaaaaaaaaaa", "g-run", binding,
                        status={"state": "running", "created_at": 1000.0})
        self.write_call("bbbbbbbbbbbb", "g-ended", binding,
                        status={"state": "finished", "finished_at": 2000.0,
                                "created_at": 1000.0})
        self.write_call("cccccccccccc", "g-mtime", binding,
                        status={"state": "finished", "created_at": 1000.0},
                        status_mtime=3000.0)
        self.write_call("dddddddddddd", "g-created", binding)  # no status file at all
        self.write_call("eeeeeeeeeeee", None, binding)  # no graph record
        running_mtime = (self.runtime / "calls" / "aaaaaaaaaaaa" / "status.json").stat().st_mtime
        references = cli.graph_retention_references(self.store)
        self.assertEqual(set(references), {"g-run", "g-ended", "g-mtime", "g-created"})
        running = references["g-run"][0]
        self.assertEqual(running["kind"], "call")
        self.assertEqual(running["call_id"], "aaaaaaaaaaaa")
        self.assertEqual(running["state"], "running")
        self.assertTrue(running["active"])
        self.assertEqual(running["ended_at"], running_mtime)  # mtime fallback
        self.assertEqual(running["binding"], binding)
        ended = references["g-ended"][0]
        self.assertEqual(ended["state"], "finished")
        self.assertFalse(ended["active"])
        self.assertEqual(ended["ended_at"], 2000.0)  # finished_at wins
        self.assertEqual(references["g-mtime"][0]["ended_at"], 3000.0)  # mtime again
        created = references["g-created"][0]
        self.assertIsNone(created["state"])
        self.assertFalse(created["active"])
        self.assertEqual(created["ended_at"], 1000.0)  # the call's created_at

    def test_bindings_carry_their_path_and_mtime(self):
        directory = self.runtime / "graphs" / BINDINGS_DIR_NAME
        directory.mkdir(parents=True)
        path = directory / "b-one.json"
        path.write_text(json.dumps({"graph_id": "g-one", "captured_at": 123.0}))
        os.utime(path, (500.0, 500.0))
        references = cli.graph_retention_references(self.store)
        self.assertEqual(references["g-one"], [{
            "kind": "binding", "where": str(path), "path": str(path),
            "mtime": 500.0, "captured_at": 123.0}])

    def test_stage_bindings_snapshots_and_tasks_join_the_references(self):
        """Task 7b's protection facts as the collector gathers them: the NEWEST
        stage binding per worktree (older ones are history), the graph ids of
        state snapshots whose session is still active, and the graph ids of
        unfinished maintenance tasks."""
        from agent_harness import graph as graph_module, maintenance
        from agent_harness.context import ContextStore
        bindings = self.store.root / "graphs" / "stage-bindings"
        bindings.mkdir(parents=True)
        for task_id, worktree, graph_id, created in (("mt-old", "/w1", "g-old", 1.0),
                                                     ("mt-new", "/w1", "g-new", 2.0),
                                                     ("mt-other", "/w2", "g-other", 3.0)):
            graph_module.write_stage_binding(self.store.root, {
                "schema": graph_module.STAGE_BINDING_SCHEMA, "task_id": task_id,
                "stage_id": "job-1:1", "repository": {"id": "r-fixture"},
                "worktree": {"root": worktree}, "scope": ".", "snapshot": "c1",
                "tree": "t1", "graph_id": graph_id, "artifact": "/nowhere",
                "binding": "/nowhere.json", "created_at": created})
        contexts = ContextStore(self.store)
        session = contexts.open_session({"host": "claude", "host_session_id": "hs1",
                                         "repository_id": "r-fixture",
                                         "worktree": "/w1"})
        contexts.save_snapshot({"snapshot_id": "snap1", "session_id": session["session_id"],
                                "graph_binding": {"graph_id": "g-snap"}})
        contexts.save_snapshot({"snapshot_id": "snap2", "session_id": session["session_id"],
                                "graph_binding": {"state": "pending",
                                                   "previous": {"graph_id": "g-prev"}}})
        record = {"schema_version": 1, "task_id": "mt-queued", "session_id": "s1",
                  "repository_id": "r-fixture",
                  "source_range": {"from_seq": 1, "through_seq": 1},
                  "accepted_snapshot": "c1", "requested_outputs": ["graph"],
                  "access_manifest_hash": None, "state": "queued", "attempt": 0,
                  "worker_session": None,
                  "artifacts": {"stage": {"stage_id": "job-1:1"},
                                "graph": {"state": "ready", "graph_id": "g-queued"}},
                  "error": None, "worktree": "/w1", "project_id": "p1",
                  "profile_digest": None, "notes_sync": None,
                  "created_at": 1.0, "updated_at": 1.0}
        with self.store.db:
            self.store.db.execute(
                f"INSERT INTO maintenance_tasks ({','.join(maintenance.TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(maintenance.TASK_COLUMNS))})",
                [json.dumps(record[column]) if column in maintenance.TASK_JSON_FIELDS
                 and record[column] is not None else record[column]
                 for column in maintenance.TASK_COLUMNS])
        references = cli.graph_retention_references(self.store)
        self.assertEqual(references["g-new"], [{
            "kind": "stage_binding",
            "where": str(bindings / "mt-new.json"), "worktree": "/w1",
            "task_id": "mt-new", "binding": "/nowhere.json"}])
        self.assertEqual(references["g-other"][0]["task_id"], "mt-other")
        self.assertNotIn("g-old", references)  # superseded on its worktree
        self.assertEqual(references["g-snap"], [{
            "kind": "snapshot",
            "where": "snapshot snap1 of session " + session["session_id"],
            "session_id": session["session_id"], "session_active": True}])
        self.assertEqual(references["g-prev"][0]["kind"], "snapshot")  # historical evidence
        self.assertEqual(references["g-queued"], [{
            "kind": "maintenance_task", "where": "task mt-queued",
            "task_id": "mt-queued", "state": "queued", "unfinished": True}])

    def test_stage_bindings_group_by_realpath(self):
        """Two spellings of one worktree (a symlinked alias, as on the host's
        TMPDIR) are ONE worktree: only the newest stage binding protects, and
        the older binding under the other spelling is superseded history —
        never a second protecting group."""
        from agent_harness import graph as graph_module
        real = self.dir / "worktree"
        real.mkdir()
        alias = self.dir / "alias"
        alias.symlink_to(real)
        for task_id, spelling, graph_id, created in (
                ("mt-older", str(real), "g-stale", 1.0),
                ("mt-newer", str(alias), "g-fresh", 2.0)):
            graph_module.write_stage_binding(self.store.root, {
                "schema": graph_module.STAGE_BINDING_SCHEMA, "task_id": task_id,
                "stage_id": "job-1:1", "repository": {"id": "r-fixture"},
                "worktree": {"root": spelling}, "scope": ".", "snapshot": "c1",
                "tree": "t1", "graph_id": graph_id, "artifact": "/nowhere",
                "binding": "/nowhere.json", "created_at": created})
        references = cli.graph_retention_references(self.store)
        self.assertEqual(references["g-fresh"][0]["kind"], "stage_binding")
        self.assertNotIn("g-stale", references)  # superseded through the alias

    def test_the_collector_changes_nothing(self):
        binding = str(self.runtime / "graphs" / "bindings" / "b.json")
        self.store.save({"id": "j00000000001", "status": "running",
                         "graph": {"graph_id": "g-one", "binding": binding}})
        self.write_call("aaaaaaaaaaaa", "g-one", binding,
                        status={"state": "running", "created_at": 1000.0})
        (self.runtime / "stages" / "j00000000001").mkdir(parents=True)
        (self.runtime / "stages" / "j00000000001" / "001.json").write_text(
            json.dumps({"job_graph": {"graph_id": "g-one"}}))
        directory = self.runtime / "graphs" / BINDINGS_DIR_NAME
        directory.mkdir(parents=True)
        (directory / "b.json").write_text(json.dumps({"graph_id": "g-one"}))
        before = {path: value for path, value in graph_tests.tree_state(self.runtime).items()
                  if not path.startswith("state.sqlite3")}
        references = cli.graph_retention_references(self.store)
        self.assertTrue(references["g-one"])
        after = {path: value for path, value in graph_tests.tree_state(self.runtime).items()
                 if not path.startswith("state.sqlite3")}
        self.assertEqual(after, before)


# --------------------------------------------------------------------------
# `graph prune --dry-run` through the real CLI
# --------------------------------------------------------------------------


# The one shared unfreeze-and-remove helper (7b review carry-over): this
# module's cleanup uses the same function graph pruning and the maintenance
# queue use, instead of a third private copy.
force_remove = remove_frozen_tree


class _PruneRuntimeCase(unittest.TestCase):
    """Shared fixture: a repo, a profile home with graphify enabled, a Store
    and a GraphStore with the fake builder/toolchain (no Graphify run)."""

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = graph_tests.make_repo(self.dir / "repo")
        self.home = graph_tests.make_home(self.dir / "home",
                                          graphify={"enabled": True, "python": sys.executable})
        self.store = Store(self.home / ".runtime")
        self.builds = 0
        self.graphs = GraphStore(self.store.root,
                                 GraphifySettings(enabled=True, python=sys.executable),
                                 toolchain=dict(graph_tests.FAKE_TOOLCHAIN), builder=self.builder)

    def tearDown(self):
        self.store.db.close()
        force_remove(self.dir)

    def builder(self, source, out_dir):
        self.builds += 1
        return graph_tests.write_fake_build(graph_tests.fake_graph(Path(source)), Path(out_dir))

    def prune(self, *argv):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                cli.main(["--home", str(self.home), "graph", "prune", *argv])
                code = 0
            except SystemExit as exit_request:
                code = exit_request.code
        return code, (json.loads(output.getvalue()) if output.getvalue().strip() else None), \
            errors.getvalue()

    def runtime_state(self):
        """Hash the runtime minus the Store's own sqlite plumbing: opening the
        Store (which the controller command does) touches its -shm file."""
        return {path: value for path, value in graph_tests.tree_state(self.store.root).items()
                if not path.startswith("state.sqlite3")}

    def outside_state(self):
        """Hash every runtime file outside ``graphs/`` (A2 containment proof)."""
        return {path: value for path, value in self.runtime_state().items()
                if not path.startswith("graphs/")}

    def age_graph(self, result, *, created_at=None, last_used=None):
        """Age one prepared graph's manifest and/or usage stamp."""
        graph_id = result["graph_id"]
        if created_at is not None:
            manifest_path = Path(result["artifact"]) / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["created_at"] = created_at
            manifest_path.write_text(json.dumps(manifest, indent=2))
        if last_used is not None:
            directory = self.store.root / "graphs" / USAGE_DIR_NAME
            directory.mkdir(parents=True, exist_ok=True)
            (directory / graph_id).write_text(json.dumps(
                {"graph_id": graph_id, "last_used": last_used,
                 "repository": "r-fixture", "scope": "."}))

    @staticmethod
    def age_file(path, mtime):
        """Set one file's mtime."""
        os.utime(path, (mtime, mtime))


class PruneDryRunCase(_PruneRuntimeCase):
    """`graph prune --dry-run` through the real CLI over a fixture runtime."""

    def test_dry_run_reports_every_decision_and_deletes_nothing(self):
        folder = Folder(self.repo)
        kept = self.graphs.prepare(folder)
        self.assertEqual(kept["status"], "ready", kept)
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef second():\n    return 2\n", encoding="utf-8")
        gone = self.graphs.prepare(folder)
        self.assertEqual(gone["status"], "ready", gone)
        self.assertNotEqual(kept["graph_id"], gone["graph_id"])
        kept_binding = self.graphs.write_binding(kept)
        gone_binding = self.graphs.write_binding(gone)
        kept_id, gone_id = kept["graph_id"], gone["graph_id"]

        now = time.time()
        old = now - 30 * 86400
        # Age the second artifact, its use stamp and its binding; the first
        # stays fresh (it was prepared moments ago).
        manifest_path = Path(gone["artifact"]) / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["created_at"] = old
        manifest_path.write_text(json.dumps(manifest, indent=2))
        usage_gone = self.store.root / "graphs" / USAGE_DIR_NAME / gone_id
        usage_gone.write_text(json.dumps({"graph_id": gone_id, "last_used": old,
                                          "repository": "r-fixture", "scope": "."}))
        os.utime(gone_binding, (old, old))
        # A protecting neighbourhood for the fresh artifact: an active call,
        # a paused job pinning a review retry, and that job's stage archive.
        call_dir = self.store.root / "calls" / "aaaaaaaaaaaa"
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": "aaaaaaaaaaaa", "created_at": now,
             "graph": {"graph_id": kept_id, "binding": str(kept_binding)}}))
        (call_dir / "status.json").write_text(
            json.dumps({"state": "running", "created_at": now}))
        self.store.save({"id": "jjjjjjjjjjj1", "status": "paused_usage",
                         "review_retry_graph": {"graph_id": kept_id,
                                                "binding": str(kept_binding)}})
        (self.store.root / "stages" / "jjjjjjjjjjj1").mkdir(parents=True)
        (self.store.root / "stages" / "jjjjjjjjjjj1" / "001.json").write_text(json.dumps(
            {"graphs": [{"graph_id": kept_id}], "job_graph": {"graph_id": kept_id}}))
        # History for the aged artifact: a finished call, a completed job and
        # that job's stage archive — every reference expired.
        old_call = self.store.root / "calls" / "bbbbbbbbbbbb"
        old_call.mkdir(parents=True)
        (old_call / "call.json").write_text(json.dumps(
            {"call_id": "bbbbbbbbbbbb", "created_at": old,
             "graph": {"graph_id": gone_id, "binding": str(gone_binding)}}))
        (old_call / "status.json").write_text(
            json.dumps({"state": "finished", "finished_at": old, "created_at": old}))
        self.store.save({"id": "jjjjjjjjjjj2", "status": "completed",
                         "graph": {"graph_id": gone_id, "binding": str(gone_binding)}})
        (self.store.root / "stages" / "jjjjjjjjjjj2").mkdir(parents=True)
        (self.store.root / "stages" / "jjjjjjjjjjj2" / "001.json").write_text(json.dumps(
            {"job_graph": {"graph_id": gone_id}}))
        # Dangling bindings: one old, one young.
        missing = self.store.root / "graphs" / "r-fixture" / "_root" / "g-never"
        bindings = self.store.root / "graphs" / BINDINGS_DIR_NAME
        (bindings / "b-dangling-old.json").write_text(json.dumps(
            {"schema": BINDING_SCHEMA, "binding_id": "b-dangling-old",
             "graph_id": "g-never", "artifact": str(missing)}))
        os.utime(bindings / "b-dangling-old.json", (old, old))
        (bindings / "b-dangling-young.json").write_text(json.dumps(
            {"schema": BINDING_SCHEMA, "binding_id": "b-dangling-young",
             "graph_id": "g-never", "artifact": str(missing)}))
        # Build staging: one stale leftover, one live preparation; and trash.
        stale = self.store.root / "graphs" / ".staging" / "prep-deadbeef"
        stale.mkdir(parents=True)
        os.utime(stale, (old, old))
        live = self.store.root / "graphs" / ".staging" / "prep-live"
        live.mkdir(parents=True)
        trash = self.store.root / "graphs" / TRASH_DIR_NAME / gone_id
        trash.mkdir(parents=True)
        (trash / "manifest.json").write_text("{}")
        lock_kept = self.store.root / "graphs" / ".locks" / f"graph-{kept_id}.lock"
        lock_gone = self.store.root / "graphs" / ".locks" / f"graph-{gone_id}.lock"
        self.assertTrue(lock_kept.is_file() and lock_gone.is_file())

        before = self.runtime_state()
        code, report, errors = self.prune("--dry-run", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(self.runtime_state(), before)  # reports only; deletes nothing

        self.assertEqual(report["schema"], "agent-manager-graph-retention/2")
        self.assertEqual(report["older_than_days"], 7.0)
        self.assertTrue(report["dry_run"] and report["deletes_nothing"])
        entries = {entry["graph_id"]: entry for entry in report["artifacts"]}
        self.assertEqual(set(entries), {kept_id, gone_id})
        fresh = entries[kept_id]
        self.assertEqual(fresh["decision"], "keep")
        self.assertEqual({ref["kind"] for ref in fresh["references"]},
                         {"binding", "call", "job", "stage_archive"})
        self.assertTrue(all(ref["protecting"] for ref in fresh["references"]))
        self.assertTrue(any("recent use" in reason for reason in fresh["reasons"]))
        self.assertEqual(fresh["last_used_from"], "usage")
        self.assertEqual(fresh["repository"], repository_identity(folder))
        self.assertEqual(fresh["scope"], ".")
        self.assertGreater(fresh["size_bytes"], 0)
        aged = entries[gone_id]
        self.assertEqual(aged["decision"], "delete")
        self.assertEqual(aged["reasons"], ["no protecting reference and older than the cutoff"])
        self.assertEqual([ref["protecting"] for ref in aged["references"]], [False] * 4)
        self.assertEqual(aged["last_used"], old)
        self.assertEqual(aged["last_used_from"], "usage")

        binding_decisions = {Path(entry["binding"]).name: entry
                             for entry in report["bindings"]}
        self.assertEqual(binding_decisions[Path(kept_binding).name]["decision"], "keep")
        self.assertEqual(binding_decisions[Path(gone_binding).name]["decision"], "delete")
        self.assertEqual(binding_decisions["b-dangling-old.json"]["decision"], "delete")
        self.assertEqual(binding_decisions["b-dangling-young.json"]["decision"], "keep")

        staging = {Path(entry["path"]).name: entry for entry in report["staging"]}
        self.assertEqual(staging["prep-deadbeef"]["decision"], "delete")
        self.assertEqual(staging["prep-live"]["decision"], "keep")

        self.assertEqual([entry["path"] for entry in report["trash"]], [str(trash)])
        self.assertEqual([entry["path"] for entry in report["usage_files"]], [str(usage_gone)])
        self.assertEqual([entry["path"] for entry in report["lock_files"]], [str(lock_gone)])
        self.assertEqual(report["counts"], {
            "artifacts": 2, "artifacts_keep": 1, "artifacts_delete": 1,
            "bindings": 4, "bindings_delete": 2,
            "staging": 2, "staging_delete": 1,
            "trash": 1, "usage_files": 1, "lock_files": 1})
        self.assertEqual(report["bytes_would_free"],
                         dir_size(gone["artifact"]) + Path(gone_binding).stat().st_size
                         + (bindings / "b-dangling-old.json").stat().st_size
                         + dir_size(stale) + dir_size(trash)
                         + usage_gone.stat().st_size + lock_gone.stat().st_size)

    def test_default_threshold_keeps_fresh_unreferenced_artifacts(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        code, report, errors = self.prune("--dry-run")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(report["older_than_days"], 7.0)
        entry = report["artifacts"][0]
        self.assertEqual(entry["decision"], "keep")
        self.assertEqual(entry["references"], [])
        reasons = " ".join(entry["reasons"])
        self.assertIn("recent use", reasons)
        self.assertIn("younger than the cutoff", reasons)
        self.assertEqual(report["counts"]["artifacts_delete"], 0)
        self.assertEqual(report["bytes_would_free"], 0)

    def test_without_dry_run_the_real_prune_keeps_recent_graphs(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        before_outside = self.outside_state()
        code, report, errors = self.prune()
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(report["status"], "pruned")
        self.assertFalse(report["dry_run"] or report["deletes_nothing"])
        # The freshly prepared graph is protected by recent use: kept.
        entry = report["artifacts"][0]
        self.assertEqual(entry["decision"], "keep")
        self.assertEqual(entry["outcome"], "kept")
        self.assertTrue(any("recent use" in reason for reason in entry["reasons"]))
        self.assertTrue(Path(result["artifact"]).is_dir())
        self.assertTrue((self.store.root / "graphs" / USAGE_DIR_NAME /
                         result["graph_id"]).is_file())
        self.assertEqual(report["counts"]["artifacts_delete"], 0)
        self.assertEqual(report["bytes_freed"], 0)
        self.assertEqual(report["deleted"], {"artifacts": [], "bindings": [], "staging": [],
                                              "trash": [], "usage_files": [], "lock_files": []})
        # Everything outside graphs/ (calls, jobs, approvals, events) and the
        # fresh artifact itself are untouched.
        self.assertEqual(self.outside_state(), before_outside)
        self.assertTrue(Path(result["artifact"]).is_dir())


# --------------------------------------------------------------------------
# The real prune (A2)
# --------------------------------------------------------------------------


class PruneRealRunCase(_PruneRuntimeCase):
    """``GraphStore.prune`` and ``graph prune`` executing the plan for real.

    Every test proves one safety property of the deletion path: exact
    dry-run equality and freed bytes, containment (nothing outside
    ``<runtime>/graphs/`` changes, symlinks are never followed), the prune
    flock (a concurrent prune reports ``busy``), the per-artifact lock with
    its re-checks and rename-back, crash recovery of half-finished
    deletions, held lock files, per-item errors, and prepare staying correct
    before, during and after a prune.
    """

    # -- the headline property: the real run is the dry run, executed -------

    def test_the_real_run_deletes_exactly_the_dry_run_list(self):
        folder = Folder(self.repo)
        now, old = time.time(), time.time() - 30 * 86400
        kept = self.graphs.prepare(folder)
        self.assertEqual(kept["status"], "ready", kept)
        gone = self.graphs.prepare(folder, scope="lib")   # its own scope directory
        self.assertEqual(gone["status"], "ready", gone)
        kept_id, gone_id = kept["graph_id"], gone["graph_id"]
        self.assertNotEqual(kept_id, gone_id)
        kept_binding = self.graphs.write_binding(kept)
        gone_binding = self.graphs.write_binding(gone)
        self.age_graph(gone, created_at=old, last_used=old)
        self.age_file(gone_binding, old)
        # A second repository holding one old, unreferenced artifact: deleting
        # it must also remove the emptied repository directory.
        planted = self.store.root / "graphs" / "r-other" / "_root" / "g-planted"
        planted.mkdir(parents=True)
        (planted / "manifest.json").write_text(json.dumps({
            "schema": "agent-manager-graph/1", "graph_id": "g-planted",
            "status": "complete", "created_at": old,
            "repository": {"id": "r-other"}, "scope": {"relative": "."}}))
        (planted / "graph.json").write_text("{}")
        self.age_file(planted / "manifest.json", old)
        repository_id = repository_identity(folder)
        # A protecting neighbourhood for the fresh artifact.
        call_dir = self.store.root / "calls" / "aaaaaaaaaaaa"
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": "aaaaaaaaaaaa", "created_at": now,
             "graph": {"graph_id": kept_id, "binding": str(kept_binding)}}))
        (call_dir / "status.json").write_text(
            json.dumps({"state": "running", "created_at": now}))
        self.store.save({"id": "jjjjjjjjjjj1", "status": "paused_usage",
                         "review_retry_graph": {"graph_id": kept_id,
                                                "binding": str(kept_binding)}})
        (self.store.root / "stages" / "jjjjjjjjjjj1").mkdir(parents=True)
        (self.store.root / "stages" / "jjjjjjjjjjj1" / "001.json").write_text(json.dumps(
            {"graphs": [{"graph_id": kept_id}], "job_graph": {"graph_id": kept_id}}))
        # Expired history for the aged artifact: a finished call, a completed
        # job and that job's stage archive — every reference expired.
        old_call = self.store.root / "calls" / "bbbbbbbbbbbb"
        old_call.mkdir(parents=True)
        (old_call / "call.json").write_text(json.dumps(
            {"call_id": "bbbbbbbbbbbb", "created_at": old,
             "graph": {"graph_id": gone_id, "binding": str(gone_binding)}}))
        (old_call / "status.json").write_text(
            json.dumps({"state": "finished", "finished_at": old, "created_at": old}))
        self.store.save({"id": "jjjjjjjjjjj2", "status": "completed",
                         "graph": {"graph_id": gone_id, "binding": str(gone_binding)}})
        (self.store.root / "stages" / "jjjjjjjjjjj2").mkdir(parents=True)
        (self.store.root / "stages" / "jjjjjjjjjjj2" / "001.json").write_text(json.dumps(
            {"job_graph": {"graph_id": gone_id}}))
        # Dangling bindings (one old, one young), stale and live staging, and
        # a trash leftover from an earlier interrupted prune.
        missing = self.store.root / "graphs" / "r-fixture" / "_root" / "g-never"
        bindings = self.store.root / "graphs" / BINDINGS_DIR_NAME
        (bindings / "b-dangling-old.json").write_text(json.dumps(
            {"schema": BINDING_SCHEMA, "binding_id": "b-dangling-old",
             "graph_id": "g-never", "artifact": str(missing)}))
        self.age_file(bindings / "b-dangling-old.json", old)
        (bindings / "b-dangling-young.json").write_text(json.dumps(
            {"schema": BINDING_SCHEMA, "binding_id": "b-dangling-young",
             "graph_id": "g-never", "artifact": str(missing)}))
        stale = self.store.root / "graphs" / ".staging" / "prep-stale"
        stale.mkdir(parents=True)
        (stale / "corpus").mkdir()
        self.age_file(stale, old)
        live = self.store.root / "graphs" / ".staging" / "prep-live"
        live.mkdir(parents=True)
        trash = self.store.root / "graphs" / TRASH_DIR_NAME / "g-crashed-abcdef"
        trash.mkdir(parents=True)
        (trash / "manifest.json").write_text("{}")
        graphs_root = self.store.root / "graphs"
        lock_kept = graphs_root / ".locks" / f"graph-{kept_id}.lock"
        lock_gone = graphs_root / ".locks" / f"graph-{gone_id}.lock"
        usage_kept = graphs_root / USAGE_DIR_NAME / kept_id
        usage_gone = graphs_root / USAGE_DIR_NAME / gone_id
        self.assertTrue(lock_kept.is_file() and lock_gone.is_file())
        self.assertTrue(usage_kept.is_file() and usage_gone.is_file())

        # The dry run reports exactly the plan and deletes nothing.
        before = self.runtime_state()
        code, dry, errors = self.prune("--dry-run", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(self.runtime_state(), before)

        before_outside = self.outside_state()
        kept_tree = graph_tests.tree_state(kept["artifact"])
        live_tree = graph_tests.tree_state(live)
        bindings_tree = graph_tests.tree_state(bindings)

        code, real, errors = self.prune("--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(real["status"], "pruned")

        # Deleted artifacts == the dry-run list, and nothing else.
        dry_artifacts = {entry["path"] for entry in dry["artifacts"]
                         if entry["decision"] == "delete"}
        self.assertEqual(dry_artifacts, {str(gone["artifact"]), str(planted)})
        self.assertEqual(set(real["deleted"]["artifacts"]), dry_artifacts)
        self.assertEqual({entry["graph_id"]: entry["outcome"] for entry in real["artifacts"]},
                         {kept_id: "kept", gone_id: "deleted", "g-planted": "deleted"})
        self.assertFalse(Path(gone["artifact"]).exists())
        self.assertFalse(planted.exists())

        # Bindings: the aged artifact's and the old dangling one go; the fresh
        # and young dangling ones stay byte-identical.
        dry_bindings = {Path(entry["binding"]).name for entry in dry["bindings"]
                        if entry["decision"] == "delete"}
        self.assertEqual(dry_bindings, {Path(gone_binding).name, "b-dangling-old.json"})
        self.assertEqual({Path(path).name for path in real["deleted"]["bindings"]},
                         dry_bindings)
        survivors = set(bindings_tree) - dry_bindings
        self.assertEqual(graph_tests.tree_state(bindings),
                         {name: bindings_tree[name] for name in survivors})

        # Staging: the stale entry goes, the live one stays untouched.
        self.assertEqual({Path(path).name for path in real["deleted"]["staging"]},
                         {"prep-stale"})
        self.assertFalse(stale.exists())
        self.assertEqual(graph_tests.tree_state(live), live_tree)

        # Trash: the leftover is gone and nothing new was left behind.
        self.assertEqual({Path(path).name for path in real["deleted"]["trash"]},
                         {"g-crashed-abcdef"})
        self.assertFalse(trash.exists())
        self.assertEqual(os.listdir(graphs_root / TRASH_DIR_NAME), [])

        # Usage stamps and lock files follow their artifacts.
        self.assertEqual({Path(path).name for path in real["deleted"]["usage_files"]},
                         {gone_id})
        self.assertFalse(usage_gone.exists())
        self.assertTrue(usage_kept.is_file())
        self.assertEqual({Path(path).name for path in real["deleted"]["lock_files"]},
                         {f"graph-{gone_id}.lock"})
        self.assertFalse(lock_gone.exists())
        self.assertTrue(lock_kept.is_file())

        # Empty scope/repository directories are removed; the live ones stay.
        removed = {Path(path).name for path in real["removed_directories"]}
        self.assertIn("lib", removed)
        self.assertIn("r-other", removed)
        self.assertFalse((graphs_root / repository_id / "lib").exists())
        self.assertFalse((graphs_root / "r-other").exists())
        self.assertTrue((graphs_root / repository_id / "_root").is_dir())

        # Freed exactly the promised bytes; every count adds up; no errors.
        self.assertEqual(real["bytes_freed"], dry["bytes_would_free"])
        self.assertEqual((real["counts"]["artifacts_deleted"],
                          real["counts"]["bindings_deleted"],
                          real["counts"]["staging_deleted"],
                          real["counts"]["trash_deleted"],
                          real["counts"]["usage_files_deleted"],
                          real["counts"]["lock_files_deleted"]),
                         (2, 2, 1, 1, 1, 1))
        self.assertEqual(real["errors"], [])

        # The protected artifact and everything outside graphs/ are untouched.
        self.assertEqual(graph_tests.tree_state(kept["artifact"]), kept_tree)
        self.assertEqual(self.outside_state(), before_outside)

    # -- Task 7b: accepted stages, active snapshots, unfinished tasks -----

    def active_checkpoint_world(self):
        """One aged, otherwise-unreferenced graph plus the Task 7b protection
        facts around it: a settled accepted-stage refresh (whose stage binding
        is the worktree's newest), an active session's state snapshot naming
        the graph, and an unfinished maintenance task holding it."""
        from agent_harness import graph as graph_module, maintenance
        from agent_harness.context import ContextStore
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        graph_id = result["graph_id"]
        old = time.time() - 30 * 86400
        self.age_graph(result, created_at=old, last_used=old)
        binding = self.graphs.write_binding(result)
        self.age_file(binding, old)
        # The accepted stage's published stage binding (the newest for the
        # worktree — an older one for another graph must not protect it).
        bindings = self.store.root / "graphs" / "stage-bindings"
        graph_module.write_stage_binding(self.store.root, {
            "schema": graph_module.STAGE_BINDING_SCHEMA, "task_id": "mt-older",
            "stage_id": "job-1:1", "repository": {"id": repository_identity(Folder(self.repo))},
            "worktree": {"root": str(Folder(self.repo).root)}, "scope": ".",
            "snapshot": "c0", "tree": "t0", "graph_id": "g-superseded",
            "artifact": "/nowhere", "binding": "/nowhere.json", "created_at": 1.0})
        graph_module.write_stage_binding(self.store.root, {
            "schema": graph_module.STAGE_BINDING_SCHEMA, "task_id": "mt-accepted",
            "stage_id": "job-1:2", "repository": {"id": repository_identity(Folder(self.repo))},
            "worktree": {"root": str(Folder(self.repo).root)}, "scope": ".",
            "snapshot": "c1", "tree": "t1", "graph_id": graph_id,
            "artifact": result["artifact"], "binding": str(binding), "created_at": 2.0})
        # An active session whose saved state snapshot reports the graph.
        contexts = ContextStore(self.store)
        session = contexts.open_session({"host": "claude", "host_session_id": "hs1",
                                         "repository_id": repository_identity(Folder(self.repo)),
                                         "worktree": str(Folder(self.repo).root)})
        contexts.save_snapshot({"snapshot_id": "snap1", "session_id": session["session_id"],
                                "graph_binding": {"graph_id": graph_id,
                                                  "freshness": "matches_working_tree"}})
        # An unfinished maintenance task holding the graph (a queued refresh
        # whose bridge op already recorded a ready result).
        record = {"schema_version": 1, "task_id": "mt-queued", "session_id": "s1",
                  "repository_id": repository_identity(Folder(self.repo)),
                  "source_range": {"from_seq": 1, "through_seq": 1},
                  "accepted_snapshot": "c1", "requested_outputs": ["graph"],
                  "access_manifest_hash": None, "state": "queued", "attempt": 0,
                  "worker_session": None,
                  "artifacts": {"stage": {"stage_id": "job-1:2"},
                                "graph": {"state": "ready", "graph_id": graph_id}},
                  "error": None, "worktree": str(Folder(self.repo).root),
                  "project_id": "p1", "profile_digest": None, "notes_sync": None,
                  "created_at": 1.0, "updated_at": 1.0}
        with self.store.db:
            self.store.db.execute(
                f"INSERT INTO maintenance_tasks ({','.join(maintenance.TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(maintenance.TASK_COLUMNS))})",
                [json.dumps(record[column]) if column in maintenance.TASK_JSON_FIELDS
                 and record[column] is not None else record[column]
                 for column in maintenance.TASK_COLUMNS])
        return result, binding, graph_id

    def test_active_checkpoint_keeps_graph_from_pruning(self):
        """The named Task 7 test: an accepted stage's checkpoint — its stage
        binding, an active session's snapshot of it, an unfinished task —
        keeps its graph from pruning, in the preview and in a real run."""
        result, binding, graph_id = self.active_checkpoint_world()
        # The dry-run preview names every protection and deletes nothing.
        code, dry, errors = self.prune("--dry-run", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        entry = next(item for item in dry["artifacts"] if item["graph_id"] == graph_id)
        self.assertEqual(entry["decision"], "keep")
        reasons = entry["references"]
        kinds = {reference["kind"] for reference in reasons if reference["protecting"]}
        self.assertEqual(kinds, {"stage_binding", "snapshot", "maintenance_task"})
        # The superseded older stage binding is history, not protection.
        self.assertNotIn("g-superseded", dry["artifacts"] and
                         {item["graph_id"] for item in dry["artifacts"]})
        # A real prune keeps the artifact, its binding and the stage binding.
        code, real, errors = self.prune("--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertTrue(Path(result["artifact"]).is_dir())
        self.assertTrue(Path(binding).is_file())
        self.assertTrue((self.store.root / "graphs" / "stage-bindings"
                         / "mt-accepted.json").is_file())
        kept = next(item for item in real["artifacts"] if item["graph_id"] == graph_id)
        self.assertEqual(kept["outcome"], "kept")

    def test_the_export_sweep_runs_through_the_cli(self):
        """`graph prune` sweeps settled and orphaned exports, keeps a
        retryable task's export, and unfreezes what it removes."""
        from agent_harness import maintenance
        exports = self.store.root / "graphs" / ".staging" / "exports"
        for name in ("mt-settled", "mt-held", "mt-orphan"):
            directory = exports / name
            directory.mkdir(parents=True)
            (directory / "lib").mkdir()
            (directory / "lib" / "core.py").write_text("x = 1\n", encoding="utf-8")
            for path in (directory, directory / "lib", directory / "lib" / "core.py"):
                os.chmod(path, 0o555 if path.is_dir() else 0o444)
            self.age_file(directory, time.time() - 30 * 86400)
        for task_id, state in (("mt-settled", "done"), ("mt-held", "held")):
            artifacts = {"stage": {"stage_id": "job-1:1"}}
            if state == "done":
                # A settled refresh record: only then may the export go.
                artifacts["graph"] = {"state": "ready", "graph_id": "g-x"}
            record = {"schema_version": 1, "task_id": task_id, "session_id": "s1",
                      "repository_id": "r-fixture",
                      "source_range": {"from_seq": 1, "through_seq": 1},
                      "accepted_snapshot": "c1", "requested_outputs": ["graph"],
                      "access_manifest_hash": None, "state": state, "attempt": 0,
                      "worker_session": None,
                      "artifacts": artifacts,
                      "error": None, "worktree": "/w1", "project_id": "p1",
                      "profile_digest": None, "notes_sync": None,
                      "created_at": 1.0, "updated_at": 1.0}
            with self.store.db:
                self.store.db.execute(
                    f"INSERT INTO maintenance_tasks ({','.join(maintenance.TASK_COLUMNS)}) "
                    f"VALUES ({','.join('?' * len(maintenance.TASK_COLUMNS))})",
                    [json.dumps(record[column]) if column in maintenance.TASK_JSON_FIELDS
                     and record[column] is not None else record[column]
                     for column in maintenance.TASK_COLUMNS])
        code, dry, errors = self.prune("--dry-run", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        decisions = {Path(entry["path"]).name: entry for entry in dry["staging"]}
        self.assertEqual(decisions["mt-settled"]["decision"], "delete")
        self.assertEqual(decisions["mt-orphan"]["decision"], "delete")
        self.assertEqual(decisions["mt-held"]["decision"], "keep")
        code, real, errors = self.prune("--older-than", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("error:", errors)
        self.assertEqual(real["errors"], [])
        self.assertFalse((exports / "mt-settled").exists())
        self.assertFalse((exports / "mt-orphan").exists())
        self.assertTrue((exports / "mt-held").is_dir())

    def test_frozen_removal_is_one_shared_helper(self):
        """The unfreeze-and-remove behavior (7b review carry-over) lives in
        ONE place — graph.remove_frozen_tree — reused by graph.py,
        maintenance.py and this test module's force_remove, instead of three
        copies that can drift."""
        from agent_harness import graph as graph_module, maintenance
        self.assertIs(maintenance.remove_frozen_tree, graph_module.remove_frozen_tree)
        self.assertIs(force_remove, graph_module.remove_frozen_tree)
        frozen = self.store.root / "frozen-export"
        (frozen / "lib").mkdir(parents=True)
        (frozen / "lib" / "core.py").write_text("x = 1\n", encoding="utf-8")
        for path in (frozen, frozen / "lib", frozen / "lib" / "core.py"):
            os.chmod(path, 0o555 if path.is_dir() else 0o444)
        graph_module.remove_frozen_tree(frozen)
        self.assertFalse(frozen.exists())

    # -- the prune flock -----------------------------------------------------

    def test_a_second_concurrent_prune_reports_busy_and_deletes_nothing(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        old = time.time() - 30 * 86400
        self.age_graph(result, created_at=old, last_used=old)
        usage = self.store.root / "graphs" / USAGE_DIR_NAME / result["graph_id"]
        lock = self.store.root / "graphs" / ".locks" / f"graph-{result['graph_id']}.lock"
        locks = self.store.root / "graphs" / ".locks"
        locks.mkdir(parents=True, exist_ok=True)
        fd = os.open(locks / "prune.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)   # another prune is running
            report = self.graphs.prune({}, time.time(), 7.0)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(report["status"], "busy")
        self.assertTrue(report["deletes_nothing"])
        self.assertIn("another prune", report["reason"])
        self.assertTrue(Path(result["artifact"]).is_dir())
        self.assertTrue(usage.is_file() and lock.is_file())

    # -- crash recovery -------------------------------------------------------

    def test_crash_leftovers_are_cleaned_by_the_next_prune(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        old = time.time() - 30 * 86400
        self.age_graph(result, created_at=old, last_used=old)
        graph_id = result["graph_id"]
        # A prune crashed after the rename into trash but before the removal,
        # the usage cleanup and the lock cleanup: the classic half-finished
        # state, plus a stale staging entry from the same crash.
        artifact_dir = Path(result["artifact"])
        trash = self.store.root / "graphs" / TRASH_DIR_NAME / f"{graph_id}-deadbeef"
        trash.mkdir(parents=True)
        os.rename(artifact_dir, trash)
        stale = self.store.root / "graphs" / ".staging" / "prep-crashed"
        stale.mkdir(parents=True)
        self.age_file(stale, old)
        usage = self.store.root / "graphs" / USAGE_DIR_NAME / graph_id
        lock = self.store.root / "graphs" / ".locks" / f"graph-{graph_id}.lock"
        self.assertTrue(usage.is_file() and lock.is_file())

        report = self.graphs.prune({}, time.time(), 7.0)
        self.assertEqual(report["status"], "pruned")
        self.assertFalse(trash.exists())
        self.assertFalse(usage.exists())
        self.assertFalse(lock.exists())
        self.assertFalse(artifact_dir.exists())
        self.assertFalse(stale.exists())
        self.assertFalse(artifact_dir.parent.exists())   # emptied scope directory
        # Everything is reported with its crash-recovery reason.
        self.assertEqual({Path(path).name for path in report["deleted"]["trash"]},
                         {trash.name})
        self.assertEqual({Path(path).name for path in report["deleted"]["usage_files"]},
                         {graph_id})
        self.assertEqual({Path(path).name for path in report["deleted"]["lock_files"]},
                         {lock.name})
        usage_entry = next(entry for entry in report["usage_files"]
                           if entry["graph_id"] == graph_id)
        self.assertIn("crash recovery", usage_entry["reason"])
        self.assertEqual(report["errors"], [])

    # -- the re-check and the rename-back --------------------------------------

    def test_rename_back_when_a_binding_appears_between_decision_and_deletion(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        old = time.time() - 30 * 86400
        self.age_graph(result, created_at=old, last_used=old)
        graph_id = result["graph_id"]
        real_bindings = graph_module._binding_references
        rechecks = []

        def injected(runtime, graph_id):
            records = list(real_bindings(runtime, graph_id))
            rechecks.append(graph_id)
            if len(rechecks) == 2:   # the re-check after the rename
                records.append({"kind": "binding", "where": "injected",
                                "path": "injected-b-fresh.json", "mtime": time.time()})
            return records

        with mock.patch.object(graph_module, "_binding_references", injected):
            report = self.graphs.prune({}, time.time(), 7.0)
        self.assertEqual(report["status"], "pruned")
        self.assertEqual(rechecks, [graph_id, graph_id])   # before and after the rename
        entry = report["artifacts"][0]
        self.assertEqual(entry["decision"], "delete")
        self.assertEqual(entry["outcome"], "kept")
        self.assertTrue(any("injected-b-fresh.json" in reason for reason in entry["reasons"]))
        # The artifact was renamed back into its published place.
        self.assertTrue(Path(result["artifact"]).is_dir())
        self.assertEqual(os.listdir(self.store.root / "graphs" / TRASH_DIR_NAME), [])
        self.assertTrue((self.store.root / "graphs" / USAGE_DIR_NAME / graph_id).is_file())
        self.assertTrue((self.store.root / "graphs" / ".locks" /
                         f"graph-{graph_id}.lock").is_file())
        self.assertEqual(report["deleted"], {"artifacts": [], "bindings": [], "staging": [],
                                              "trash": [], "usage_files": [], "lock_files": []})
        self.assertEqual(report["bytes_freed"], 0)

    def test_a_prepare_racing_prune_never_dangles_a_fresh_binding(self):
        folder = Folder(self.repo)
        first = self.graphs.prepare(folder)
        self.assertEqual(first["status"], "ready", first)
        old = time.time() - 30 * 86400
        self.age_graph(first, created_at=old, last_used=old)
        results = {}
        prepare_inside_lock = threading.Event()
        prepare_may_finish = threading.Event()
        pruner_wants_lock = threading.Event()
        original_record = GraphStore._record_usage
        original_lock = GraphStore._artifact_lock

        def slow_record(self, graph_id, repository_id, scope_relative):
            prepare_inside_lock.set()    # the prepare holds the artifact lock
            prepare_may_finish.wait(10)  # let the prune reach it and wait
            original_record(self, graph_id, repository_id, scope_relative)

        def run_prepare():
            with mock.patch.object(GraphStore, "_record_usage", slow_record):
                results["prepare"] = self.graphs.prepare(folder)   # reuse path
            results["binding"] = self.graphs.write_binding(results["prepare"])

        def run_prune():
            @contextlib.contextmanager
            def signaling_lock(self, graph_id):
                pruner_wants_lock.set()   # the plan is computed; about to block
                with original_lock(self, graph_id):
                    yield
            with mock.patch.object(GraphStore, "_artifact_lock", signaling_lock):
                results["prune"] = self.graphs.prune({}, time.time(), 7.0)

        worker = threading.Thread(target=run_prepare)
        worker.start()
        self.assertTrue(prepare_inside_lock.wait(10))
        pruner = threading.Thread(target=run_prune)
        pruner.start()
        # The prune computed its plan (the graph still looks deletable) and is
        # now blocked on the artifact lock the prepare holds; only then may
        # the prepare finish and record its fresh usage stamp.
        self.assertTrue(pruner_wants_lock.wait(10))
        prepare_may_finish.set()
        worker.join(10)
        pruner.join(10)

        self.assertEqual(results["prepare"]["status"], "ready", results["prepare"])
        self.assertTrue(results["prepare"]["reused"])
        self.assertEqual(results["prune"]["status"], "pruned")
        entry = results["prune"]["artifacts"][0]
        self.assertEqual(entry["decision"], "delete")   # the plan still wanted it gone
        self.assertEqual(entry["outcome"], "kept")      # the re-check saw the fresh use
        self.assertTrue(any("recent use" in reason for reason in entry["reasons"]))
        # The fresh binding points at a live artifact, never at a deleted one.
        self.assertTrue(Path(results["prepare"]["artifact"]).is_dir())
        document = json.loads(Path(results["binding"]).read_text())
        self.assertTrue(Path(document["artifact"]).is_dir())

    # -- prepare stays correct around a prune -----------------------------------

    def test_prepare_rebuilds_when_the_artifact_disappears_before_the_reuse_check(self):
        folder = Folder(self.repo)
        first = self.graphs.prepare(folder)
        self.assertEqual(first["status"], "ready", first)
        original = GraphStore.artifact_dir

        def vanishing(self, repository_id, scope, graph_id):
            path = original(self, repository_id, scope, graph_id)
            shutil.rmtree(path, ignore_errors=True)   # a prune won the race
            return path

        with mock.patch.object(GraphStore, "artifact_dir", vanishing):
            second = self.graphs.prepare(folder)
        self.assertEqual(second["status"], "ready", second)
        self.assertFalse(second["reused"])              # rebuilt, not reused
        self.assertEqual(second["graph_id"], first["graph_id"])
        self.assertTrue(Path(second["artifact"]).is_dir())
        self.assertEqual(self.builds, 2)

    def test_prepare_after_prune_rebuilds_the_identical_graph_id(self):
        folder = Folder(self.repo)
        first = self.graphs.prepare(folder)
        self.assertEqual(first["status"], "ready", first)
        old = time.time() - 30 * 86400
        self.age_graph(first, created_at=old, last_used=old)
        report = self.graphs.prune({}, time.time(), 7.0)
        self.assertEqual(report["status"], "pruned")
        self.assertEqual(report["deleted"]["artifacts"], [str(first["artifact"])])
        self.assertFalse(Path(first["artifact"]).is_dir())

        second = self.graphs.prepare(folder)
        self.assertEqual(second["status"], "ready", second)
        self.assertFalse(second["reused"])
        self.assertEqual(second["graph_id"], first["graph_id"])
        self.assertTrue(Path(second["artifact"]).is_dir())
        usage = self.store.root / "graphs" / USAGE_DIR_NAME / second["graph_id"]
        self.assertTrue(usage.is_file())   # the rebuilt graph is protected again
        self.assertGreater(json.loads(usage.read_text())["last_used"], time.time() - 60)
        self.assertEqual(self.builds, 2)

    def test_a_query_against_a_pruned_graph_says_to_prepare_again(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        binding = self.graphs.write_binding(result)
        shutil.rmtree(result["artifact"])   # what a finished prune leaves behind
        outcome = graph_query.run_query(binding, question="what does helper do")
        self.assertEqual(outcome["status"], "corrupt_graph")
        self.assertIn("missing", outcome["message"])
        self.assertIn("pruned", outcome["message"])
        self.assertIn("prepare", outcome["message"])

    # -- containment and per-item robustness -------------------------------------

    def test_planted_symlinks_are_never_followed(self):
        result = self.graphs.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        old = time.time() - 30 * 86400
        self.age_graph(result, created_at=old, last_used=old)
        runtime = self.store.root
        # Victims outside <runtime>/graphs/ that planted symlinks point at.
        victims = self.dir / "victims"
        victim_binding = victims / "binding" / "evil.json"
        victim_binding.parent.mkdir(parents=True)
        victim_binding.write_text(json.dumps({
            "schema": BINDING_SCHEMA, "binding_id": "b-evil", "graph_id": "g-never",
            "artifact": str(runtime / "graphs" / "r-fixture" / "_root" / "g-never")}))
        self.age_file(victim_binding, old)
        victim_trash = victims / "trash"
        victim_trash.mkdir()
        (victim_trash / "manifest.json").write_text("{}")
        victim_staging = victims / "staging"
        victim_staging.mkdir()
        (victim_staging / "corpus").mkdir()
        self.age_file(victim_staging, old)
        victim_artifact = victims / "artifact"
        victim_artifact.mkdir()
        (victim_artifact / "manifest.json").write_text(json.dumps({
            "schema": "agent-manager-graph/1", "graph_id": "g-evil", "status": "complete",
            "created_at": old, "repository": {"id": "r-fixture"},
            "scope": {"relative": "."}}))
        (victim_artifact / "graph.json").write_text("{}")
        self.age_file(victim_artifact / "manifest.json", old)
        graphs = runtime / "graphs"
        (graphs / BINDINGS_DIR_NAME).mkdir(parents=True, exist_ok=True)
        os.symlink(victim_binding, graphs / BINDINGS_DIR_NAME / "b-evil.json")
        (graphs / TRASH_DIR_NAME).mkdir(parents=True, exist_ok=True)
        os.symlink(victim_trash, graphs / TRASH_DIR_NAME / "g-leftover-evil")
        (graphs / ".staging").mkdir(parents=True, exist_ok=True)
        os.symlink(victim_staging, graphs / ".staging" / "prep-evil")
        (graphs / "r-fixture" / "_root").mkdir(parents=True, exist_ok=True)
        os.symlink(victim_artifact, graphs / "r-fixture" / "_root" / "g-evil")
        before = graph_tests.tree_state(victims)

        report = self.graphs.prune({}, time.time(), 7.0)
        self.assertEqual(report["status"], "pruned")
        # The real aged artifact was deleted; every planted link was skipped.
        self.assertFalse(Path(result["artifact"]).is_dir())
        binding_entry = next(entry for entry in report["bindings"]
                             if Path(entry["binding"]).name == "b-evil.json")
        self.assertEqual(binding_entry["outcome"], "skipped")
        self.assertIn("symlink", binding_entry["outcome_reason"])
        trash_entry = next(entry for entry in report["trash"]
                           if Path(entry["path"]).name == "g-leftover-evil")
        self.assertEqual(trash_entry["outcome"], "skipped")
        self.assertIn("symlink", trash_entry["outcome_reason"])
        staging_entry = next(entry for entry in report["staging"]
                             if Path(entry["path"]).name == "prep-evil")
        self.assertEqual(staging_entry["outcome"], "skipped")
        self.assertIn("symlink", staging_entry["outcome_reason"])
        # Whatever the plan decided about them, nothing outside graphs/ changed.
        self.assertEqual(graph_tests.tree_state(victims), before)
        for category, key in (("bindings", "binding"), ("staging", "path"),
                              ("trash", "path")):
            for entry in report[category]:
                self.assertNotEqual(entry.get("outcome"), "error", entry)

    def test_a_per_item_oserror_is_reported_and_the_run_continues(self):
        folder = Folder(self.repo)
        first = self.graphs.prepare(folder, scope="lib")
        second = self.graphs.prepare(folder, scope="tools")
        self.assertEqual(first["status"], "ready", first)
        self.assertEqual(second["status"], "ready", second)
        old = time.time() - 30 * 86400
        self.age_graph(first, created_at=old, last_used=old)
        self.age_graph(second, created_at=old, last_used=old)
        stale = self.store.root / "graphs" / ".staging" / "prep-stale"
        stale.mkdir(parents=True)
        self.age_file(stale, old)
        bindings = self.store.root / "graphs" / BINDINGS_DIR_NAME
        bindings.mkdir(parents=True, exist_ok=True)
        missing = self.store.root / "graphs" / "r-fixture" / "_root" / "g-never"
        binding_a = bindings / "b-a.json"
        binding_a.write_text(json.dumps({"schema": BINDING_SCHEMA, "binding_id": "b-a",
                                         "graph_id": "g-never", "artifact": str(missing)}))
        self.age_file(binding_a, old)
        binding_b = bindings / "b-b.json"
        binding_b.write_text(json.dumps({"schema": BINDING_SCHEMA, "binding_id": "b-b",
                                         "graph_id": "g-never", "artifact": str(missing)}))
        self.age_file(binding_b, old)

        real_tree, real_file = graph_module._remove_tree, graph_module._remove_file

        def failing_tree(path):
            if Path(path) == stale:
                raise OSError("injected staging failure")
            real_tree(path)

        def failing_file(path):
            if Path(path) == binding_a:
                raise OSError("injected binding failure")
            real_file(path)

        with mock.patch.object(graph_module, "_remove_tree", failing_tree), \
                mock.patch.object(graph_module, "_remove_file", failing_file):
            report = self.graphs.prune({}, time.time(), 7.0)
        self.assertEqual(report["status"], "pruned")
        self.assertEqual(len(report["errors"]), 2)
        self.assertTrue(any("staging" in error for error in report["errors"]))
        self.assertTrue(any("binding" in error for error in report["errors"]))
        # Both artifacts were still deleted; only the failed items remain.
        self.assertFalse(Path(first["artifact"]).is_dir())
        self.assertFalse(Path(second["artifact"]).is_dir())
        self.assertTrue(stale.is_dir())
        self.assertTrue(binding_a.is_file())
        self.assertFalse(binding_b.is_file())
        staging_entry = next(entry for entry in report["staging"]
                             if Path(entry["path"]) == stale)
        self.assertEqual(staging_entry["outcome"], "error")
        self.assertIn("injected staging failure", staging_entry["error"])
        binding_entry = next(entry for entry in report["bindings"]
                             if Path(entry["binding"]) == binding_a)
        self.assertEqual(binding_entry["outcome"], "error")
        self.assertIn("injected binding failure", binding_entry["error"])
        self.assertEqual(report["counts"]["errors"], 2)
        self.assertEqual(report["counts"]["artifacts_deleted"], 2)

    def test_prunable_path_rejects_symlinked_components_and_outside_paths(self):
        """The containment guard behind every deletion (A2)."""
        victims = self.dir / "outside"
        victims.mkdir()
        graphs = self.store.root / "graphs"
        (graphs / "r-real").mkdir(parents=True)
        os.symlink(victims, graphs / "r-link")          # a symlinked repository
        os.symlink(victims, graphs / "r-real" / "evil")  # a symlinked final component
        # A symlinked component below graphs/ is never followed.
        allowed, reason = self.graphs._prunable_path(graphs / "r-link" / "_root" / "g-x")
        self.assertFalse(allowed)
        self.assertIn("symlink", reason)
        allowed, reason = self.graphs._prunable_path(graphs / "r-real" / "evil")
        self.assertFalse(allowed)
        self.assertIn("symlink", reason)
        # Nothing outside <runtime>/graphs/ is ever a deletion target.
        allowed, reason = self.graphs._prunable_path(self.store.root / "state.sqlite3")
        self.assertFalse(allowed)
        self.assertIn("not inside", reason)
        allowed, reason = self.graphs._prunable_path(self.store.root)
        self.assertFalse(allowed)
        # A real path under graphs/ is allowed.
        allowed, reason = self.graphs._prunable_path(graphs / "r-real" / "_root" / "g-x")
        self.assertTrue(allowed)
        self.assertIsNone(reason)

    def test_a_held_lock_file_is_not_deleted(self):
        locks = self.store.root / "graphs" / ".locks"
        locks.mkdir(parents=True, exist_ok=True)
        # A ghost graph: no artifact anywhere, but a lock file a live
        # preparation holds (a first build runs for minutes before it
        # publishes anything).
        lock_path = locks / "graph-g-ghost.lock"
        lock_path.write_text("")
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            report = self.graphs.prune({}, time.time(), 7.0)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(report["status"], "pruned")
        self.assertTrue(lock_path.is_file())
        entry = next(entry for entry in report["lock_files"]
                     if entry["graph_id"] == "g-ghost")
        self.assertEqual(entry["decision"], "delete")
        self.assertEqual(entry["outcome"], "kept")
        self.assertIn("held", entry["outcome_reason"])


if __name__ == "__main__":
    unittest.main()
