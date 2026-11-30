"""Stage 5 Task 2b: host message import and the bounded capture hook.

``agent_harness.host_context.import_events`` normalizes only what the host
shows — visible user messages (kept as the user's own words, flagged as
direct instructions), visible assistant messages, and tool calls/results as
short references with oversized output as an artifact — from synthetic,
sanitized but real-shaped fixtures under ``tests/fixtures/context/``. No real
transcript under ``~/.codex`` or ``~/.claude`` is ever read here or by the
code under test: the import only ever opens the ``--source`` path the caller
passes, and every fixture in this suite is a copy in a temp directory.

The bounded capture half: the standalone hook (run exactly as the hosts run
it, ``/usr/bin/python3 -I``) appends ONE small JSON line to a per-session
spool file under controller storage when a session is enrolled for the
folder, and the controller ingests that spool idempotently.
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import host_context
from agent_harness.config import Config
from agent_harness.context import ContextStore
from agent_harness.store import Store
from test_worker import git

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "context"
CODEX_ROLLOUT = FIXTURES / "codex_rollout.jsonl"
CLAUDE_SESSION = FIXTURES / "claude_session.jsonl"
#: The interpreter the hosts run installed hooks under (the spec's rule:
#: /usr/bin/python3 -I when present, else the qualified interpreter).
HOOK_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
HOOK_SOURCE = Path(__file__).resolve().parents[1] / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
LONG_MARK = "codex-tool-output-"   # the oversized fixture output, never inlined


def identity(host="claude", host_session_id="hs-1", worktree="/w", **extra):
    return {"host": host, "host_session_id": host_session_id,
            "repository_id": "r-synth", "worktree": worktree, "branch": "main",
            "head": "b" * 40, "profile_hash": "p" * 16, "job_id": None,
            "owner_generation": 0, **extra}


class ImportTestCase(unittest.TestCase):
    """import_events over synthetic fixture copies; nothing real is read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        self.artifacts = self.dir / "artifacts"

    def source(self, fixture=CODEX_ROLLOUT, name="source.jsonl"):
        target = self.dir / name
        shutil.copy2(fixture, target)
        return target

    def import_events(self, host, source, cursor=None):
        return host_context.import_events(host, source, cursor,
                                          artifact_dir=self.artifacts)


