"""Repository readiness for going public (item 7a).

Two checks from `.docs/specs/next-update-item7-github-readiness.md`: the
project declares its licence (Apache-2.0) with the licence files present,
and the CI workflow runs the one documented suite command. Both read the
checkout as plain text/tomllib only — no YAML dependency, no network, no
outer host — so they run anywhere the suite runs.
"""
import json
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

#: The repository root (this file is <root>/tests/test_repo_readiness.py).
ROOT = Path(__file__).resolve().parents[1]

#: The suite command documented in README.md, docs/DEVELOPMENT.md and
#: CONTRIBUTING.md; CI must run exactly this.
SUITE_NEEDLES = (
    "macos-latest",
    'python-version: "3.14"',
    "pull_request",
    "push",
    "main",
    "env -u AGENT_MANAGER_JOB",
    "GIT_CEILING_DIRECTORIES",
    "PYTHONDONTWRITEBYTECODE",
    "python3.14 -m unittest discover -s tests -v",
)


class PublicationReadinessTests(unittest.TestCase):
    def test_graphify_default_resolves_against_current_home(self):
        from agent_harness.graph_adapter import GraphifyAdapter

        with patch.dict("os.environ", {"HOME": "/home/example"}, clear=True):
            self.assertEqual(GraphifyAdapter().python,
                             "/home/example/.local/share/uv/tools/graphifyy/bin/python")

    def test_tracked_files_contain_no_personal_home_paths(self):
        files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).split(b"\0")
        pattern = re.compile(rb"/(?:Users|home)/(?!example/)[^/\s\x00]+/")
        violations = []
        for name in filter(None, files):
            path = ROOT / name.decode("utf-8")
            if path.is_file() and pattern.search(path.read_bytes()):
                violations.append(str(path.relative_to(ROOT)))
        self.assertEqual(violations, [], f"personal home paths in: {violations}")

    def test_example_profile_loads_and_local_profile_is_untracked(self):
        from agent_harness.config import Config

        files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).split(b"\0")
        self.assertNotIn(b"manager/config.json", files)
        example = ROOT / "manager" / "config.example.json"
        self.assertIsInstance(json.loads(example.read_text(encoding="utf-8")), dict)
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            with patch.dict(os.environ, {"PATH": directory}):
                self.assertIsInstance(Config.load(example), Config)


class CompatibilityTableTests(unittest.TestCase):
    def test_jcode_canaries_are_reported_as_tested(self):
        from agent_harness.compat import compatibility_report
        from agent_harness.config import Config
        roles = {role: {"runtime": "jcode", "fallback": None} for role in ("manager", "worker", "reviewer")}
        with patch("agent_harness.compat.installed_version", return_value="0.99.1"):
            report = compatibility_report(Config(), roles)
        for role in ("manager", "worker"):
            self.assertEqual(report[role]["tier"], "tested")
            self.assertTrue(report[role]["version_tested"])
            self.assertNotIn("warning", report[role])

    def test_readme_table_matches_runtime_table(self):
        from agent_harness.compat import COMPATIBILITY
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        table = text.split("<!-- compatibility table -->")[1]
        rows = [line for line in table.splitlines() if line.startswith("| ")][2:]
        documented = {}
        for row in rows:
            runtime, role, tier, versions = [cell.strip() for cell in row.strip("|").split("|")]
            documented[(runtime, role)] = (tier, tuple(versions.split(", ")) if versions != "—" else ())
        self.assertEqual(documented, COMPATIBILITY)


class LicenceDeclarationTests(unittest.TestCase):
    def test_pyproject_declares_apache_2_and_licence_files_exist(self):
        pyproject = tomllib.loads(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(
            pyproject.get("license"), "Apache-2.0",
            "pyproject.toml must declare license = Apache-2.0")
        self.assertIn(
            "LICENSE", pyproject.get("license-files", []),
            "pyproject.toml must list LICENSE in license-files")
        licence = ROOT / "LICENSE"
        notice = ROOT / "NOTICE"
        self.assertTrue(licence.is_file(), "LICENSE is missing")
        self.assertTrue(notice.is_file(), "NOTICE is missing")
        if licence.is_file():
            self.assertIn(
                "Apache License", licence.read_text(encoding="utf-8")[:2000],
                "LICENSE must carry the full Apache-2.0 text")
        if notice.is_file():
            self.assertIn(
                "Copyright 2026 the agent-manager authors",
                notice.read_text(encoding="utf-8"),
                "NOTICE must carry the project copyright line")


class CIWorkflowTests(unittest.TestCase):
    def test_workflow_file_contains_the_documented_suite_command(self):
        workflow = ROOT / ".github" / "workflows" / "test.yml"
        self.assertTrue(workflow.is_file(), ".github/workflows/test.yml is missing")
        text = workflow.read_text(encoding="utf-8")
        for needle in SUITE_NEEDLES:
            self.assertIn(needle, text, f"workflow must contain {needle!r}")
        self.assertNotIn(
            "secrets.", text, "CI must use no secrets")


if __name__ == "__main__":
    unittest.main()
