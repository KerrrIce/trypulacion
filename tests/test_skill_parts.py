"""Task 6 (skill split): the manager skill is a short core plus on-demand parts.

``skills/trypulacion/SKILL.md`` becomes a core of at most 60 lines that keeps
the unchanged frontmatter, the role and launcher, the shortened baselines and
authority, the stage file format (with ``checks`` and ``preset``), start/wait/
digest/accept-or-revise, the never-missed rules (exact safety sentences, the
hooks/denial rule) and one pointer line per part. "Review and corrections",
"Headless jobs", "Graph context" and "Maintenance" (plus ``usage``, ``install``,
``install-skill`` and ``install-hooks``) move without changing meaning into
review.md, headless.md, graph.md and admin.md beside the core.

These structural tests were written before the split: against the single
134-line SKILL.md the length, trigger, preset and moved-content tests fail,
while the frontmatter and command-reference guards already hold and keep
holding across the split.
"""
import contextlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_harness import cli
from agent_harness.config import Config

SKILL_DIR = Path(__file__).resolve().parent.parent / "skills" / "trypulacion"
CORE = SKILL_DIR / "SKILL.md"
# Stage 5 Task 3b-1 adds context.md (durable sessions and the maintenance
# queue) as a fifth on-demand part beside the four Task 6 created.
PART_FILES = ("review.md", "headless.md", "graph.md", "context.md", "admin.md", "parallel.md")

# The frontmatter exactly as it was at the start of Task 6 (copied, not parsed
# out of the live file, so any edit to it fails this test).
NAME_LINE = "name: trypulacion"
DESCRIPTION_LINE = (
    'description: Act as the manager of the configured coding worker '
    '(detected CLI defaults unless configured) '
    'that edits the current folder in place inside a write sandbox, or hand work to '
    'the headless manager that runs it unattended. Use when the user asks to '
    'delegate, hand off, or have "the worker" or "GLM" do coding work; to run a '
    'multi-stage job through the agent manager; to queue a job that continues '
    'without the session; or to check, review, approve, stop or clean up worker '
    'calls and headless jobs.'
)

SAFETY_SENTENCES = (
    "Do not edit the checkout during a call.",
    "Commit/publish only when the user authorized it.",
)

# ``trypulacion <word> [<word>]`` command references: a bare word after the
# launcher name (backticks or a shell block), never a path such as
# ``bin/trypulacion`` (no space follows the name there).
COMMAND_RE = re.compile(r"trypulacion ([a-z][a-z0-9-]*)(?: ([a-z][a-z0-9-]*))?")

# Part references written as bare hyphenated filenames (``review.md``), never
# path-qualified names such as ``docs/approved-spec.md`` or the underscored
# ``harness_mapping.md`` link, whose ``mapping.md`` tail must not match.
PART_RE = re.compile(r"(?<![\w/.-])([a-z][a-z0-9-]*\.md)\b")

# Sentinel sentences that must survive the move verbatim, per part.
MOVED_SENTENCES = {
    "review.md": (
        "# Review and corrections",
        "This creates a bounded evidence package containing spec, task, report, "
        "diff and exact snapshot IDs",
        "Require `complete=true`, both spec/quality verdicts `pass`, passed review "
        "checks, and no critical/important findings.",
        "Main-agent edits after review invalidate it.",
        "Never resume an implementer as a reviewer.",
        "Stop after three unsuccessful task attempts and bring unresolved findings "
        "to the user.",
        "Do not claim completion from a review verdict alone.",
    ),
    "headless.md": (
        "# Headless jobs",
        "Without `--spec`, integrated intake creates a durable `paused_input` "
        "design hold before task calls.",
        "Do not approve a design or invent user answers yourself.",
        "`--remember` grants future jobs authority and requires that explicit choice.",
        "The memory directory is granted automatically from the profile; a bad "
        "memory configuration pauses the integrated job instead.",
    ),
    "graph.md": (
        "# Graph context (optional)",
        "Query that binding, never the graph files",
        "They are never test or review evidence, and no query builds, installs or "
        "modifies graphs.",
    ),
    "admin.md": (
        "`worker prune --dry-run` previews old snapshot ref removal.",
        "nothing outside the profile's `.runtime/graphs/` is touched",
        "These do not install plugins or change project setup.",
        "An explicit global install now needs `install-skill --codex --scope global` "
        "and separate authorization for that external change.",
        "`install-hooks`",
        "`trypulacion usage` (read-only unless `--refresh` is explicitly requested)",
    ),
}


