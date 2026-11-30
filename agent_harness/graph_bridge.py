"""Lazy access to graph operations used by the controller."""
import sys
from .plugins import plugin


def _backend(cfg, project_root=None):
    return plugin("graphify", cfg, project_root)


def ensure(cfg, project_root=None):
    """Load the graphify plugin through the lookup for the calls below.

    The one explicit load point (6b OCR review carry-over, confirmed by the
    6d review): no core call site loads graphify any other way — not a
    discarded ``plugin(...)`` call, and not a ``plugin(...) is None`` guard
    kept for the import side effect the sys.modules proxies need. Returns
    the plugin module, or None when graphify is disabled — the caller
    handles None and only then uses this bridge's proxies, which resolve
    through the module this call loaded."""
    return _backend(cfg, project_root)


def _loaded_backend():
    backend = sys.modules.get("agent_harness.plugins.graphify")
    if backend is None:
        raise RuntimeError("Graphify has not been enabled for this operation")
    return backend


class _Graph:
    def __getattr__(self, name):
        return getattr(_loaded_backend().graph, name)


graph = _Graph()


def GraphStore(*args, **kwargs):
    return graph.GraphStore(*args, **kwargs)


def check_artifact(*args, **kwargs):
    return graph.check_artifact(*args, **kwargs)


def read_stage_bindings(*args, **kwargs):
    return graph.read_stage_bindings(*args, **kwargs)


def export_content_manifest(*args, **kwargs):
    return graph.export_content_manifest(*args, **kwargs)


def stage_export_dir(*args, **kwargs):
    return graph.stage_export_dir(*args, **kwargs)


def staging_area(*args, **kwargs):
    return graph.staging_area(*args, **kwargs)


def write_stage_binding(*args, **kwargs):
    return graph.write_stage_binding(*args, **kwargs)


def graph_known_bindings(*args, **kwargs):
    return _loaded_backend().helper.graph_known_bindings(*args, **kwargs)


def graph_known_artifacts(*args, **kwargs):
    return _loaded_backend().helper.graph_known_artifacts(*args, **kwargs)


def graph_retention_references(*args, **kwargs):
    return _loaded_backend().helper.graph_retention_references(*args, **kwargs)
