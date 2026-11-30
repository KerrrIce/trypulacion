"""The suite's fail-fast interpreter guard (NEXT_STAGES_PLAN Q1).

A Python below 3.12 used to produce a wall of unrelated import and
annotation errors that looked like code failures. Importing ``agent_harness``
— the first thing every test module and entry point touches — must refuse
such an interpreter with one message naming the found and required versions.
The guard is unit-tested with fake version tuples only: the real interpreter
here is already 3.14, and asserting on it would tie the test to the host.
"""
import unittest

from agent_harness import REQUIRED_PYTHON, ensure_python_version


class EnsurePythonVersionTests(unittest.TestCase):
    def test_versions_below_the_floor_exit_naming_both_versions(self):
        for below in ((3, 9, 6), (3, 10, 14), (3, 11, 0), (3, 11, 9),
                      (2, 7, 18)):
            with self.subTest(below=below):
                with self.assertRaises(SystemExit) as caught:
                    ensure_python_version(below)
                message = str(caught.exception)
                self.assertIn(".".join(str(part) for part in below), message,
                              "the found version must be named")
                self.assertIn(f"{REQUIRED_PYTHON[0]}.{REQUIRED_PYTHON[1]}", message,
                              "the required version must be named")

    def test_the_floor_and_newer_versions_are_accepted(self):
        for fine in ((3, 12, 0), (3, 12, 7), (3, 14, 7), (4, 0, 0)):
            with self.subTest(fine=fine):
                self.assertIsNone(ensure_python_version(fine))


if __name__ == "__main__":
    unittest.main()
