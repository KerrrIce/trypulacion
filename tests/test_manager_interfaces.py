"""Stage 5 Task 1b: the interactive and headless command groups.

The two new groups (`agent-manager interactive ...`, `agent-manager headless
...`) and the legacy top-level names must be one interface each: the same
parser builders, the same handler functions, one Store, one lock registry and
one runtime directory. The legacy commands are frozen aliases of the grouped
names, so every argv the released baseline (commit 2136212) accepted has to
parse identically after the change. The tests generate the legacy command
list from the baseline parser straight out of Git history, never by hand.
"""
import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import types
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

# This suite leads the combined acceptance run; keep the tests directory on
# sys.path so later modules can import the sibling helper modules (the same
# convention test_worker and test_fix_loop use).
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli, headless, interactive
from tests.profile_fixtures import explicit_profile

REPO = Path(__file__).resolve().parent.parent
BASELINE = "2136212"  # the released baseline this task started from
# A documented command: a line of the module docstring's command sections.
DOCUMENTED = re.compile(r"^    `([a-z][a-z_-]*)`", re.MULTILINE)


def baseline_commit_missing():
    """Why the baseline commit cannot be read here, or None when it can: a
    fresh one-commit checkout (GitHub Actions, ci_like_suite.sh) carries no
    history, so the released parser cannot be loaded from Git there."""
    probe = subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{BASELINE}^{{commit}}"],
                           capture_output=True, text=True)
    return None if probe.returncode == 0 else (
        f"the baseline commit {BASELINE} is not in this repository's history "
        "(a one-commit checkout has none)")


def load_baseline_cli():
    """The pre-change ``agent_harness.cli`` module, from the baseline commit.

    Loading the real released source (with its relative imports intact) gives
    this suite the actual pre-change parser to generate commands from, instead
    of a hand-maintained list that would silently rot.
    """
    source = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{BASELINE}:agent_harness/cli.py"],
        capture_output=True, text=True, check=True).stdout
    module = types.ModuleType("agent_harness._baseline_cli")
    module.__package__ = "agent_harness"
    exec(compile(source, f"{BASELINE}:agent_harness/cli.py", "exec"), module.__dict__)
    return module


def top_choices(parser):
    """The named subcommand parsers of a parser's subparsers action."""
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return action.choices


def value_for(action):
    if action.choices:
        return next(iter(action.choices))
    if action.type in (int, float):
        return "1"
    return "x"  # plain strings and Path values both accept this


def action_argv(action):
    if action.nargs == 0:  # store_true / store_false / count flags
        return [action.option_strings[0]]
    value = value_for(action)
    return [*action.option_strings, value] if action.option_strings else [value]


def minimal_argvs(parser):
    """Every minimal argv satisfying the required actions, one per subcommand.

    Recurses into subcommand trees, so `worker start ...`, `worker wait ...`,
    `graph query ...` and so on are each covered by their own argv.
    """
    argv, handled, subparsers = [], set(), None
    for group in parser._mutually_exclusive_groups:
        if group.required:
            first = group._group_actions[0]
            handled.update(map(id, group._group_actions))
            argv.extend(action_argv(first))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
        elif action.required and id(action) not in handled:
            argv.extend(action_argv(action))
    if subparsers is None:
        yield argv
        return
    for name, sub in subparsers.choices.items():
        for rest in minimal_argvs(sub):
            yield [*argv, name, *rest]


def documented_commands(module):
    return set(DOCUMENTED.findall(module.__doc__))


class LegacyParsingTests(unittest.TestCase):
    def test_every_legacy_command_still_parses(self):
        """Each baseline argv parses as before, except the deferred home default.

        A later stage may only ADD optional destinations to a baseline
        command (their defaults then appear in the new namespace — doctor's
        --runtime, item 4a); every destination the baseline defined must keep
        its exact value apart from home, which is resolved after parsing.
        """
        missing = baseline_commit_missing()
        if missing:
            self.skipTest(missing)
        baseline = load_baseline_cli()
        old, new = baseline.parser(), cli.parser()
        self.assertLessEqual(set(top_choices(old)), set(top_choices(new)))
        argvs = list(minimal_argvs(old))
        self.assertGreater(len(argvs), 20)  # the walk really enumerated the tree
        for argv in argvs:
            with self.subTest(argv=argv):
                expected = vars(old.parse_args(argv))
                parsed = vars(new.parse_args(argv))
                self.assertIsNone(parsed["home"])  # resolved after parsing
                expected["home"] = None
                self.assertEqual({key: parsed[key] for key in expected}, expected)


class SameServicesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / "profile"
        self.home.mkdir()
        # The documented defaults with the manager and worker named: `usage`
        # resolves the roles, and a bare profile would look for a CLI on PATH.
        (self.home / "config.json").write_text(json.dumps(explicit_profile()) + "\n")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            # Each invocation leaves its SQLite connection to the garbage
            # collector (the harness's existing behavior); keep the warning
            # out of the captured stderr this task asserts on.
            warnings.simplefilter("ignore", ResourceWarning)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_worker_list_and_interactive_list_share_the_handler(self):
        for argv in (("worker", "list", "--all"), ("interactive", "list", "--all")):
            code, out, err = self.run_cli(*argv)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), [])
        # The identical outputs above came from one handler: both names
        # dispatch through interactive.worker_command.
        recorded = []

        def recorder(args, workers, loops=None):
            recorded.append(args.worker_command)
            return 0

        with patch.object(interactive, "worker_command", recorder):
            for argv in (("worker", "list", "--all"), ("interactive", "list", "--all")):
                self.run_cli(*argv)
        self.assertEqual(recorded, ["list", "list"])

    def test_status_and_headless_status_share_the_dispatch_and_services(self):
        for argv in (("status",), ("headless", "status")):
            code, out, err = self.run_cli(*argv)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["jobs"], [])
        # One dispatch function serves both names; each invocation resolves
        # to the same command key inside it.
        recorded = []

        def recorder(*a, **k):
            recorded.append(headless.resolve(a[0]))

        with patch.object(headless, "dispatch", recorder):
            for argv in (("status",), ("headless", "status")):
                self.run_cli(*argv)
        self.assertEqual(recorded, ["status", "status"])

    def test_approvals_output_is_identical_through_both_names(self):
        legacy = self.run_cli("approvals")
        grouped = self.run_cli("headless", "approvals")
        self.assertEqual(legacy[0], 0)
        self.assertEqual(legacy, grouped)
        self.assertEqual(json.loads(legacy[1]), [])

    def test_usage_is_one_function_across_both_surfaces(self):
        self.assertIs(headless.run_usage, interactive.run_usage)
        # `headless usage` dispatches through the interactive surface's one
        # handler (main routes the shared command there), byte-identically.
        legacy = self.run_cli("usage")
        self.assertEqual(legacy[0], 0)
        self.assertEqual(self.run_cli("headless", "usage"), legacy)
        self.assertEqual(self.run_cli("interactive", "usage"), legacy)

    def test_one_runtime_serves_every_name(self):
        self.run_cli("worker", "list", "--all")
        self.run_cli("interactive", "list", "--all")
        self.run_cli("status")
        self.run_cli("headless", "status")
        # One runtime directory: one Store (its SQLite database), one lock
        # registry, one call directory — never a second for the group names.
        self.assertEqual({path.name for path in self.home.iterdir()},
                         {"config.json", ".runtime"})
        self.assertTrue((self.home / ".runtime" / "state.sqlite3").is_file())


class PartitionTests(unittest.TestCase):
    def test_interface_groups_partition_the_commands(self):
        parser = cli.parser()
        top = set(top_choices(parser))
        groups = {"interactive", "headless"}
        owned = (documented_commands(interactive) | documented_commands(headless)
                 | documented_commands(cli))
        # Every command is claimed by exactly the documented surfaces, and
        # nothing else: no command lost, no invented command.
        self.assertEqual(owned | groups, top)
        # `usage` is the one documented shared command; nothing else overlaps.
        self.assertEqual(documented_commands(interactive) & documented_commands(headless),
                         {"usage"})
        self.assertEqual(documented_commands(cli) & documented_commands(interactive), set())
        self.assertEqual(documented_commands(cli) & documented_commands(headless), set())

    def test_groups_expose_the_documented_commands(self):
        top = top_choices(cli.parser())
        worker_calls = set(top_choices(top["worker"]))
        # Task 4 added the group-only `state` command beside 2a's session and
        # events, and Task 7a the group-only `accept` (a pinned expectation
        # updated with each).
        self.assertEqual(set(top_choices(top["interactive"])),
                         worker_calls | {"usage", "skills", "graph", "session",
                                         "events", "state", "accept"})
        self.assertEqual(set(top_choices(top["headless"])), documented_commands(headless))

    def test_grouped_and_legacy_names_parse_the_same(self):
        top = top_choices(cli.parser())
        worker_calls = set(top_choices(top["worker"]))
        # The worker call commands hoisted into `interactive` resolve to the
        # `worker` handler and set the dest that handler reads.
        for call in worker_calls:
            with self.subTest(call=call):
                ns = types.SimpleNamespace(command="interactive", interactive_command=call,
                                           worker_command=None)
                self.assertEqual(interactive.resolve(ns), "worker")
                self.assertEqual(ns.worker_command, call)
        for name in ("usage", "skills", "graph"):
            self.assertEqual(interactive.resolve(
                types.SimpleNamespace(command="interactive", interactive_command=name)), name)
        self.assertEqual(interactive.resolve(types.SimpleNamespace(command="worker")), "worker")
        self.assertEqual(headless.resolve(types.SimpleNamespace(command="status")), "status")
        legacy = vars(cli.parser().parse_args(["worker", "list", "--all"]))
        hoisted_ns = cli.parser().parse_args(["interactive", "list", "--all"])
        self.assertEqual(interactive.resolve(hoisted_ns), "worker")
        self.assertEqual(hoisted_ns.worker_command, "list")
        hoisted = vars(hoisted_ns)
        skip = {"command", "worker_command", "interactive_command"}
        self.assertEqual({k: v for k, v in hoisted.items() if k not in skip},
                         {k: v for k, v in legacy.items() if k not in skip})
        self.assertEqual(vars(cli.parser().parse_args(["headless", "status", "--full"]))["full"], True)
        self.assertEqual(headless.resolve(types.SimpleNamespace(command="headless",
                                                                headless_command="status")), "status")


if __name__ == "__main__":
    unittest.main()
