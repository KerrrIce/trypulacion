import os
import tempfile
import unittest
from pathlib import Path

from agent_harness.skill import install_skill, skill_targets, uninstall_skill


class SkillTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.source = Path(self.tmp.name) / "checkout" / "skills" / "trypulacion"
        self.source.mkdir(parents=True)
        (self.source / "SKILL.md").write_text("# trypulacion\n")
        self.targets = skill_targets(home=self.home)
        # The harness exports this while a job runs; the plain-path tests need it gone.
        self.job = os.environ.pop("AGENT_MANAGER_JOB", None)

    def tearDown(self):
        if self.job is not None:
            os.environ["AGENT_MANAGER_JOB"] = self.job
        self.tmp.cleanup()

    def test_targets_follow_flags(self):
        self.assertEqual(skill_targets(home=self.home),
                         [self.home / ".claude" / "skills" / "trypulacion",
                          self.home / ".agents" / "skills" / "trypulacion"])
        self.assertEqual(skill_targets(claude=False, home=self.home),
                         [self.home / ".agents" / "skills" / "trypulacion"])
        self.assertEqual(skill_targets(codex=False, home=self.home),
                         [self.home / ".claude" / "skills" / "trypulacion"])
        self.assertEqual(skill_targets(claude=False, codex=False, home=self.home), [])

    def test_pi_and_jcode_targets_are_opt_in(self):
        targets = skill_targets(claude=False, codex=False, pi=True, jcode=True, home=self.home)
        self.assertEqual(targets, [self.home / ".pi" / "agent" / "skills" / "trypulacion",
                                   self.home / ".jcode" / "skills" / "trypulacion"])
        self.assertEqual([r["action"] for r in install_skill(targets, source=self.source)],
                         ["linked", "linked"])
        self.assertEqual([r["action"] for r in uninstall_skill(targets, source=self.source)],
                         ["removed", "removed"])

    def test_install_links_both_targets(self):
        results = install_skill(self.targets, source=self.source)
        self.assertEqual([r["action"] for r in results], ["linked", "linked"])
        for target in self.targets:
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), self.source.resolve())
            self.assertEqual((target / "SKILL.md").read_text(), "# trypulacion\n")

    def test_second_install_reports_already_installed(self):
        install_skill(self.targets, source=self.source)
        results = install_skill(self.targets, source=self.source)
        self.assertEqual([r["action"] for r in results], ["already_installed", "already_installed"])
        for target in self.targets:
            self.assertEqual(target.resolve(), self.source.resolve())

    def test_foreign_target_refuses_without_touching_anything(self):
        foreign = self.targets[0]
        foreign.mkdir(parents=True)
        (foreign / "keep.txt").write_text("precious\n")
        with self.assertRaises(ValueError) as ctx:
            install_skill(self.targets, source=self.source)
        self.assertIn(str(foreign), str(ctx.exception))
        self.assertFalse(foreign.is_symlink())
        self.assertEqual((foreign / "keep.txt").read_text(), "precious\n")
        self.assertFalse(os.path.lexists(self.targets[1]), "no half install at the other target")

    def test_broken_symlink_is_foreign(self):
        broken = self.targets[0]
        broken.parent.mkdir(parents=True)
        broken.symlink_to(Path(self.tmp.name) / "gone")
        with self.assertRaises(ValueError):
            install_skill(self.targets, source=self.source)

    def test_dry_run_creates_nothing(self):
        results = install_skill(self.targets, source=self.source, dry_run=True)
        self.assertEqual([r["action"] for r in results], ["would_link", "would_link"])
        for target in self.targets:
            self.assertFalse(os.path.lexists(target))

    def test_uninstall_removes_ours_and_skips_foreign(self):
        install_skill(self.targets, source=self.source)
        foreign = self.targets[1]
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        foreign.unlink()
        foreign.symlink_to(elsewhere)
        results = uninstall_skill(self.targets, source=self.source)
        self.assertEqual([r["action"] for r in results], ["removed", "skipped_foreign"])
        self.assertFalse(os.path.lexists(self.targets[0]))
        self.assertTrue(foreign.is_symlink())
        self.assertEqual(foreign.resolve(), elsewhere.resolve())
        self.assertEqual(uninstall_skill(self.targets, source=self.source)[0]["action"], "not_installed")

    def test_uninstall_dry_run_keeps_links(self):
        install_skill(self.targets, source=self.source)
        results = uninstall_skill(self.targets, source=self.source, dry_run=True)
        self.assertEqual([r["action"] for r in results], ["would_remove", "would_remove"])
        for target in self.targets:
            self.assertTrue(target.is_symlink())

    def test_job_environment_refuses(self):
        os.environ["AGENT_MANAGER_JOB"] = "abc123"
        try:
            with self.assertRaises(ValueError):
                install_skill(self.targets, source=self.source)
            with self.assertRaises(ValueError):
                install_skill(self.targets, source=self.source, dry_run=True)
            with self.assertRaises(ValueError):
                uninstall_skill(self.targets, source=self.source)
            with self.assertRaises(ValueError):
                uninstall_skill(self.targets, source=self.source, dry_run=True)
        finally:
            os.environ.pop("AGENT_MANAGER_JOB")
        for target in self.targets:
            self.assertFalse(os.path.lexists(target))


if __name__ == "__main__":
    unittest.main()
