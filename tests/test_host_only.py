"""Tests for the shared outer-host gate (A7, AM-010) and a scan that keeps
every sandbox-nesting skip reason marked OUTER-HOST-ONLY:.

The unit tests mock :func:`host_only.seatbelt_state` and
:func:`host_only.ps_state` (available, missing, unsupported, nested and
ps-blocked behavior), so they run anywhere. The scan test reads the suite's
own sources and fails if any test still skips with an unmarked
sandbox/nesting reason — while ordinary platform or missing-tool
prerequisite skips ("macOS Seatbelt required", "Requires the installed Pi
and node") stay allowed, because they say a tool is absent, not that this
shell is a sandbox that cannot nest one.
"""
import ast
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper is a plain top-level module, importable however this
# suite is invoked (unittest discover or direct module execution).
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import contract

TESTS_DIR = Path(__file__).resolve().parent

# Tokens that mark a skip reason as describing a sandbox limitation (a shell
# that cannot nest sandbox-exec, a blocked ps, a controller sandbox, the need
# for the outer host) rather than a missing tool or platform prerequisite.
NESTING_SKIP = re.compile(r"nest\w*|controller sandbox|outer.host|in.worker|outside|sandbox-exec",
                          re.IGNORECASE)

def iter_skip_reasons(text):
    """Inspect Python calls without mistaking comments or examples for skips."""
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name not in ("skipTest", "SkipTest", "skipIf", "skipUnless"):
            continue
        reason = node.args[-1]
        if isinstance(reason, ast.Constant) and isinstance(reason.value, str):
            yield reason.lineno, reason.value
        elif isinstance(reason, ast.JoinedStr):
            yield reason.lineno, "".join(part.value for part in reason.values
                                        if isinstance(part, ast.Constant))


def dummy_case():
    return unittest.TestCase()


def skip_message(action):
    """Run `action` and return the SkipTest message it raises."""
    try:
        action()
    except unittest.SkipTest as exc:
        return str(exc)
    raise AssertionError("the action did not skip")


class OuterHostGateTests(unittest.TestCase):
    """skip_unless_outer_host, with every behavior mocked: it must skip with
    the marker when nested/missing/ps-blocked and run otherwise."""

    NESTED = (False, "sandbox-exec cannot apply a profile inside this sandbox "
                     "(nested Seatbelt); run the suite on the outer host")
    MISSING = (False, "/usr/bin/sandbox-exec is missing on this host")
    UNSUPPORTED = (False, "Seatbelt is unsupported on Linux")
    PS_BLOCKED = (False, "ps is blocked inside this controller sandbox; "
                         "run the suite on the outer host")
    AVAILABLE = (True, "")

    def test_failed_process_inspection_is_unavailable(self):
        with mock.patch.object(host_only.subprocess, "run", return_value=mock.Mock(
                returncode=2, stderr="ps: unavailable")):
            self.assertFalse(host_only.ps_state.__wrapped__()[0])

    def test_sandbox_probe_detects_application_failure(self):
        with mock.patch.object(host_only.platform, "system", return_value="Darwin"), \
                mock.patch.object(host_only.Path, "is_file", return_value=True), \
                mock.patch.object(host_only.subprocess, "run", return_value=mock.Mock(
                    returncode=1, stderr="sandbox_apply: Operation not permitted")):
            self.assertFalse(host_only.seatbelt_state.__wrapped__()[0])

    def skip_message_for(self, state, **kwargs):
        with mock.patch.object(host_only, "seatbelt_state", return_value=state), \
                mock.patch.object(host_only, "ps_state", return_value=self.AVAILABLE):
            return skip_message(lambda: host_only.skip_unless_outer_host(dummy_case(), **kwargs))

    def test_nested_seatbelt_skips_with_the_marker(self):
        message = self.skip_message_for(self.NESTED)
        self.assertTrue(message.startswith(host_only.MARKER), message)
        self.assertIn("nested Seatbelt", message)

    def test_missing_sandbox_exec_skips_with_the_marker(self):
        message = self.skip_message_for(self.MISSING)
        self.assertTrue(message.startswith(host_only.MARKER), message)
        self.assertIn("missing", message)

    def test_unsupported_platform_skips_with_the_marker(self):
        message = self.skip_message_for(self.UNSUPPORTED)
        self.assertTrue(message.startswith(host_only.MARKER), message)
        self.assertIn("unsupported", message)

    def test_ps_blocked_skips_with_the_marker_when_ps_is_needed(self):
        with mock.patch.object(host_only, "seatbelt_state", return_value=self.AVAILABLE), \
                mock.patch.object(host_only, "ps_state", return_value=self.PS_BLOCKED):
            message = skip_message(
                lambda: host_only.skip_unless_outer_host(dummy_case(), needs_ps=True))
        self.assertTrue(message.startswith(host_only.MARKER), message)
        self.assertIn("ps is blocked", message)

    def test_ps_is_not_probed_when_the_test_does_not_need_it(self):
        ps = mock.Mock(return_value=self.PS_BLOCKED)
        with mock.patch.object(host_only, "seatbelt_state", return_value=self.AVAILABLE), \
                mock.patch.object(host_only, "ps_state", ps):
            host_only.skip_unless_outer_host(dummy_case())  # must not raise
        ps.assert_not_called()

    def test_the_outer_host_runs_the_test(self):
        with mock.patch.object(host_only, "seatbelt_state", return_value=self.AVAILABLE), \
                mock.patch.object(host_only, "ps_state", return_value=self.AVAILABLE):
            host_only.skip_unless_outer_host(dummy_case(), needs_ps=True,
                                             why="detached runner")  # must not raise

    def test_why_names_the_skipped_capability(self):
        message = self.skip_message_for(self.NESTED, why="detached runner")
        self.assertIn("(detached runner)", message)

    def test_class_level_call_raises_skip_test_with_the_marker(self):
        # setUpClass passes the class itself; the helper must raise SkipTest
        # (unittest then skips the whole class), not call an unbound skipTest.
        with mock.patch.object(host_only, "seatbelt_state", return_value=self.NESTED):
            with self.assertRaises(unittest.SkipTest) as caught:
                host_only.skip_unless_outer_host(unittest.TestCase)
        self.assertTrue(str(caught.exception).startswith(host_only.MARKER), caught.exception)

    def test_reasons_compose_through_outer_host_reason(self):
        self.assertEqual(host_only.outer_host_reason("needs ps"),
                         host_only.MARKER + " needs ps")
        self.assertTrue(host_only.outer_host_reason("x").startswith(host_only.MARKER))

    def test_detection_helpers_report_a_well_formed_state(self):
        # On the real host (outer host: usable; sandboxed worker: not), the
        # cached detectors return a bool plus an empty reason exactly when
        # usable, and a non-empty reason naming the obstacle otherwise.
        for usable, reason in (host_only.seatbelt_state(), host_only.ps_state()):
            self.assertIsInstance(usable, bool)
            self.assertEqual(reason == "", usable)

    def test_the_marker_matches_the_report_contract(self):
        # contract.py tells workers how to report these skips; the helper and
        # the contract must agree on the exact strings.
        self.assertEqual(host_only.MARKER, contract.OUTER_HOST_MARKER)
        self.assertEqual(host_only.NOT_RUN_EVIDENCE, contract.OUTER_HOST_EVIDENCE)

    def test_worker_contract_renders_the_report_template(self):
        import json
        text = contract.worker_report_contract(contract.load_report_template())
        self.assertNotIn("{rendered}", text)
        self.assertIn(json.dumps(contract.load_report_template(), indent=2), text)


