"""Every worker runtime can run a review: the drained-reviewer fallback (item 4b-5)
sends a review to any worker runtime, whose reviewer prompt needs the note."""
import unittest

from agent_harness.cli import parser
from agent_harness.runtimes import get, names, worker_names


class ReviewerPromptNoteTest(unittest.TestCase):
    def test_every_worker_runtime_names_its_reviewer_writes(self):
        for name in worker_names():
            with self.subTest(runtime=name):
                self.assertTrue(get(name).reviewer_writable_note.strip())

    def test_review_runtime_flag_offers_every_reviewer_runtime(self):
        # 8c-2 gave codex the reviewer role but `worker review --runtime codex` was refused.
        for name in names():
            if "reviewer" in get(name).roles:
                with self.subTest(runtime=name):
                    args = parser().parse_args(["worker", "review", "abc", "--spec", "s.md",
                                                "--runtime", name])
                    self.assertEqual(args.runtime, name)


if __name__ == "__main__":
    unittest.main()
