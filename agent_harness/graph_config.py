"""Graphify profile validation, available without the optional plugin."""
from dataclasses import dataclass
from pathlib import Path

DEFAULT_GRAPHIFY_PYTHON = "~/.local/share/uv/tools/graphifyy/bin/python"
DEFAULT_BUILD_TIMEOUT = 120.0
DEFAULT_QUERY_TIMEOUT = 10.0
#: The one source of the query defaults (6b OCR review carry-over: the
#: literals were written twice here and again in the plugin's adapter).
DEFAULT_QUERY_BUDGET_TOKENS = 1500
DEFAULT_QUERY_MAX_BYTES = 12288

#: Controller caps for optional profile configuration.
MIN_QUERY_BUDGET_TOKENS, MAX_QUERY_BUDGET_TOKENS = 128, 32_000
MIN_QUERY_MAX_BYTES, MAX_QUERY_MAX_BYTES = 1024, 262_144
MIN_BUILD_TIMEOUT, MAX_BUILD_TIMEOUT = 1.0, 3600.0
MIN_QUERY_TIMEOUT, MAX_QUERY_TIMEOUT = 1.0, 600.0

SETTING_KEYS = {
    "enabled", "python", "query_budget_tokens",
    "query_max_bytes", "build_timeout_seconds", "query_timeout_seconds",
}


class GraphConfigError(ValueError):
    """Malformed optional graphify profile configuration."""


@dataclass(frozen=True)
class GraphifySettings:
    """Strict optional ``graphify`` profile section (omitted means disabled).

    The tested graphifyy version allowlist is implementation state
    (:data:`graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS`), never profile
    configuration: an interpreter path is operator configuration, but
    widening tested API compatibility requires code and tests.
    """

    enabled: bool = False
    python: str = DEFAULT_GRAPHIFY_PYTHON
    query_budget_tokens: int = DEFAULT_QUERY_BUDGET_TOKENS
    query_max_bytes: int = DEFAULT_QUERY_MAX_BYTES
    build_timeout_seconds: float = DEFAULT_BUILD_TIMEOUT
    query_timeout_seconds: float = DEFAULT_QUERY_TIMEOUT


def _cap(section, name, value, low, high, *, integral=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GraphConfigError(f"{section}.{name} must be a number")
    if integral and not isinstance(value, int):
        raise GraphConfigError(f"{section}.{name} must be a whole number")
    if not low <= value <= high:
        raise GraphConfigError(
            f"{section}.{name} must be between {low} and {high}"
        )
    return value


def parse_graphify(section, *, name="graphify") -> GraphifySettings:
    """Parse the optional ``graphify`` profile section.

    ``None`` (section omitted) and ``{"enabled": false}`` both yield disabled
    settings. Anything present must be well formed: unknown keys, non-boolean
    flags, relative interpreter paths and caps outside the controller ranges
    are configuration errors, never silently ignored defaults.
    """
    if section is None:
        return GraphifySettings(enabled=False)
    if not isinstance(section, dict):
        raise GraphConfigError(f"{name} must be an object when present")
    unknown = sorted(set(section) - SETTING_KEYS)
    if unknown:
        raise GraphConfigError(f"unknown {name} keys: {', '.join(unknown)}")
    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise GraphConfigError(f"{name}.enabled must be true or false")
    python = section.get("python", DEFAULT_GRAPHIFY_PYTHON)
    if not isinstance(python, str) or not python.strip():
        raise GraphConfigError(f"{name}.python must be a path string")
    if not Path(python).expanduser().is_absolute():
        raise GraphConfigError(
            f"{name}.python must be an absolute operator-configured interpreter path"
        )
    return GraphifySettings(
        enabled=enabled,
        python=python,
        query_budget_tokens=_cap(
            name, "query_budget_tokens",
            section.get("query_budget_tokens", DEFAULT_QUERY_BUDGET_TOKENS),
            MIN_QUERY_BUDGET_TOKENS, MAX_QUERY_BUDGET_TOKENS, integral=True,
        ),
        query_max_bytes=_cap(
            name, "query_max_bytes",
            section.get("query_max_bytes", DEFAULT_QUERY_MAX_BYTES),
            MIN_QUERY_MAX_BYTES, MAX_QUERY_MAX_BYTES, integral=True,
        ),
        build_timeout_seconds=_cap(
            name, "build_timeout_seconds",
            section.get("build_timeout_seconds", DEFAULT_BUILD_TIMEOUT),
            MIN_BUILD_TIMEOUT, MAX_BUILD_TIMEOUT,
        ),
        query_timeout_seconds=_cap(
            name, "query_timeout_seconds",
            section.get("query_timeout_seconds", DEFAULT_QUERY_TIMEOUT),
            MIN_QUERY_TIMEOUT, MAX_QUERY_TIMEOUT,
        ),
    )


