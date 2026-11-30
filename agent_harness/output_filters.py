#!/usr/bin/env python3
"""Compatibility alias for the RTK plugin.

Also stays runnable as the old CLI script (``python3 agent_harness/
output_filters.py filter|probe``): the tests and the manager profile's
guidance name this path, so a script execution loads the plugin by its
absolute name instead of the package-relative import.
"""
import sys

if __package__ in (None, ""):  # executed as a script, not imported
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    from agent_harness.plugins.rtk import output_filters as _impl
else:
    from .plugins.rtk import output_filters as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())
sys.modules[__name__] = _impl
