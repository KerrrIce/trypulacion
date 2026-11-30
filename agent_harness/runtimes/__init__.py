"""The runtime adapter registry (item 8a): ``get(name)`` returns the one
adapter for an agent CLI, so core code never branches on a runtime name.

Stage 8a-1 registered the Pi and jcode worker adapters; stage 8a-2 adds the
Claude and Codex manager adapters; both also support the worker role.
Adapters are stateless singletons. The registry also answers which runtimes
may serve as a worker (:func:`worker`): pi, jcode, codex and claude.
"""
from . import base
from .base import Runtime, UnknownRuntime
from .claude import ClaudeRuntime
from .codex import CodexRuntime
from .jcode import JcodeRuntime
from .pi import PiRuntime

__all__ = ["base", "get", "names", "register", "worker", "worker_names",
           "Runtime", "UnknownRuntime"]

_ADAPTERS = {adapter.name: adapter for adapter in
             (PiRuntime(), JcodeRuntime(), ClaudeRuntime(), CodexRuntime())}


def get(name):
    """The adapter registered under `name`. An unknown name raises
    :class:`UnknownRuntime` naming the known runtimes."""
    try:
        return _ADAPTERS[name]
    except (KeyError, TypeError):
        raise UnknownRuntime(
            f"unknown worker runtime {name!r}; the registered runtimes are: "
            + ", ".join(_ADAPTERS)) from None


def names():
    """The registered runtime names, in registration order."""
    return tuple(_ADAPTERS)


def worker_names():
    """The registered runtimes that can serve as a worker (their ``roles``
    include "worker"), in registration order."""
    return tuple(name for name, adapter in _ADAPTERS.items() if "worker" in adapter.roles)


def worker(name):
    """The adapter for one worker runtime. A registered runtime that cannot
    serve as a worker raises :class:`UnknownRuntime`
    naming the worker runtimes, exactly as an unregistered name does."""
    adapter = get(name)
    if "worker" not in adapter.roles:
        raise UnknownRuntime(
            f"{name!r} cannot serve as a worker runtime; the worker runtimes are: "
            + ", ".join(worker_names())) from None
    return adapter


def register(adapter):
    """Add an adapter to the registry (used by later stages; 8a-1 has the
    two worker runtimes only)."""
    _ADAPTERS[adapter.name] = adapter