class MarkedSkipScanTests(unittest.TestCase):
    """No test may skip with an unmarked sandbox/nesting reason (AM-010)."""

    def unmarked(self, text):
        return [f"line {line}: {reason!r}"
                for line, reason in iter_skip_reasons(text)
                if NESTING_SKIP.search(reason) and host_only.MARKER not in reason]

    def test_the_scanner_ignores_comments_and_string_contents(self):
        text = '# self.skipTest("Seatbelt cannot nest")\n'
        text += 'example = \'self.skipTest("Seatbelt cannot nest")\'\n'
        self.assertEqual(self.unmarked(text), [])

    def test_the_scanner_rejects_an_unmarked_nesting_reason(self):
        # The call keywords are spliced in at runtime, so this file's own
        # source never holds the unmarked skip calls it deliberately exhibits
        # (the suite scan below reads this file too).
        text = ("CALL1(\"Seatbelt cannot nest inside this controller sandbox; \"\n"
                "                  \"run outside it\")\n"
                "RAISE2(\"ps is blocked in-worker\")\n"
                "DECOR3(SEATBELT, \"sandbox-exec missing here\")\n")
        for token, call in (("CALL1", "self.skipTest"), ("RAISE2", "unittest.SkipTest"),
                            ("DECOR3", "skipUnless")):
            text = text.replace(token, call)
        self.assertEqual(len(self.unmarked(text)), 3, self.unmarked(text))

    def test_the_scanner_allows_ordinary_prerequisite_skips(self):
        text = ('unittest.skipUnless(SEATBELT, "macOS Seatbelt required")\n'
                'self.skipTest("Requires the installed Pi and node")\n'
                'raise unittest.SkipTest(f"Graphify interpreter not found: {python}")\n'
                'self.skipTest("Requires supplied memory sources and macOS Seatbelt")\n')
        self.assertEqual(self.unmarked(text), [])

    def test_the_scanner_accepts_a_marked_nesting_reason(self):
        text = 'self.skipTest("OUTER-HOST-ONLY: sandbox-exec cannot nest; run outside it")\n'
        self.assertEqual(self.unmarked(text), [])

    def test_every_suite_skip_reason_is_marked_or_an_ordinary_prerequisite(self):
        violations = []
        for path in sorted(TESTS_DIR.glob("*.py")):
            for line, reason in iter_skip_reasons(path.read_text(encoding="utf-8")):
                if NESTING_SKIP.search(reason) and host_only.MARKER not in reason:
                    violations.append(f"{path.name}:{line}: {reason!r}")
        self.assertEqual(
            violations, [],
            "Sandbox/nesting skips must go through host_only.skip_unless_outer_host "
            "(reason starting OUTER-HOST-ONLY:); only ordinary platform or "
            "missing-tool prerequisite skips may stay unmarked")


if __name__ == "__main__":
    unittest.main()
