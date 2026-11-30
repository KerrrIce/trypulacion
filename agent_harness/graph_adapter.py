"""Compatibility alias for the Graphify plugin."""
import sys
from .plugins.graphify import adapter as _impl
sys.modules[__name__] = _impl