# The coalesced-waiting example section (docs/plans/specs/
# s5-coalesced-waiting.md): the fenced javascript block context.md carries
# under "## Coalesced Codex waiting", extracted whole for the offline node
# run below (the first-line // @exec pragma is a comment, harmless in JS).
EXAMPLE_RE = re.compile(
    r"## Coalesced Codex waiting.*?```js\n(.*?)\n```", re.DOTALL)

# The offline runner: it defines the exec cell's real helper surface
# (text/notify/setTimeout/clearTimeout and the nested tools object) with
# mocks, then evaluates the example exactly as written in context.md.
# The mocked tools expose exactly what the real host exposes inside a cell
# (verified against the frozen candidate-1 rollout declaration): the
# exec_command starter (cmd, yield_time_ms) returning output, an optional
# NUMERIC session_id while the process still runs and exit_code when it
# finished during that call, and write_stdin for the polls. "pass()" models
# time passing while an inner poll waits, so the 45000 ms heartbeat fires
# during the wait without the test ever sleeping.
RUNNER_PRELUDE = """'use strict';
const record = { starter: null, stdin: [], texts: [], notifies: [], timeouts: [],
                 cleared: [], armedAtStart: false, error: null, ok: false };
globalThis.text = (v) => record.texts.push(String(v));
globalThis.notify = (v) => record.notifies.push(String(v));
let nextId = 1;
const pending = [];
globalThis.setTimeout = (cb, ms) => {
  const id = nextId++;
  record.timeouts.push({ id, ms });
  pending.push({ id, cb });
  return id;
};
globalThis.clearTimeout = (id) => {
  record.cleared.push(id);
  const i = pending.findIndex((p) => p.id === id);
  if (i >= 0) pending.splice(i, 1);
};
const SCENARIO = process.argv[2];
// "pass()" models time passing while an inner poll waits: it fires exactly
// the timers already due (each at most once); a re-armed heartbeat waits for
// the next poll, never looping synchronously.
const pass = () => { const due = pending.splice(0, pending.length); for (const p of due) p.cb(); };
const SESSION = 4242;  // numeric, like the real session_id schema
globalThis.tools = {
  exec_command: async (args) => {
    record.starter = args;
    record.armedAtStart = record.timeouts.length > 0;
    if (SCENARIO === "starter_reject") throw new Error("no such command");
    if (SCENARIO === "immediate") return { output: "quick finish\\n", exit_code: 3 };
    return { output: "started output\\n", session_id: SESSION };
  },
  write_stdin: async (args) => {
    record.stdin.push(args);
    pass();
    if (SCENARIO === "error") throw new Error("boom");
    return record.stdin.length === 1
      ? { output: "", session_id: SESSION }
      : { output: "final digest line\\n", exit_code: 0 };
  },
};
(async () => {
"""
RUNNER_TAIL = """
})().then(() => { record.ok = true; },
         (e) => { record.error = String((e && e.message) || e); })
  .then(() => { console.log(JSON.stringify(record)); });
"""


def core_text():
    return CORE.read_text(encoding="utf-8")


def part_texts():
    """Every part file that exists, keyed by name (missing ones are reported
    by the structural tests, not by crashing the reference guards)."""
    return {name: (SKILL_DIR / name).read_text(encoding="utf-8")
            for name in PART_FILES if (SKILL_DIR / name).is_file()}


def subcommands(parser):
    """Top-level subcommand parsers of ``cli.parser()``."""
    return parser._subparsers._group_actions[0].choices


