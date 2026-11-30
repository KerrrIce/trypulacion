"""Interpreters for the real Graphify tests (version-parametrized suites).

The real Graphify tests — real builds, real queries, real CLI round trips and
the real Pi loader probe — run once per interpreter named by the
``GRAPHIFY_TEST_PYTHONS`` environment variable: ``os.pathsep``-separated
absolute interpreter paths, for example::

    GRAPHIFY_TEST_PYTHONS="$HOME/.local/share/uv/tools/graphifyy/bin/python:$PWD/.test-tmp/graphify-0.9.92/bin/python"

With the variable unset, only the adapter's configured default interpreter
(:data:`agent_harness.graph_adapter.DEFAULT_GRAPHIFY_PYTHON`) is tested.
Entries that do not exist are skipped with the reason recorded in
:data:`SKIPPED_PYTHONS`, so a stale throwaway environment never fails the
suite. Every interpreter that is used must report a ``graphifyy`` version in
:data:`agent_harness.graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS`; the guard
test mixed into each generated class (:class:`VersionedGraphifyTests`) fails
if it does not, and the class name carries the version so test output stays
attributable to a version.
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

from agent_harness import graph_adapter
from agent_harness.graph_adapter import SUPPORTED_GRAPHIFY_VERSIONS, GraphifyAdapter

__all__ = [
    "SKIPPED_PYTHONS",
    "VersionedGraphifyTests",
    "graphify_pythons",
    "interpreter_version",
    "versioned_test_classes",
]

#: Entries from ``GRAPHIFY_TEST_PYTHONS`` that were skipped, as
#: ``(path, reason)`` pairs — recorded, never silently dropped.
SKIPPED_PYTHONS: list[tuple[str, str]] = []

_VERSION_CACHE: dict[str, str | None] = {}
_ANNOUNCED = False

# The adapter's own version probe command, so the version the parametrized
# tests assert is exactly what GraphifyAdapter.version() reports.
_VERSION_PROBE = "from importlib.metadata import version; print(version('graphifyy'))"


def interpreter_version(python: str) -> str | None:
    """The graphifyy distribution version installed in ``python``, or ``None``."""
    python = str(python)
    if python not in _VERSION_CACHE:
        try:
            proc = subprocess.run(
                [python, "-c", _VERSION_PROBE],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            _VERSION_CACHE[python] = None
        else:
            found = proc.stdout.strip() if proc.returncode == 0 else ""
            _VERSION_CACHE[python] = found or None
    return _VERSION_CACHE[python]


def graphify_pythons() -> list[str]:
    """Absolute interpreter paths to run the real Graphify tests against.

    ``GRAPHIFY_TEST_PYTHONS`` (``os.pathsep``-separated absolute paths) when
    set and non-empty; otherwise ``[graph_adapter.DEFAULT_GRAPHIFY_PYTHON]``.
    Entries that do not exist are dropped and recorded in
    :data:`SKIPPED_PYTHONS` (and announced once on stderr). Duplicate entries
    are tested once.
    """
    global _ANNOUNCED
    raw = os.environ.get("GRAPHIFY_TEST_PYTHONS", "")
    entries = [entry.strip() for entry in raw.split(os.pathsep) if entry.strip()]
    if not entries:
        entries = [graph_adapter.DEFAULT_GRAPHIFY_PYTHON]
    pythons: list[str] = []
    for entry in entries:
        entry = os.path.expanduser(entry)
        if entry in pythons:
            SKIPPED_PYTHONS.append((entry, "duplicate entry"))
            continue
        if Path(entry).is_file():
            pythons.append(entry)
        else:
            SKIPPED_PYTHONS.append((entry, "interpreter not found"))
    if SKIPPED_PYTHONS and not _ANNOUNCED:
        _ANNOUNCED = True
        for path, reason in SKIPPED_PYTHONS:
            print(f"graphify_versions: skipping {path}: {reason}", file=sys.stderr)
    return pythons


class VersionedGraphifyTests:
    """Guard mixed into every generated real-Graphify test class.

    Each generated class is named after the graphifyy version its interpreter
    reported at parametrization time; this test re-probes the interpreter and
    fails if that version is not a tested adapter target
    (:data:`SUPPORTED_GRAPHIFY_VERSIONS`). Mixins only — never discovered on
    its own, because it does not subclass ``unittest.TestCase``.
    """

    GRAPHIFY_PYTHON: str | None = None
    GRAPHIFY_VERSION: str | None = None

    def test_interpreter_reports_a_supported_graphify_version(self):
        version = GraphifyAdapter(python=self.GRAPHIFY_PYTHON).version()
        self.assertEqual(
            version,
            self.GRAPHIFY_VERSION,
            "the interpreter no longer reports the version it was parametrized with",
        )
        self.assertIn(
            version,
            SUPPORTED_GRAPHIFY_VERSIONS,
            f"graphifyy {version} is not a tested adapter version "
            f"(supported: {', '.join(SUPPORTED_GRAPHIFY_VERSIONS)})",
        )


def _class_suffix(python: str, version: str | None) -> str:
    if version is not None:
        return version.replace(".", "_")
    # An existing interpreter without a usable graphifyy distribution: fall
    # back to its directory name (e.g. the throwaway venv "graphify-0.9.93").
    return Path(python).resolve().parent.parent.name.replace(".", "_").replace("-", "_")


def versioned_test_classes(base_name, mixin, fixture=unittest.TestCase) -> dict:
    """One ``{name: class}`` entry per interpreter from :func:`graphify_pythons`.

    Each generated class combines the test ``mixin`` (which must NOT subclass
    ``unittest.TestCase`` itself, so the mixin is never discovered alone), the
    :class:`VersionedGraphifyTests` guard and the TestCase ``fixture``, and
    carries ``GRAPHIFY_PYTHON``/``GRAPHIFY_VERSION`` class attributes. The
    class name ends in the graphifyy version, keeping every result and failure
    in the test output attributable to a version. An interpreter that exists
    but reports no usable graphifyy distribution yields a skipped class, and
    when no interpreter is available at all a single skipped class keeps the
    suite visible instead of silently running nothing.
    """
    classes: dict[str, type] = {}
    used: set[str] = set()
    for python in graphify_pythons():
        version = interpreter_version(python)
        reason = None
        if version is None:
            reason = f"no graphifyy distribution importable in {python}"
        suffix = _class_suffix(python, version)
        while f"{base_name}_{suffix}" in used:
            suffix += "_2"
        name = f"{base_name}_{suffix}"
        used.add(name)
        namespace = {
            "GRAPHIFY_PYTHON": python,
            "GRAPHIFY_VERSION": version,
            "__module__": mixin.__module__,
        }
        cls = type(name, (mixin, VersionedGraphifyTests, fixture), namespace)
        classes[name] = unittest.skip(reason)(cls) if reason is not None else cls
    if not classes:
        missing = "; ".join(f"{path}: {why}" for path, why in SKIPPED_PYTHONS)
        reason = f"no Graphify interpreter to test against ({missing})"
        name = f"{base_name}_skipped"
        namespace = {
            "GRAPHIFY_PYTHON": None,
            "GRAPHIFY_VERSION": None,
            "__module__": mixin.__module__,
        }
        classes[name] = unittest.skip(reason)(
            type(name, (mixin, VersionedGraphifyTests, fixture), namespace)
        )
    return classes
