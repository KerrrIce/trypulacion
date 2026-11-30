"""Compatibility alias for the Graphify plugin."""
import sys
from .plugins.graphify import query as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())
sys.modules[__name__] = _impl