class VisibleMessageTests(ImportTestCase):
    def test_rewritten_claude_and_codex_lines_store_distinct_events(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                source = self.dir / f"rewrite-{host}.jsonl"
                if host == "claude":
                    message = lambda text: {"type": "user", "message": {"role": "user", "content": text}}
                    boundary = {"type": "summary"}
                else:
                    message = lambda text: {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
                    boundary = {"type": "compacted"}
                def write(text):
                    source.write_text(json.dumps(message(text)) + "\n" + json.dumps({**boundary, "marker": text}) + "\n")
                write("first")
                first = self.import_events(host, source)
                store = Store(self.dir / f"rewrite-runtime-{host}")
                self.addCleanup(store.db.close)
                contexts = ContextStore(store)
                session_id = contexts.open_session(identity(host=host, worktree=str(self.dir)))["session_id"]
                for event in first["events"]:
                    contexts.append_event(session_id, event)
                for event in self.import_events(host, source)["events"]:
                    contexts.append_event(session_id, event)
                self.assertEqual(contexts.event_stats(session_id)["events"], 2)
                inode = source.stat().st_ino
                write("other")
                self.assertEqual(source.stat().st_ino, inode)
                rewritten = self.import_events(host, source, first["cursor"])
                self.assertEqual(rewritten["completeness"]["missing"][0]["reason"], "rotated")
                for event in rewritten["events"]:
                    contexts.append_event(session_id, event)
                self.assertEqual([event["kind"] for event in contexts.events_after(session_id, 0, 10)],
                                 ["user_message", "host_compaction", "user_message", "host_compaction"])
                fresh = self.import_events(host, source)
                self.assertEqual([event["event_id"] for event in fresh["events"]],
                                 [event["event_id"] for event in rewritten["events"]])
                for event in fresh["events"]:
                    contexts.append_event(session_id, event)
                self.assertEqual(contexts.event_stats(session_id)["events"], 4)
                with source.open("a") as stream:
                    stream.write(json.dumps(message("later")) + "\n")
                resumed = self.import_events(host, source, rewritten["cursor"])
                self.assertEqual([event["payload"]["text"] for event in resumed["events"]], ["later"])
                replay = self.import_events(host, source, {**rewritten["cursor"], "offset": 0})
                self.assertEqual([event["event_id"] for event in replay["events"][:2]],
                                 [event["event_id"] for event in rewritten["events"]])
                source.write_text(json.dumps(message("third")) + "\n" + json.dumps({**boundary, "marker": "other"}) + "\n")
                same_boundary = self.import_events(host, source, resumed["cursor"])
                for event in same_boundary["events"]:
                    contexts.append_event(session_id, event)
                self.assertEqual(contexts.event_stats(session_id)["events"], 5)

    def test_claude_and_codex_short_append_resumes_and_keeps_ids(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                source = self.dir / f"{host}.jsonl"
                if host == "claude":
                    message = lambda text: {"type": "user", "message": {"role": "user", "content": text}}
                    boundary = {"type": "summary", "summary": "private"}
                else:
                    message = lambda text: {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
                    boundary = {"type": "compacted"}
                source.write_text(json.dumps(message("first")) + "\n")
                first = self.import_events(host, source)
                store = Store(self.dir / f"runtime-{host}")
                self.addCleanup(store.db.close)
                contexts = ContextStore(store)
                session_id = contexts.open_session(identity(host=host, worktree=str(self.dir)))["session_id"]
                # Simulate the old head-bearing ID already persisted before upgrade.
                old = first["events"][0].copy()
                old["event_id"] = f"{host}:{first['cursor']['dev']}-{first['cursor']['ino']}-{first['cursor']['head']}@0"
                contexts.append_event(session_id, old)
                with source.open("a") as stream:
                    stream.write(json.dumps(boundary) + "\n" + json.dumps(message("next")) + "\n")
                legacy_cursor = {**first["cursor"], "generation": 47}
                second = self.import_events(host, source, legacy_cursor)
                self.assertNotIn("generation", second["cursor"])
                self.assertEqual([e["kind"] for e in second["events"]], ["host_compaction", "user_message"])
                self.assertEqual(second["events"][0]["source_cursor"], f"{source.name}:{first['cursor']['offset']}")
                self.assertTrue(second["completeness"]["complete"])
                for event in second["events"]:
                    contexts.append_event(session_id, event)
                with source.open("a") as stream:
                    stream.write(json.dumps({"type": "metadata"}) + "\n")
                fresh = self.import_events(host, source)
                self.assertEqual([e["event_id"] for e in second["events"]], [e["event_id"] for e in fresh["events"][1:]])
                for event in fresh["events"][1:]:
                    contexts.append_event(session_id, event)
                self.assertEqual(contexts.event_stats(session_id)["events"], 3)
                self.assertEqual(self.import_events(host, source, second["cursor"])["events"], [])

                replacement = self.dir / f"{host}-replacement.jsonl"
                replacement.write_text(json.dumps(message("replacement")) + "\n")
                os.replace(replacement, source)
                rotated = self.import_events(host, source, second["cursor"])
                self.assertEqual([e["payload"]["text"] for e in rotated["events"]], ["replacement"])
                self.assertEqual(rotated["completeness"]["missing"], [{"from": second["cursor"]["offset"], "to": None, "reason": "rotated"}])
                source.write_text(json.dumps(message("alternative")) + "\n")
                rewritten = self.import_events(host, source, rotated["cursor"])
                self.assertEqual([e["payload"]["text"] for e in rewritten["events"]], ["alternative"])
                self.assertEqual(rewritten["completeness"]["missing"], [{"from": rotated["cursor"]["offset"], "to": None, "reason": "rotated"}])

    def test_jcode_idless_snapshot_replacement_keeps_distinct_events_and_append_ids(self):
        source = self.dir / "session.json"
        store = Store(self.dir / "runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        session = contexts.open_session(identity(host="jcode", worktree=str(self.dir)))
        session_id = session["session_id"]
        data = {"id": "host-session", "messages": [{"role": "user", "content": [{"type": "text", "text": "first"}]}]}
        source.write_text(json.dumps(data))
        first = self.import_events("jcode", source)
        contexts.append_event(session_id, first["events"][0])
        data["messages"].append({"role": "assistant", "content": [{"type": "text", "text": "reply"}]})
        source.write_text(json.dumps(data))
        fresh = self.import_events("jcode", source)
        self.assertEqual(first["events"][0]["event_id"], fresh["events"][0]["event_id"])
        data["messages"] = [{"role": "user", "content": [{"type": "text", "text": "replacement"}]}]
        source.write_text(json.dumps(data))
        replacement = self.import_events("jcode", source, first["cursor"])
        contexts.append_event(session_id, replacement["events"][0])
        data["id"] = "another-host-session"
        source.write_text(json.dumps(data))
        another = self.import_events("jcode", source, replacement["cursor"])
        contexts.append_event(session_id, another["events"][0])
        self.assertEqual([event["payload"]["text"] for event in contexts.events_after(session_id, 0, 10)],
                         ["first", "replacement", "replacement"])

    def test_pi_return_to_earlier_branch_imports_only_unseen_ancestry(self):
        source = self.dir / "pi.jsonl"
        def message(ident, parent, text):
            return {"type": "message", "id": ident, "parentId": parent,
                    "timestamp": "2026-01-01T00:00:01Z", "message": {"role": "user", "content": text}}
        records = [{"type": "session", "version": 3, "id": "session-1", "timestamp": "2026-01-01T00:00:00Z", "cwd": "/work"},
                   message("root", None, "root"), message("old", "root", "old"),
                   message("new", "root", "new")]
        source.write_text("".join(json.dumps(r) + "\n" for r in records))
        first = self.import_events("pi", source)
        with source.open("a") as stream:
            stream.write(json.dumps(message("return", "old", "returned")) + "\n")
        second = self.import_events("pi", source, first["cursor"])
        self.assertEqual([e["payload"]["text"] for e in second["events"]], ["old", "returned"])
        combined = first["events"] + second["events"]
        self.assertEqual(len({e["event_id"] for e in combined}), len(combined))
        self.assertEqual(self.import_events("pi", source, second["cursor"])["events"], [])

    def test_pi_short_session_append_keeps_message_and_compaction_ids(self):
        source = self.dir / "pi.jsonl"
        records = [{"type": "session", "version": 3, "id": "session-1", "timestamp": "2026-01-01T00:00:00Z", "cwd": "/work"},
                   {"type": "message", "id": "a", "parentId": None, "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}, {"type": "toolCall", "id": "call-1", "name": "read", "arguments": {}}]}},
                   {"type": "compaction", "id": "c", "parentId": "a", "summary": "private"}]
        source.write_text("".join(json.dumps(r) + "\n" for r in records))
        first = self.import_events("pi", source)
        with source.open("a") as stream:
            stream.write(json.dumps({"type": "message", "id": "u", "parentId": "c", "message": {"role": "user", "content": "next"}}) + "\n")
        again = self.import_events("pi", source)
        self.assertEqual([e["event_id"] for e in first["events"]],
                         [e["event_id"] for e in again["events"][:len(first["events"])]] )

    def test_pi_replaced_session_does_not_reuse_seen_record_ids(self):
        source = self.dir / "pi.jsonl"
        def transcript(session, text):
            return "".join(json.dumps(r) + "\n" for r in [
                {"type": "session", "version": 3, "id": session, "timestamp": "2026-01-01T00:00:00Z", "cwd": "/work"},
                {"type": "message", "id": "same", "parentId": None, "message": {"role": "user", "content": text}}])
        source.write_text(transcript("session-1", "first"))
        first = self.import_events("pi", source)
        source.unlink()
        source.write_text(transcript("session-2", "second"))
        second = self.import_events("pi", source, first["cursor"])
        self.assertEqual([event["payload"]["text"] for event in second["events"]], ["second"])
        self.assertNotEqual(first["events"][0]["event_id"], second["events"][0]["event_id"])

    def test_jcode_compaction_id_survives_snapshot_and_journal_appends(self):
        snapshot = self.dir / "session.json"
        data = {"id": "s", "messages": [{"id": "u", "role": "user", "content": [{"type": "text", "text": "hello"}]}],
                "compaction": {"summary_text": "private", "compacted_count": 1}}
        snapshot.write_text(json.dumps(data))
        first = self.import_events("jcode", snapshot)
        data["messages"].append({"id": "v", "role": "user", "content": [{"type": "text", "text": "next"}]})
        snapshot.write_text(json.dumps(data))
        again = self.import_events("jcode", snapshot)
        self.assertEqual(next(e["event_id"] for e in first["events"] if e["kind"] == "host_compaction"),
                         next(e["event_id"] for e in again["events"] if e["kind"] == "host_compaction"))
        journal = self.dir / "journal.jsonl"
        entry = {"meta": {"compaction": {"summary_text": "private", "compacted_count": 1}},
                 "append_messages": [{"id": "u", "role": "user", "content": [{"type": "text", "text": "hello"}]}]}
        journal.write_text(json.dumps(entry) + "\n")
        before = self.import_events("jcode", journal)
        with journal.open("a") as stream:
            stream.write(json.dumps({"meta": {}, "append_messages": []}) + "\n")
        after = self.import_events("jcode", journal)
        self.assertEqual([e["event_id"] for e in before["events"]], [e["event_id"] for e in after["events"]])

    def test_pi_tree_import_omits_abandoned_branch(self):
        source = self.dir / "pi.jsonl"
        records = [
            {"type": "session", "id": "s", "version": 3, "cwd": "/work", "timestamp": "2026-01-01T00:00:00Z"},
            {"type": "message", "id": "root", "parentId": None, "message": {"role": "user", "content": "root"}},
            {"type": "message", "id": "old", "parentId": "root", "message": {"role": "user", "content": "abandoned"}},
            {"type": "message", "id": "new", "parentId": "root", "message": {"role": "user", "content": "active"}},
        ]
        source.write_text("".join(json.dumps(item) + "\n" for item in records))
        result = self.import_events("pi", source)
        self.assertEqual([event["payload"]["text"] for event in result["events"]], ["root", "active"])

    def test_pi_tree_navigation_after_import_reports_previous_branch(self):
        source = self.dir / "pi.jsonl"
        records = [{"type": "message", "id": "root", "parentId": None, "message": {"role": "user", "content": "root"}},
                   {"type": "message", "id": "old", "parentId": "root", "message": {"role": "user", "content": "old"}}]
        source.write_text("".join(json.dumps(item) + "\n" for item in records))
        result = self.import_events("pi", source)
        with source.open("a") as stream:
            stream.write(json.dumps({"type": "message", "id": "new", "parentId": "root", "message": {"role": "user", "content": "new"}}) + "\n")
        result = self.import_events("pi", source, result["cursor"])
        self.assertFalse(result["completeness"]["complete"])
        self.assertTrue(any("branch" in note for note in result["completeness"]["limitations"]))
        again = self.import_events("pi", source, result["cursor"])
        self.assertFalse(again["completeness"]["complete"])

    def test_new_hosts_expose_safe_capture_and_compaction_capabilities(self):
        for host in ("pi", "jcode"):
            self.assertFalse(host_context.compaction_reinjection_state(host, home=self.dir)["supported"])
            self.assertIsInstance(host_context.prompt_hook_state(host, home=self.dir), dict)
            parsed = cli.parser().parse_args(["interactive", "events", "import", "--host", host, "--source", "session.json"])
            self.assertEqual(parsed.host, host)

    def test_pi_session_with_multiple_tool_calls_and_usage(self):
        source = self.dir / "pi.jsonl"
        records = [
            {"type": "session", "version": 3, "id": "s", "timestamp": "2026-01-01T00:00:00Z", "cwd": "/work"},
            {"type": "message", "id": "u", "parentId": None, "timestamp": "2026-01-01T00:00:01Z", "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}},
            {"type": "message", "id": "a", "parentId": "u", "timestamp": "2026-01-01T00:00:02Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}, {"type": "toolCall", "id": "c1", "name": "edit", "arguments": {}}, {"type": "toolCall", "id": "c2", "name": "read", "arguments": {}}], "usage": {"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 4, "totalTokens": 19}}},
            {"type": "message", "id": "r", "parentId": "a", "timestamp": "2026-01-01T00:00:03Z", "message": {"role": "toolResult", "toolCallId": "c1", "toolName": "edit", "content": [{"type": "text", "text": "done"}], "isError": False}},
            {"type": "compaction", "id": "k", "parentId": "r", "timestamp": "2026-01-01T00:00:04Z", "summary": "private"},
        ]
        source.write_text("".join(json.dumps(r) + "\n" for r in records))
        result = self.import_events("pi", source)
        self.assertEqual([e["kind"] for e in result["events"]], ["user_message", "assistant_message", "tool_call", "tool_call", "tool_result", "host_compaction"])
        self.assertEqual(result["usage"]["context_tokens"], 17)
        self.assertEqual(self.import_events("pi", source, result["cursor"])["events"], [])

    def test_pi_cursor_accepts_short_file_append_and_reports_rotation(self):
        source = self.dir / "pi.jsonl"
        record = {"type": "message", "id": "u", "timestamp": "2026-01-01T00:00:00Z", "message": {"role": "user", "content": "first"}}
        source.write_text(json.dumps(record) + "\n")
        first = self.import_events("pi", source)
        record["id"] = "v"
        record["message"]["content"] = "second"
        with source.open("a") as stream:
            stream.write(json.dumps(record) + "\n")
        second = self.import_events("pi", source, first["cursor"])
        self.assertEqual([event["payload"]["text"] for event in second["events"]], ["second"])
        self.assertTrue(second["completeness"]["complete"])
        source.unlink()
        source.write_text(json.dumps(record) + "\n")
        rotated = self.import_events("pi", source, second["cursor"])
        self.assertFalse(rotated["completeness"]["complete"])
        self.assertEqual(rotated["completeness"]["missing"][0]["reason"], "rotated")

    def test_jcode_snapshot_messages_are_imported(self):
        source = self.dir / "session.json"
        source.write_text(json.dumps({"id": "s", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:01Z", "messages": [
            {"id": "u", "role": "user", "content": [{"type": "text", "text": "hello"}]},
            {"id": "a", "role": "assistant", "content": [{"type": "tool_use", "id": "c", "name": "read", "input": {}}], "token_usage": {"prompt_tokens": 12, "input_tokens": 3, "output_tokens": 1}},
            {"id": "r", "role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": "done", "is_error": False}]}
        ], "compaction": {"summary_text": "private", "covers_up_to_turn": 1, "original_turn_count": 2, "compacted_count": 1}}))
        result = self.import_events("jcode", source)
        self.assertEqual([e["kind"] for e in result["events"]], ["user_message", "tool_call", "tool_result", "host_compaction"])
        self.assertEqual(result["usage"]["context_tokens"], 12)
        self.assertEqual(self.import_events("jcode", source, result["cursor"])["events"], [])

    def test_jcode_journal_imports_all_appended_messages_and_compaction(self):
        source = self.dir / "session.journal.jsonl"
        entry = {"meta": {"updated_at": "2026-01-01T00:00:00Z", "compaction": {"summary_text": "private", "compacted_count": 1}},
                 "append_messages": [{"id": "u", "role": "user", "content": [{"type": "text", "text": "hello"}]},
                                     {"id": "a", "role": "assistant", "content": [{"type": "text", "text": "done"}], "token_usage": {"prompt_tokens": 10, "input_tokens": 5, "output_tokens": 2}}]}
        source.write_text(json.dumps(entry) + "\n")
        result = self.import_events("jcode", source)
        self.assertEqual([e["kind"] for e in result["events"]], ["user_message", "assistant_message", "host_compaction"])
        self.assertEqual(result["usage"]["context_tokens"], 10)
        self.assertEqual(self.import_events("jcode", source, result["cursor"])["events"], [])

    def test_jcode_snapshot_rewrite_with_changed_history_reports_rotation(self):
        source = self.dir / "session.json"
        data = {"id": "s", "messages": [{"id": "u", "role": "user", "content": [{"type": "text", "text": "original"}]}]}
        source.write_text(json.dumps(data))
        first = self.import_events("jcode", source)
        data["messages"][0]["content"][0]["text"] = "replacement"
        source.write_text(json.dumps(data))
        result = self.import_events("jcode", source, first["cursor"])
        self.assertFalse(result["completeness"]["complete"])
        self.assertEqual(result["completeness"]["missing"][0]["reason"], "rotated")
        self.assertNotEqual(first["events"][0]["event_id"], result["events"][0]["event_id"])

    def test_jcode_snapshot_replays_companion_journal_without_duplicates(self):
        source = self.dir / "session.json"
        user = {"id": "u", "role": "user", "content": [{"type": "text", "text": "hello"}]}
        reply = {"id": "a", "role": "assistant", "content": [{"type": "text", "text": "done"}]}
        source.write_text(json.dumps({"id": "s", "messages": [user]}))
        journal = self.dir / "session.journal.jsonl"
        journal.write_text(json.dumps({"meta": {"updated_at": "2026-01-01T00:00:00Z", "compaction": None}, "append_messages": [user, reply]}) + "\n")
        result = self.import_events("jcode", source)
        self.assertEqual([e["payload"]["text"] for e in result["events"]], ["hello", "done"])
        self.assertEqual(self.import_events("jcode", source, result["cursor"])["events"], [])
        with journal.open("a") as stream:
            stream.write(json.dumps({"meta": {"updated_at": "2026-01-01T00:00:01Z", "compaction": None}, "append_messages": [{"id": "v", "role": "user", "content": [{"type": "text", "text": "next"}]}]}) + "\n")
        appended = self.import_events("jcode", source, result["cursor"])
        self.assertEqual([e["payload"]["text"] for e in appended["events"]], ["next"])
        self.assertTrue(appended["completeness"]["complete"])

    def test_malformed_jcode_journal_message_does_not_stop_import(self):
        source = self.dir / "session.journal.jsonl"
        source.write_text(json.dumps({"meta": {}, "append_messages": [None, {"id": "u", "role": "user", "content": [{"type": "text", "text": "ok"}]}]}) + "\n")
        result = self.import_events("jcode", source)
        self.assertEqual([event["payload"]["text"] for event in result["events"]], ["ok"])

    def test_visible_user_correction_survives_import(self):
        for host, fixture, correction in (
                ("codex", CODEX_ROLLOUT,
                 "No, wait: import it into the events table instead, and keep my "
                 "corrections as my own words."),
                ("claude", CLAUDE_SESSION,
                 "Correction: ingest the spool on session status too, and never "
                 "trust the compacted summary for my requests.")):
            with self.subTest(host=host):
                result = self.import_events(host, self.source(fixture))
                events = result["events"]
                self.assertTrue(events)
                kinds = [event["kind"] for event in events]
                self.assertIn("user_message", kinds)
                self.assertIn("assistant_message", kinds)
                self.assertIn("tool_call", kinds)
                self.assertIn("tool_result", kinds)
                users = [event for event in events if event["kind"] == "user_message"]
                # The correction is the LAST visible user message, kept as the
                # user's own text and flagged as a direct instruction —
                # distinct from assistant messages and tool references.
                self.assertIn(correction, users[-1]["payload"]["text"])
                self.assertIs(users[-1]["payload"]["direct"], True)
                self.assertEqual(users[-1]["source"], host)
                self.assertIs(users[-1]["authority"], True)
                for event in events:
                    self.assertEqual(event["source"], host)
                    if event["kind"] != "user_message":
                        self.assertFalse(event["authority"])
                # Order follows the transcript: the first visible event is the
                # first user message, before any assistant or tool event.
                self.assertEqual(events[0]["kind"], "user_message")
                first_user = users[0]["payload"]["text"]
                self.assertTrue(
                    first_user.startswith("Import the rollout")
                    if host == "codex" else first_user.startswith("Please add"))

    def test_reimport_inserts_nothing(self):
        source = self.source()
        first = self.import_events("codex", source)
        self.assertTrue(first["events"])
        second = self.import_events("codex", source, first["cursor"])
        self.assertEqual(second["events"], [])
        self.assertEqual(second["cursor"]["offset"], first["cursor"]["offset"])
        # The same range re-imported from scratch (cursor lost) still inserts
        # nothing into an enrolled session: event ids are stable.
        store = Store(self.dir / "runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        session = contexts.open_session(identity(worktree=str(self.dir)))
        for event in first["events"]:
            contexts.append_event(session["session_id"],
                                  {**event, "event_id": f"{session['session_id']}:{event['event_id']}"})
        before = contexts.event_stats(session["session_id"])["events"]
        again = self.import_events("codex", source)
        self.assertEqual(len(again["events"]), len(first["events"]))
        for event in again["events"]:
            contexts.append_event(session["session_id"],
                                  {**event, "event_id": f"{session['session_id']}:{event['event_id']}"})
        self.assertEqual(contexts.event_stats(session["session_id"])["events"], before)

    def test_private_reasoning_is_never_imported(self):
        for host, fixture, private in (
                ("codex", CODEX_ROLLOUT, "private planning the model never shows the user"),
                ("claude", CLAUDE_SESSION, "private chain of thought")):
            with self.subTest(host=host):
                result = self.import_events(host, self.source(fixture))
                blob = json.dumps(result["events"])
                self.assertNotIn(private, blob)
                self.assertNotIn("signature", blob)
                self.assertGreater(result["completeness"]["skipped"]["private"], 0)
                # Claude meta and sidechain lines are not visible user messages.
                if host == "claude":
                    self.assertGreater(result["completeness"]["skipped"]["hidden"], 0)
                    self.assertNotIn("system-reminder", blob)
                    self.assertNotIn("sidechain subagent note", blob)

    def test_large_tool_output_is_an_artifact_ref(self):
        result = self.import_events("codex", self.source())
        (tool_result,) = [event for event in result["events"]
                          if event["kind"] == "tool_result"
                          and event["payload"].get("call_id") == "call_synth_1"]
        self.assertIsNone(tool_result["payload"].get("output"))
        self.assertNotIn(LONG_MARK, json.dumps(tool_result["payload"]))
        artifact = Path(tool_result["artifact_ref"])
        self.assertTrue(artifact.is_file(), "the artifact must exist on disk")
        self.assertTrue(artifact.read_text().startswith(LONG_MARK))
        self.assertTrue(str(artifact).startswith(str(self.artifacts)))
        # A short output stays inline as a short reference.
        (short,) = [event for event in result["events"]
                    if event["kind"] == "tool_result"
                    and event["payload"].get("call_id") == "apply_synth_1"]
        self.assertEqual(short["payload"]["output"], "Done!")
        self.assertIsNone(short["artifact_ref"])

    def test_credential_assignment_in_text_is_redacted(self):
        source = self.dir / "planted.jsonl"
        source.write_text(json.dumps(
            {"parentUuid": None, "isSidechain": False, "userType": "external",
             "cwd": "/w", "sessionId": "s", "version": "2.1.318", "type": "user",
             "message": {"role": "user",
                         "content": "Deploy with GITHUB_TOKEN=sk-live-PLANTED-987 and API_KEY=zzz"},
             "uuid": "u-redact-1", "timestamp": "2026-11-06T10:00:00.000Z"}) + "\n",
            encoding="utf-8")
        result = self.import_events("claude", source)
        (event,) = result["events"]
        text = event["payload"]["text"]
        self.assertNotIn("sk-live-PLANTED-987", text)
        self.assertNotIn("zzz", text)
        self.assertIn("GITHUB_TOKEN=[redacted]", text)
        # And never anywhere in the whole result.
        self.assertNotIn("sk-live-PLANTED-987", json.dumps(result))

    def test_unknown_host_is_refused(self):
        with self.assertRaises(ValueError):
            self.import_events("gemini", self.source())

    def test_missing_source_is_refused(self):
        with self.assertRaises(ValueError):
            self.import_events("codex", self.dir / "not-there.jsonl")

    def test_overflow_message_artifact_is_redacted_on_disk(self):
        """Review finding 2: the overflow artifact is a durable stored copy
        of the message text field, so a credential assignment past the inline
        bound must be redacted ON DISK, not only in the payload — and the
        digest must stay content-addressed on the redacted text."""
        secret = "sk-live-OVERFLOW-4242"
        filler = "filler prose that carries no assignment anywhere. " * 110  # > 4000
        text = filler + f" finally DEPLOY_TOKEN={secret}"
        self.assertGreater(len(text), host_context.MESSAGE_MAX_CHARS)
        source = self.dir / "overflow.jsonl"
        source.write_text(json.dumps(
            {"parentUuid": None, "isSidechain": False, "userType": "external",
             "cwd": "/w", "sessionId": "s", "version": "2.1.318", "type": "user",
             "message": {"role": "user", "content": text},
             "uuid": "u-overflow-1", "timestamp": "2026-11-06T10:00:00.000Z"}) + "\n",
            encoding="utf-8")
        result = self.import_events("claude", source)
        (event,) = result["events"]
        artifact = Path(event["artifact_ref"])
        self.assertTrue(artifact.is_file())
        stored = artifact.read_text()
        self.assertGreater(len(stored), host_context.MESSAGE_MAX_CHARS)
        self.assertNotIn(secret, stored)
        self.assertIn("DEPLOY_TOKEN=[redacted]", stored)
        self.assertNotIn(secret, event["payload"]["text"])
        self.assertNotIn(secret, json.dumps(result))
        # Content-addressing stays stable across re-imports: the same source
        # addresses the same (redacted) artifact.
        again = self.import_events("claude", source)
        self.assertEqual(again["events"][0]["artifact_ref"], str(artifact))

    def test_tool_output_artifact_and_inline_output_are_redacted_on_disk(self):
        """Same rule for tool outputs: the oversized artifact (an env dump
        carrying a credential assignment) and the short inline output."""
        secret = "sk-live-TOOL-7777"
        output = ("environment dump line\n" * 40) + f"AWS_SECRET_ACCESS_KEY={secret}\n"
        self.assertGreater(len(output), host_context.INLINE_OUTPUT_MAX)
        source = self.dir / "toolredact.jsonl"
        source.write_text("\n".join(json.dumps(record) for record in (
            {"timestamp": "2026-11-06T11:00:00.000Z", "type": "response_item",
             "payload": {"type": "function_call", "status": "completed",
                         "id": "fc_ov_tool", "name": "shell",
                         "arguments": "{}", "call_id": "ov_tool"}},
            {"timestamp": "2026-11-06T11:00:05.000Z", "type": "response_item",
             "payload": {"type": "function_call_output", "status": "completed",
                         "id": "out_ov_tool", "call_id": "ov_tool", "output": output}},
            {"timestamp": "2026-11-06T11:00:10.000Z", "type": "response_item",
             "payload": {"type": "function_call_output", "status": "completed",
                         "id": "out_ov_short", "call_id": "ov_short",
                         "output": "API_KEY=zzz inline value"}})) + "\n", encoding="utf-8")
        result = self.import_events("codex", source)
        events = {event["payload"]["call_id"]: event for event in result["events"]}
        oversized = events["ov_tool"]
        artifact = Path(oversized["artifact_ref"])
        self.assertTrue(artifact.is_file())
        stored = artifact.read_text()
        self.assertNotIn(secret, stored)
        self.assertIn("AWS_SECRET_ACCESS_KEY=[redacted]", stored)
        self.assertEqual(oversized["payload"]["output_bytes"], len(output))
        self.assertNotIn(secret, json.dumps(result))
        inline = events["ov_short"]
        self.assertEqual(inline["payload"]["output"], "API_KEY=[redacted] inline value")


class CursorTests(ImportTestCase):
    def test_incomplete_tail_and_rotated_transcript_preserve_cursor(self):
        source = self.source()
        first = self.import_events("codex", source)
        consumed = first["cursor"]["offset"]
        self.assertEqual(consumed, source.stat().st_size)  # every complete line
        self.assertTrue(first["completeness"]["complete"])

        # An incomplete last line is not consumed; the next import resumes at it.
        with source.open("a") as handle:
            handle.write('{"timestamp": "2026-11-06T10:09:00.000Z", "type": "resp')
        tail = self.import_events("codex", source, first["cursor"])
        self.assertEqual(tail["events"], [])
        self.assertEqual(tail["cursor"]["offset"], consumed)
        # Completing the tail (and one more full line) imports both.
        text = source.read_text()
        source.write_text(text + 'onse_item", "payload": {"type": "message", "role": "user",'
                          ' "content": [{"type": "input_text", "text": "Tail line one"}]}}\n'
                          '{"timestamp": "2026-11-06T10:09:30.000Z", "type": "response_item",'
                          ' "payload": {"type": "message", "role": "user",'
                          ' "content": [{"type": "input_text", "text": "Tail line two"}]}}\n')
        resumed = self.import_events("codex", source, tail["cursor"])
        self.assertEqual([event["payload"]["text"] for event in resumed["events"]],
                         ["Tail line one", "Tail line two"])
        self.assertEqual(resumed["cursor"]["offset"], source.stat().st_size)

        # Rotation: a different file at the same path is a missing interval,
        # imported from zero and never reported as complete.
        replacement = self.dir / "replacement.jsonl"
        replacement.write_text(json.dumps(
            {"timestamp": "2026-11-07T09:00:00.000Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "New rollout file"}]}}) + "\n",
            encoding="utf-8")
        os.replace(replacement, source)
        rotated = self.import_events("codex", source, resumed["cursor"])
        self.assertEqual([event["payload"]["text"] for event in rotated["events"]],
                         ["New rollout file"])
        self.assertFalse(rotated["completeness"]["complete"])
        (missing,) = rotated["completeness"]["missing"]
        self.assertEqual(missing["reason"], "rotated")
        self.assertEqual(missing["from"], resumed["cursor"]["offset"])

        # Truncation below the cursor: a missing interval, the cursor moves to
        # the (shorter) end, and completeness never claims complete.
        truncated = self.source()
        base = self.import_events("codex", truncated)
        with truncated.open("r+b") as handle:
            handle.truncate(base["cursor"]["offset"] - 40)
        shrunk = self.import_events("codex", truncated, base["cursor"])
        self.assertEqual(shrunk["events"], [])
        self.assertEqual(shrunk["cursor"]["offset"], truncated.stat().st_size)
        self.assertFalse(shrunk["completeness"]["complete"])
        (lost,) = shrunk["completeness"]["missing"]
        self.assertEqual(lost["reason"], "truncated")


class HookSpoolTestCase(unittest.TestCase):
    """A scratch checkout layout (tests.test_hooks' shape) plus a repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        bin_dir = self.root / "checkout" / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        self.script = bin_dir / "trypulacion-hook"
        shutil.copy2(HOOK_SOURCE, self.script)
        self.runtime = self.root / "checkout" / "manager" / ".runtime"
        self.runtime.mkdir(parents=True)
        # Item 7b: the checkout is the profile only while manager/config.json
        # exists (agent_harness.paths' checkout branch), so the fixture writes
        # one and the hook keeps reading this checkout's runtime.
        (self.root / "checkout" / "manager" / "config.json").write_text("{}\n")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("synthetic\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")  # session start needs a HEAD
        (self.repo / ".trypulacion").mkdir()
        self.home = self.root / "home"
        self.home.mkdir()

    def enroll(self, host="claude", host_session_id="hs-1", session_id="enrolled0001"):
        """The enrollment marker `session start` leaves for the hook to read."""
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        marker = self.runtime / "context" / "enrolled" / f"{key}.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"session_id": session_id, "host": host,
                                      "host_session_id": host_session_id,
                                      "worktree": str(self.repo)}))
        return session_id

    def spool_path(self, session_id):
        return self.runtime / "context" / "spool" / f"{session_id}.jsonl"

    def run_hook(self, host, event, payload):
        from tests.context_test import hook_env
        return subprocess.run(
            [HOOK_PYTHON, "-I", str(self.script), "--host", host, event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=60,
            cwd=str(self.root), env=hook_env(self.home))


class HookSpoolTests(HookSpoolTestCase):
    def test_hook_appends_one_spool_line_and_never_touches_sqlite(self):
        session_id = self.enroll()
        store = Store(self.runtime)  # a real store the hook must not write to
        store.save({"id": "job-1", "status": "running"})
        store.db.close()
        before = {path.name: path.read_bytes()
                  for path in sorted(self.runtime.rglob("*")) if path.is_file()}
        prompt = ("Fix the cursor logic. Deploy token looks like "
                  "GITHUB_TOKEN=sk-live-SPOOL-5150 end.") + " context " * 600
        proc = self.run_hook("claude", "UserPromptSubmit",
                             {"cwd": str(self.repo), "session_id": "host-session-9",
                              "prompt": prompt})
        self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""),
                         "the capture hook stays silent and fails open")
        spool = self.spool_path(session_id)
        self.assertTrue(spool.is_file(), "one spool file under controller storage")
        lines = [json.loads(line) for line in spool.read_text().splitlines()]
        self.assertEqual(len(lines), 1, "exactly ONE JSON line per prompt")
        (line,) = lines
        self.assertEqual(line["record"], "user_prompt")
        self.assertEqual(line["session_id"], session_id)
        self.assertEqual(line["host"], "claude")
        self.assertIn("Fix the cursor logic.", line["prompt"])
        # Bounded: the prompt is capped, with the full length recorded.
        self.assertLessEqual(len(line["prompt"]), 2000)
        self.assertEqual(line["prompt_bytes"], len(prompt))
        # The credential assignment is redacted in the spool, too.
        self.assertNotIn("sk-live-SPOOL-5150", json.dumps(line))
        self.assertIn("GITHUB_TOKEN=[redacted]", line["prompt"])
        for field in ("event_id", "timestamp", "ref"):
            self.assertIn(field, line)
        self.assertTrue(line["event_id"])
        # The store was never touched: same bytes everywhere except the spool.
        after = {path.name: path.read_bytes()
                 for path in sorted(self.runtime.rglob("*")) if path.is_file()}
        changed = {name for name in after if before.get(name) != after[name]}
        self.assertEqual(changed, {spool.name})

    def test_hook_without_enrollment_writes_nothing(self):
        proc = self.run_hook("claude", "UserPromptSubmit",
                             {"cwd": str(self.repo), "prompt": "hello"})
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertFalse((self.runtime / "context").exists())

    def test_second_prompt_appends_a_second_line(self):
        session_id = self.enroll()
        for text in ("first prompt", "second prompt"):
            proc = self.run_hook("claude", "UserPromptSubmit",
                                 {"cwd": str(self.repo), "prompt": text})
            self.assertEqual(proc.returncode, 0)
        lines = [json.loads(line) for line in self.spool_path(session_id).read_text().splitlines()]
        self.assertEqual([line["prompt"] for line in lines], ["first prompt", "second prompt"])
        self.assertNotEqual(lines[0]["event_id"], lines[1]["event_id"])


class SubdirectoryEnrollmentTests(HookSpoolTestCase):
    """Review finding 1: the enrollment marker is keyed by the repository
    ROOT (like Folder.lock), so a session started from any subdirectory is
    found by the hook firing from any other path of the same repository."""

    def start_session(self, folder):
        """`interactive session start` through the real CLI, in the manager
        layout: --home is the checkout's manager dir, so the CLI's one store
        is the runtime the standalone hook resolves."""
        from agent_harness import context
        manager = self.root / "checkout" / "manager"
        Config(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(manager / "config.json")
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings(), \
                mock.patch.dict(os.environ, {key: "" for key in context.IDENTITY_ENV_KEYS},
                                clear=False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            warnings.simplefilter("ignore", ResourceWarning)
            try:
                cli.main(["--home", str(manager), "interactive", "session", "start",
                          "--host", "claude", "--host-session-id", "hs-sub",
                          "--folder", str(folder)])
            except SystemExit as exc:
                self.assertEqual(exc.code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_enrollment_from_a_subdirectory_is_found_by_the_hook(self):
        sub = self.repo / "deep" / "nested"
        sub.mkdir(parents=True)
        session = self.start_session(sub)
        # The session's worktree is the repository root, the key the hook uses.
        self.assertEqual(session["worktree"], str(self.repo))
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        marker = self.runtime / "context" / "enrolled" / f"{key}.json"
        self.assertTrue(marker.is_file(), "the marker is keyed by the root, not the subfolder")
        # The hook fires from the repository root... and from a DIFFERENT
        # subdirectory: both must find the same enrollment.
        for cwd in (self.repo, sub, self.repo / "deep"):
            with self.subTest(cwd=cwd):
                proc = self.run_hook("claude", "UserPromptSubmit",
                                     {"cwd": str(cwd), "prompt": f"prompt from {cwd.name}"})
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        spool = self.spool_path(session["session_id"])
        self.assertTrue(spool.is_file(), "every prompt in the repository was captured")
        lines = [json.loads(line) for line in spool.read_text().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["session_id"], session["session_id"])


class SpoolIngestTests(HookSpoolTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.runtime)
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.session = self.contexts.open_session(identity(worktree=str(self.repo)))
        self.sid = self.session["session_id"]

    def write_spool(self, prompts):
        path = self.spool_path(self.sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.spool_serial = getattr(self, "spool_serial", 0) + len(prompts)
        with path.open("a") as handle:
            for index, prompt in enumerate(prompts, start=self.spool_serial - len(prompts)):
                handle.write(json.dumps(
                    {"record": "user_prompt", "session_id": self.sid, "host": "claude",
                     "prompt": prompt, "ref": f"host-msg-{index}",
                     "event_id": f"hook{index:04d}",
                     "timestamp": 1793666400.0 + index}) + "\n")

    def test_spool_ingest_is_idempotent(self):
        self.write_spool(["first prompt", "second prompt"])
        first = host_context.ingest_spool(self.store)
        self.assertEqual(first["sessions"], 1)
        events = self.contexts.events_after(self.sid, 0, 50)
        self.assertEqual([event["payload"]["text"] for event in events],
                         ["first prompt", "second prompt"])
        for event in events:
            self.assertEqual(event["kind"], "user_message")
            self.assertEqual(event["source"], "claude")
            self.assertIs(event["authority"], True)
            self.assertIs(event["payload"]["direct"], True)
        # Re-running ingests nothing new (byte-offset state + event ids).
        again = host_context.ingest_spool(self.store)
        self.assertEqual(again["appended"], 0)
        self.assertEqual(self.contexts.event_stats(self.sid)["events"], 2)
        # A later prompt joins on the next harness command.
        self.write_spool(["third prompt"])
        third = host_context.ingest_spool(self.store)
        self.assertEqual(third["appended"], 1)
        self.assertEqual(self.contexts.events_after(self.sid, 2, 50)[0]["payload"]["text"],
                         "third prompt")

    def test_malformed_spool_line_is_a_limitation_not_a_crash(self):
        path = self.spool_path(self.sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("this is not json\n"
                        + json.dumps({"record": "user_prompt", "session_id": self.sid,
                                      "host": "claude", "prompt": "good line",
                                      "ref": "m1", "event_id": "hookmal1",
                                      "timestamp": 1793666400.0}) + "\n", encoding="utf-8")
        report = host_context.ingest_spool(self.store)
        self.assertEqual(report["appended"], 1)
        self.assertEqual(report["malformed"], 1)
        events = self.contexts.events_after(self.sid, 0, 50)
        self.assertEqual([event["payload"]["text"] for event in events], ["good line"])


class PromptHookStateTests(HookSpoolTestCase):
    """An unsupported or untrusted hook is a completeness limitation."""

    def hook_home(self, claude=None, codex=None):
        home = self.root / "hookhome"
        home.mkdir(exist_ok=True)
        for name, document in (("claude", claude), ("codex", codex)):
            if document is None:
                continue
            target = home / (Path(".claude") / "settings.json" if name == "claude"
                             else Path(".codex") / "hooks.json")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document))
        return home

    def marked(self, host):
        return {"hooks": {"UserPromptSubmit": [{"matcher": "", "hooks": [
            {"type": "command",
             "command": f": trypulacion-hook-form=1; '{self.script}' --host {host} UserPromptSubmit",
             "timeout": 5}]}]}}

    def test_unsupported_hook_is_a_completeness_limitation(self):
        home = self.hook_home()  # nothing installed at all
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                state = host_context.prompt_hook_state(host, home=home)
                self.assertFalse(state["installed"])
                self.assertFalse(state["trusted"])
                self.assertIn("UserPromptSubmit", state["limitation"])
        # Claude with the marked prompt hook installed is trusted (settings-
        # resident hooks run without a separate trust grant).
        state = host_context.prompt_hook_state("claude", home=self.hook_home(claude=self.marked("claude")))
        self.assertTrue(state["installed"])
        self.assertTrue(state["trusted"])
        self.assertIsNone(state["limitation"])
        # Codex never reports trust it cannot prove offline: a limitation even
        # when the hook is installed.
        state = host_context.prompt_hook_state("codex", home=self.hook_home(codex=self.marked("codex")))
        self.assertTrue(state["installed"])
        self.assertIsNone(state["trusted"])
        self.assertIsNotNone(state["limitation"])

    def test_foreign_mention_is_not_an_installed_hook(self):
        document = {"hooks": {"UserPromptSubmit": [{"matcher": "", "hooks": [
            {"type": "command",
             "command": "echo trypulacion-hook-form=1 mentions the marker",
             "timeout": 5}]}]}}
        state = host_context.prompt_hook_state("claude", home=self.hook_home(claude=document))
        self.assertFalse(state["installed"])
        self.assertIsNotNone(state["limitation"])


class ImportCliTests(HookSpoolTestCase):
    """`interactive events import` and the status view, end to end."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "profile"
        self.home.mkdir()
        Config(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        source = self.dir = self.root / "sources"
        source.mkdir()
        self.codex = shutil.copy2(CODEX_ROLLOUT, source / "codex.jsonl")

    def run_cli(self, *argv):
        from agent_harness import context
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.dict(os.environ, {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False), \
                    mock.patch("pathlib.Path.home", return_value=self.root / "hookhome"), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_events_import_and_status_show_cursor_and_completeness(self):
        code, out, err = self.run_cli("interactive", "session", "start", "--host", "codex",
                                      "--host-session-id", "hs-1", "--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""), err)
        session = json.loads(out)
        # Enrollment leaves the marker the standalone hook reads.
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        marker = (self.home / ".runtime" / "context" / "enrolled" / f"{key}.json")
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text())["session_id"], session["session_id"])

        code, out, err = self.run_cli("interactive", "events", "import", "--host", "codex",
                                      "--source", str(self.codex))
        self.assertEqual((code, err), (0, ""), err)
        report = json.loads(out)
        self.assertGreater(report["imported"], 0)
        self.assertGreaterEqual(report["counts"]["user_message"], 2)
        self.assertIn("cursor", report)
        self.assertIn("complete", report["completeness"])

        code, out, _ = self.run_cli("interactive", "events", "--after", "0")
        events = json.loads(out)
        corrections = [event for event in events
                       if event["kind"] == "user_message" and event["source"] == "codex"]
        self.assertTrue(corrections)
        self.assertIn("keep my corrections", corrections[-1]["payload"]["text"])
        tool_results = [event for event in events if event["kind"] == "tool_result"]
        self.assertTrue(any(event["artifact_ref"] for event in tool_results))

        # session status shows the last import cursor and completeness.
        code, out, _ = self.run_cli("interactive", "session", "status")
        status = json.loads(out)
        self.assertEqual(status["session"]["session_id"], session["session_id"])
        (imp,) = status["imports"]
        self.assertEqual(imp["host"], "codex")
        self.assertEqual(imp["cursor"]["offset"], self.codex.stat().st_size)
        # The transcript range itself is fully covered (no missing interval);
        # the codex prompt-hook limitation is separate and asserted below.
        self.assertEqual(imp["completeness"]["missing"], [])

        # Re-importing the same source inserts nothing.
        code, out, _ = self.run_cli("interactive", "events", "import", "--host", "codex",
                                    "--source", str(self.codex))
        self.assertEqual(json.loads(out)["imported"], 0)

    def test_import_without_a_session_is_refused(self):
        code, out, err = self.run_cli("interactive", "events", "import", "--host", "codex",
                                      "--source", str(self.codex))
        self.assertEqual(code, 1)
        self.assertIn("session start", err)

    def test_hook_limitation_reaches_the_import_report(self):
        self.run_cli("interactive", "session", "start", "--host", "codex",
                     "--host-session-id", "hs-1", "--folder", str(self.repo))
        code, out, err = self.run_cli("interactive", "events", "import", "--host", "codex",
                                      "--source", str(self.codex))
        self.assertEqual((code, err), (0, ""), err)
        report = json.loads(out)
        # No marked codex prompt hook in the (temp) host home, and codex trust
        # is never claimed offline: the limitation is reported, never hidden.
        self.assertTrue(report["completeness"]["limitations"])
        self.assertTrue(any("UserPromptSubmit" in item
                            for item in report["completeness"]["limitations"]))

    def test_session_status_ingests_the_spool(self):
        code, out, _ = self.run_cli("interactive", "session", "start", "--host", "claude",
                                    "--host-session-id", "hs-2", "--folder", str(self.repo))
        session = json.loads(out)
        spool = (self.home / ".runtime" / "context" / "spool"
                 / f"{session['session_id']}.jsonl")
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(json.dumps(
            {"record": "user_prompt", "session_id": session["session_id"],
             "host": "claude", "prompt": "A prompt captured by the hook",
             "ref": "host-msg-1", "event_id": "hookstat1", "timestamp": 1793666400.0}) + "\n")
        code, out, _ = self.run_cli("interactive", "session", "status")
        status = json.loads(out)
        self.assertGreaterEqual(status["events"], 1)
        code, out, _ = self.run_cli("interactive", "events", "--after", "0")
        events = json.loads(out)
        (prompt,) = [event for event in events
                     if event["payload"].get("text") == "A prompt captured by the hook"]
        self.assertEqual(prompt["source"], "claude")


if __name__ == "__main__":
    unittest.main()
