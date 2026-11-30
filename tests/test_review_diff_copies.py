"""A module moved behind a compatibility shim stays reviewable: full diffs
find copies, so the moved body is not counted twice against the review
evidence limit (6b moved Graphify and its review was refused at 478 KB)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_harness.folder import Folder


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class ReviewDiffCopiesTest(unittest.TestCase):
    def test_moved_module_behind_a_shim_diffs_as_a_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init", "-q")
            body = "".join(f"value_{i} = {i}\n" for i in range(400))
            (repo / "old.py").write_text(body)
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "base", "--no-verify")
            base = git(repo, "rev-parse", "HEAD")
            (repo / "pkg").mkdir()
            (repo / "pkg" / "mod.py").write_text(body)
            (repo / "old.py").write_text("from pkg.mod import *\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "move", "--no-verify")
            folder = Folder(repo)
            diff = folder.diff(base, git(repo, "rev-parse", "HEAD"))
            self.assertIn("copy from old.py", diff)
            self.assertIn("copy to pkg/mod.py", diff)
            # The moved body is not repeated as added lines.
            self.assertNotIn("+value_1 = 1\n", diff)
            # The --stat form is unchanged.
            self.assertIn("pkg/mod.py", folder.diff(base, "HEAD", stat=True))


if __name__ == "__main__":
    unittest.main()