class SkillCoreTestCase(unittest.TestCase):
    def test_core_is_short(self):
        self.assertLessEqual(len(core_text().splitlines()), 60,
                             "the core must stay at most 60 lines")

    def test_frontmatter_unchanged(self):
        lines = core_text().splitlines()
        self.assertEqual(lines[0], "---")
        end = lines.index("---", 1)
        frontmatter = lines[1:end]
        self.assertIn(NAME_LINE, frontmatter)
        self.assertIn(DESCRIPTION_LINE, frontmatter)
        self.assertEqual([l for l in frontmatter if l.startswith("name:")], [NAME_LINE])
        self.assertEqual([l for l in frontmatter if l.startswith("description:")],
                         [DESCRIPTION_LINE])

    def test_safety_sentences_in_core(self):
        core = core_text()
        for sentence in SAFETY_SENTENCES:
            self.assertIn(sentence, core)

    def test_hooks_rule_line_in_core(self):
        core = core_text()
        self.assertRegex(core, r"[Hh]ooks enforce the edit and Git rules")
        self.assertIn("a denial is a rule, not an error to work around", core)

    def test_stage_format_keeps_checks_and_preset(self):
        core = core_text()
        self.assertIn('"checks"', core)
        self.assertRegex(core, r"preset")

    def test_part_triggers_in_core(self):
        core = core_text()
        for name in PART_FILES:
            self.assertIn(f"read {name} beside this file", core, name)

    def test_parts_referenced_and_present(self):
        core = core_text()
        referenced = set(PART_RE.findall(core))
        on_disk = {p.name for p in SKILL_DIR.glob("*.md")} - {"SKILL.md"}
        self.assertEqual(on_disk, set(PART_FILES),
                         "the split creates exactly the four named parts")
        self.assertFalse(referenced - on_disk,
                         f"parts named in SKILL.md but missing: {sorted(referenced - on_disk)}")
        self.assertFalse(on_disk - referenced,
                         f"part files never referenced by SKILL.md: {sorted(on_disk - referenced)}")

    def test_moved_sections_are_intact(self):
        for name, sentences in MOVED_SENTENCES.items():
            path = SKILL_DIR / name
            self.assertTrue(path.is_file(), f"{name} must exist beside SKILL.md")
            text = path.read_text(encoding="utf-8")
            for sentence in sentences:
                self.assertIn(sentence, text, f"{name} lost: {sentence[:60]}...")

    def test_commands_exist(self):
        parser = cli.parser()
        top = subcommands(parser)
        texts = {"SKILL.md": core_text(), **part_texts()}
        for where, text in texts.items():
            for match in COMMAND_RE.finditer(text):
                first, second = match.group(1), match.group(2)
                self.assertIn(first, top,
                              f"{where}: 'trypulacion {first}' is not a top-level subcommand")
                if first in ("worker", "graph"):
                    subs = subcommands(top[first])
                    self.assertIsNotNone(
                        second, f"{where}: 'trypulacion {first}' needs its subcommand")
                    self.assertIn(second, subs,
                                  f"{where}: 'trypulacion {first} {second}' is not a "
                                  f"{first} subcommand")

    def test_core_teaches_the_docs_folder_for_working_documents(self):
        # Item 2 (NEXT_UPDATE_PLAN): plans, specs, debug notes, reports,
        # reviews and handoffs belong in the project's .docs/<type>/, never
        # in tracked docs/.
        core = core_text()
        self.assertIn(".docs/<type>/", core)


# The Claude Code wait the core skill teaches (item 1, NEXT_UPDATE_PLAN):
# `--timeout <manager_cache_refresh_seconds>` so the manager's prompt cache
# never expires mid-wait; exit 2 means still running — answer one line, re-arm.
CLAUDE_WAIT_RE = re.compile(
    r"Claude Code: run `trypulacion worker wait ID --timeout (\d+) --show`")


