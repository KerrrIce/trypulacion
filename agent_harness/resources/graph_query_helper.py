#!/usr/bin/env python3
"""Fixed helper entry point for bounded graph queries (stage 3).

Headless managers run this script by absolute path to query a controller-
published graph through a binding file:

    <python> /abs/path/graph_query_helper.py --binding FILE --question TEXT

It accepts nothing but a binding file and query arguments. There is no way to
name a graph path, an interpreter or a build option through it: unknown
options are refused by the shared parser. The Graphify interpreter comes from
the binding, so pass only controller-written bindings from the protected
runtime (the headless payload and the Pi tool do); `trypulacion graph query`
uses the profile's interpreter instead.

The script works from any working directory and without an installed
``agent_harness`` package: it computes its search roots from its own resolved
location, never from the current directory. A ``lib`` directory beside the
script (a pinned stage-4 copy of the modules) is preferred; otherwise the
directory that contains ``agent_harness`` (two levels up from this file) is
used. It then runs the same read-only CLI as ``python3 -m
agent_harness.graph_query`` and prints exactly one JSON document.
"""

from __future__ import annotations

import sys
from pathlib import Path

__all__ = ["package_roots", "run"]


def package_roots(script: Path) -> list[Path]:
    """Search roots for the query modules, most specific first.

    ``resources/lib`` beside this script wins when present; the checkout root
    that contains ``agent_harness`` (``.../agent_harness/resources`` three
    levels down) is the stage-3 default.
    """
    here = Path(script).resolve()
    roots = []
    pinned = here.parent / "lib"
    if pinned.is_dir():
        roots.append(pinned)
    roots.append(here.parent.parent.parent)
    return roots


def run(argv=None) -> int:
    """Insert the computed package roots, then run the shared query CLI."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    for root in package_roots(__file__):
        entry = str(root)
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        from agent_harness.graph_query import main
    except ImportError:  # a pinned flat copy under resources/lib
        from graph_query import main
    return main(arguments)


if __name__ == "__main__":
    raise SystemExit(run())
