"""The manager allocates and examines; workers implement and verify.

This package module is the first thing every entry point and test module
imports, so it owns the interpreter floor check (README.md, pyproject.toml):
an interpreter below the floor sees one clear SystemExit message here instead
of a wall of unrelated import and annotation errors. The code below must stay
parseable by the very interpreters it refuses, so it uses no post-3.9 syntax.
"""

import sys

#: The interpreter floor shared by README.md and pyproject.toml (>= 3.12).
REQUIRED_PYTHON = (3, 12)


def ensure_python_version(version_info):
    """Raise SystemExit naming both versions unless version_info meets the floor.

    Takes any ``sys.version_info``-shaped sequence so tests can feed fake
    tuples; never asserts against the running interpreter.
    """
    if tuple(version_info[:2]) < REQUIRED_PYTHON:
        found = ".".join(str(part) for part in list(version_info)[:3])
        required = ".".join(str(part) for part in REQUIRED_PYTHON)
        raise SystemExit(
            "trypulacion needs Python %s or newer; this interpreter is "
            "Python %s. Run it with the qualified python3.14 as documented "
            "in the Tests section of README.md." % (required, found))


if sys.version_info < REQUIRED_PYTHON:
    ensure_python_version(sys.version_info)
