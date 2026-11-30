"""Compatibility alias for the Graphify plugin."""
import sys
from .plugins.graphify import graph as _impl
sys.modules[__name__] = _impl