class CacheRefreshWaitTestCase(unittest.TestCase):
    """Item 1 (NEXT_UPDATE_PLAN): a Claude Code manager's one background wait
    ends before its 1-hour prompt cache expires (exit 2, the call still
    running), so it answers with one line and starts the same wait again. The
    core skill and `worker wait --help` teach the profile's
       `manager_cache_refresh_seconds`; Codex hosts keep the 7200 s wait."""

    def wait_help(self, cache_refresh="unset"):
        """The rendered `worker wait --timeout` help for one refresh value;
        "unset" builds the parser exactly as a bare cli.parser() call."""
        parser = (cli.parser() if cache_refresh == "unset"
                  else cli.parser(cache_refresh=cache_refresh))
        worker = subcommands(parser)["worker"]
        wait = worker._subparsers._group_actions[0].choices["wait"]
        helps = [action.help for action in wait._actions
                 if "--timeout" in action.option_strings and action.help]
        self.assertTrue(helps, "`worker wait` must document --timeout")
        return " ".join(helps)

    def test_skill_claude_wait_is_the_config_default(self):
        match = CLAUDE_WAIT_RE.search(core_text())
        self.assertIsNotNone(match,
                             "the core must teach the Claude Code background wait")
        self.assertEqual(int(match.group(1)), Config().manager_cache_refresh_seconds,
                         "the skill's Claude wait timeout is the profile's "
                         "manager_cache_refresh_seconds, so they cannot drift")
        core = core_text()
        self.assertIn("manager_cache_refresh_seconds", core)
        self.assertIn("answer with one line", core)
        self.assertIn("no `worker show` on that refresh turn", core)
        # The Codex sentence keeps its own, unchanged wait.
        self.assertIn("start the next wait only after it exits 2", core)

    def test_worker_wait_help_names_the_refresh_value(self):
        text = self.wait_help()
        self.assertIn("manager_cache_refresh_seconds", text)
        self.assertIn(str(Config().manager_cache_refresh_seconds), text)
        self.assertIn("7200", text)

    def test_worker_wait_help_names_a_loaded_profiles_value(self):
        self.assertIn("manager_cache_refresh_seconds (1800;", self.wait_help(1800))
        # A null key is not "no value given": the refresh is off, so the
        # plain 7200 s wait is taught (the default help still says 3480).
        self.assertIn("manager_cache_refresh_seconds (7200;", self.wait_help(None))
        self.assertNotIn("(3480;", self.wait_help(None))

    def test_main_wait_help_names_the_loaded_profiles_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = Config()
            cfg.manager_cache_refresh_seconds = 1800
            cfg.save(home / "config.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as raised:
                    cli.main(["--home", str(home), "worker", "wait", "--help"])
            self.assertEqual(raised.exception.code, 0)
            self.assertIn("manager_cache_refresh_seconds (1800;", out.getvalue())

    def test_main_wait_help_survives_null_and_broken_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = Config()
            cfg.manager_cache_refresh_seconds = None
            cfg.save(home / "config.json")
            config = home / "config.json"
            # null key: the refresh is off, so the plain 7200 s wait is taught.
            for expected, damage in (("(7200;", lambda: None),
                                     ("(3480;", lambda: config.write_text("{not json")),
                                     ("(3480;", lambda: config.unlink())):
                with self.subTest(expected=expected):
                    damage()
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        with self.assertRaises(SystemExit) as raised:
                            cli.main(["--home", str(home), "worker", "wait", "--help"])
                    self.assertEqual(raised.exception.code, 0)
                    self.assertIn("manager_cache_refresh_seconds " + expected, out.getvalue())

    def test_the_profile_probe_never_prints_or_exits(self):
        # A malformed --home argv is the real parser's error to report: the
        # tiny pre-parse falls back to UNSET silently, printing no usage of
        # its own and never exiting.
        for argv in (["--home"], ["--home", "--timeout"]):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    value = cli.profile_cache_refresh(argv)
                self.assertIs(value, cli.CACHE_REFRESH_UNSET, argv)
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        # The real parser still reports the malformed argv itself.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as raised:
                cli.main(["--home"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("usage:", err.getvalue())

    def test_main_wait_help_survives_any_profile_error(self):
        # Any load failure — even one outside OSError/ValueError, like an
        # unknown timezone's ZoneInfoNotFoundError (a KeyError) — must not
        # break the CLI: the help renders the default and exits 0.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = Config()
            cfg.timezone = "Not/A_Zone"
            cfg.save(home / "config.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as raised:
                    cli.main(["--home", str(home), "worker", "wait", "--help"])
            self.assertEqual(raised.exception.code, 0)
            self.assertIn("manager_cache_refresh_seconds (3480;", out.getvalue())


class CleanupSkillTestCase(unittest.TestCase):
    """Item 3 (NEXT_UPDATE_PLAN): the skill teaches the `intermediate`
    declaration (workers and manager alike) and makes `cleanup --dry-run`
    then `cleanup` the last step after final acceptance."""

    def test_the_core_teaches_the_intermediate_declaration(self):
        core = core_text()
        self.assertIn("`intermediate`", core)
        self.assertIn("one-line purpose", core)
        self.assertIn("leftovers", core)

    def test_the_final_step_after_acceptance_is_cleanup(self):
        review_text = part_texts()["review.md"]
        self.assertIn("final acceptance", review_text)
        self.assertIn("`trypulacion cleanup --dry-run`", review_text)
        self.assertIn("`trypulacion cleanup`", review_text)

    def test_admin_documents_the_cleanup_command(self):
        admin = part_texts()["admin.md"]
        self.assertIn("`trypulacion cleanup ID... [--dry-run]`", admin)
        self.assertIn("intermediate", admin)
        self.assertIn("pre-cleanup", admin)
        # The exact visibility and restore semantics (review round 3):
        # ignored files are invisible to the snapshots, and the ref restores
        # repository files only.
        self.assertIn("appears in no list and is never deleted", admin)
        self.assertIn('"not visible to the snapshots"', admin)
        self.assertIn("`skipped`", admin)
        self.assertIn("restores deleted repository files only", admin)
        self.assertIn("not restorable", admin)

    def test_review_names_the_cleanup_visibility_and_restore_scope(self):
        review_text = part_texts()["review.md"]
        self.assertIn("`skipped`", review_text)
        self.assertIn("not restorable", review_text)


class CoalescedWaitingTestCase(unittest.TestCase):
    """Stage 5 coalesced waiting (docs/plans/specs/s5-coalesced-waiting.md):
    the core requires reading the context.md section before any Codex
    waiting, that section carries one adaptable executable example, and the
    example behaves correctly offline — the real exec_command starter with
    its real response schema (output, optional numeric session_id while
    running, exit_code on completion, thrown errors propagating), the
    heartbeat armed before the starter, empty poll to completion, preserved
    outputs, one session, a 45000 ms notify heartbeat cleared in finally,
    immediate nonzero completion and starter rejection — without any model
    call."""

    def context_text(self):
        return (SKILL_DIR / "context.md").read_text(encoding="utf-8")

    def example_source(self):
        match = EXAMPLE_RE.search(self.context_text())
        self.assertIsNotNone(
            match, "context.md must carry the Coalesced Codex waiting example")
        return match.group(1)

    def test_core_requires_the_section_before_codex_waiting(self):
        core = core_text()
        self.assertIn("Coalesced Codex waiting", core)
        self.assertRegex(
            core, r"read the Coalesced Codex waiting section in context\.md")
        # The core keeps the coalesced pattern itself: one cell, a 10-minute
        # initial outer yield, 60-second inner polls, the heartbeat and the
        # same-cell functions.wait fallback.
        self.assertIn('// @exec: {"yield_time_ms": 600000}', core)
        self.assertIn('chars: "", yield_time_ms: 60000', core)
        self.assertIn("45000", core)
        self.assertIn("functions.wait({cell_id, yield_time_ms: 60000})", core)

    def test_context_section_carries_the_pattern(self):
        text = self.context_text()
        self.assertIn("## Coalesced Codex waiting", text)
        self.assertIn('// @exec: {"yield_time_ms": 600000}', text)
        # The real host exposes exec_command and write_stdin inside a cell
        # (frozen candidate-1 rollout); there is no tools.shell starter.
        self.assertIn("tools.exec_command", text)
        self.assertIn("yield_time_ms: 1000", text)
        self.assertIn("while (r.session_id)", text)
        self.assertIn('chars: "", yield_time_ms: 60000', text)
        self.assertIn("45000", text)
        self.assertIn("setTimeout", text)
        self.assertIn("clearTimeout", text)
        self.assertIn("finally", text)
        self.assertIn("notify", text)
        self.assertIn("functions.wait({cell_id, yield_time_ms: 60000})", text)
        self.assertIn("that same cell_id", text)
        # The waiting counts span whole candidate episodes, not one call.
        self.assertIn("per episode", text)
        self.assertNotIn("per call on empty", text)
        # Only helpers the exec cell really provides: notify is a cell
        # helper, never a nested tools function, setInterval does not exist
        # (a mention explaining that is fine, a call is not), and the real
        # response schema has no status field to branch on.
        self.assertNotIn("tools.shell", text)
        self.assertNotIn("tools.notify", text)
        self.assertNotIn("setInterval(", text)
        self.assertNotIn("r.status", text)

    def run_example(self, scenario):
        """Execute the context.md example under node with mocked helpers."""
        node = shutil.which("node")
        if node is None:
            self.skipTest("OUTER-HOST-ONLY: node is not installed, the offline "
                          "example check cannot run")
        source = self.example_source()
        self.assertEqual(source.splitlines()[0],
                         '// @exec: {"yield_time_ms": 600000}',
                         "the example's first line must be the outer pragma")
        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp) / "runner.js"
            runner.write_text(RUNNER_PRELUDE + source + RUNNER_TAIL,
                              encoding="utf-8")
            proc = subprocess.run([node, str(runner), scenario],
                                  capture_output=True, text=True, timeout=30,
                                  cwd=tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_example_empty_poll_to_completion(self):
        record = self.run_example("complete")
        self.assertIsNone(record["error"])
        self.assertTrue(record["ok"])
        # One wait command through the real starter, started once with a
        # single 1-second initial yield; the heartbeat was already armed
        # when the starter ran, and its timer asked for 45000 ms and fired
        # while the inner polls waited.
        self.assertIn("worker wait", record["starter"]["cmd"])
        self.assertEqual(record["starter"]["yield_time_ms"], 1000)
        self.assertTrue(record["armedAtStart"])
        self.assertTrue(record["timeouts"])
        self.assertEqual({t["ms"] for t in record["timeouts"]}, {45000})
        self.assertGreaterEqual(len(record["notifies"]), 1)
        # Two inner polls on that same numeric session, both empty
        # 60000 ms polls.
        self.assertEqual(len(record["stdin"]), 2)
        for call in record["stdin"]:
            self.assertEqual(call["session_id"], 4242)
            self.assertEqual(call["chars"], "")
            self.assertEqual(call["yield_time_ms"], 60000)
        # Every nonempty output and the real exit survive; the heartbeat was
        # cleared in finally (the last re-armed timer id).
        self.assertIn("started output", "".join(record["texts"]))
        self.assertIn("final digest line", "".join(record["texts"]))
        self.assertTrue(any("exited 0" in t for t in record["texts"]))
        self.assertEqual(record["cleared"], [record["timeouts"][-1]["id"]])

    def test_example_error_path_clears_heartbeat_and_keeps_the_error(self):
        record = self.run_example("error")
        self.assertEqual(record["error"], "boom")
        self.assertFalse(record["ok"])
        # The starter's nonempty output was still preserved, the heartbeat
        # was armed before the starter, fired during the failing poll and
        # finally cleared the timer.
        self.assertEqual(record["texts"], ["started output\n"])
        self.assertTrue(record["armedAtStart"])
        self.assertGreaterEqual(len(record["notifies"]), 1)
        self.assertEqual(len(record["stdin"]), 1)
        self.assertEqual(record["cleared"], [record["timeouts"][-1]["id"]])

    def test_example_immediate_nonzero_exit(self):
        record = self.run_example("immediate")
        self.assertIsNone(record["error"])
        self.assertTrue(record["ok"])
        # The command finished inside the starter's yield: no session_id, so
        # no write_stdin poll at all, the nonzero exit is reported and the
        # armed heartbeat is cleaned up.
        self.assertEqual(record["stdin"], [])
        self.assertTrue(record["armedAtStart"])
        self.assertIn("quick finish", "".join(record["texts"]))
        self.assertTrue(any("exited 3" in t for t in record["texts"]))
        self.assertEqual(record["cleared"], [record["timeouts"][0]["id"]])

    def test_example_starter_rejection_keeps_error_and_cleanup(self):
        record = self.run_example("starter_reject")
        self.assertEqual(record["error"], "no such command")
        self.assertFalse(record["ok"])
        # The surrounding try/finally clears the heartbeat even when the
        # starter itself throws, and the real error propagates untouched.
        self.assertEqual(record["texts"], [])
        self.assertEqual(record["stdin"], [])
        self.assertTrue(record["armedAtStart"])
        self.assertEqual(record["cleared"], [record["timeouts"][0]["id"]])

    def test_review_acceptance_example_names_the_exact_snapshot(self):
        text = (SKILL_DIR / "review.md").read_text(encoding="utf-8")
        # The OCR acceptance example passes the returned reviewed_head
        # explicitly via --commit (HEAD stays the initial commit for
        # uncommitted worker changes) and requires a distinct final stage
        # acceptance tied to the cumulative final review's reviewed head.
        self.assertIn(
            "trypulacion interactive accept --stage JOB:N --review REVIEW_ID "
            "--commit REVIEWED_HEAD", text)
        self.assertIn("returned `reviewed_head`", text)
        self.assertIn("HEAD stays the initial commit", text)
        self.assertIn("distinct final stage acceptance", text)


if __name__ == "__main__":
    unittest.main()
