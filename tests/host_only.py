"""One shared gate for tests that can only run on the outer host (AM-010).

Real nested ``sandbox-exec`` profiles and ``ps`` process inspection are denied
inside the controller's own Seatbelt sandbox, so tests that need them can
never pass inside a worker call, a reviewer or a headless supervisor: they
would either fail opaquely or — worse — be reported as if they had run.
``skip_unless_outer_host`` skips them with a reason that always starts with
the fixed marker :data:`MARKER`, so every such skip is distinguishable from a
pass and from ordinary platform or missing-tool prerequisite skips.

Reporting rule (part of the worker report contract): every OUTER-HOST-ONLY
skip is a check that did NOT run. A worker lists it under ``checks`` as
``passed: false`` with the evidence string :data:`NOT_RUN_EVIDENCE`; it never
reports such a skip as a pass. The manager verifies these tests by running
the suite on the outer host, outside any sandbox — a headless supervisor is
sandboxed too and can never verify them itself.

This module is a plain sibling of the test modules (like
``graphify_versions``), imported however the suite is invoked — unittest
discover or direct module execution — and defines no tests itself.
"""
import functools
import os
import platform
import subprocess
import unittest
from pathlib import Path

#: Every skip reason produced by this helper starts with this fixed marker.
MARKER = "OUTER-HOST-ONLY:"

#: The evidence the report contract requires for such a skip; a skip is never
#: a pass.
NOT_RUN_EVIDENCE = "not run: needs outer host"

#: Where nested Seatbelt profiles are applied at all.
SANDBOX_EXEC = "/usr/bin/sandbox-exec"

#: The trivial profile used to detect a shell that is already sandboxed:
#: ``sandbox_init`` itself is denied inside a restrictive outer profile, so
#: even ``(allow default)`` fails to apply there (AM-010).
PROBE_PROFILE = "(version 1)(allow default)"

PROBE_TIMEOUT = 15


def outer_host_reason(reason):
    """A skip reason that always starts with the fixed marker."""
    return f"{MARKER} {reason}"


@functools.lru_cache(maxsize=1)
def seatbelt_state():
    """``(usable, reason)`` for applying a real nested Seatbelt profile here.

    Unusable means ``sandbox-exec`` is missing, the platform has no Seatbelt,
    or the binary cannot apply even a trivial profile — the nested-sandbox
    case inside a worker or supervisor. The result is probed once per process.
    """
    if platform.system() != "Darwin":
        return False, f"Seatbelt is unsupported on {platform.system()}"
    if not Path(SANDBOX_EXEC).is_file():
        return False, f"{SANDBOX_EXEC} is missing on this host"
    try:
        probe = subprocess.run([SANDBOX_EXEC, "-p", PROBE_PROFILE, "/usr/bin/true"],
                               capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"sandbox-exec cannot run here: {exc}"
    if probe.returncode != 0:
        detail = ("sandbox-exec cannot apply a profile inside this sandbox "
                  "(nested Seatbelt); run the suite on the outer host")
        line = probe.stderr.strip().splitlines()[-1].strip() if probe.stderr.strip() else ""
        return False, f"{detail}: {line}" if line else detail
    return True, ""


@functools.lru_cache(maxsize=1)
def ps_state():
    """``(usable, reason)`` for ``ps`` process inspection here.

    ``ps`` is blocked inside the controller sandbox (the detached runner and
    the worker monitor need it to identify their own processes).
    """
    try:
        probe = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "command="],
                               capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except PermissionError:
        return False, "ps is blocked inside this controller sandbox; run the suite on the outer host"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"ps cannot run here: {exc}"
    if probe.returncode != 0:
        return False, f"ps cannot inspect processes here: {probe.stderr.strip()}"
    return True, ""


def _skip(test, message):
    """Skip ``test``: through its bound ``skipTest`` when it is a TestCase
    instance, otherwise by raising ``unittest.SkipTest`` (a class-level
    ``setUpClass``, for example)."""
    skip = getattr(test, "skipTest", None)
    if skip is not None and getattr(skip, "__self__", None) is not None:
        skip(message)  # raises the test case's skip exception
    raise unittest.SkipTest(message)


def skip_unless_outer_host(test, needs_ps=False, why=None):
    """Skip ``test`` unless this process runs on the outer host.

    ``test`` is a ``unittest.TestCase`` (its ``skipTest`` is used) or anything
    else — typically a class in ``setUpClass`` — for which
    ``unittest.SkipTest`` is raised directly. The test needs a real nested
    ``sandbox-exec`` profile, and ``ps`` too when ``needs_ps`` is true; pass
    ``why`` to name what the test does with it. Every skip reason starts with
    ``OUTER-HOST-ONLY:`` so it is always distinguishable from a pass.
    """
    usable, reason = seatbelt_state()
    if usable and needs_ps:
        usable, reason = ps_state()
    if not usable:
        detail = f"{reason} ({why})" if why else reason
        _skip(test, outer_host_reason(detail))
