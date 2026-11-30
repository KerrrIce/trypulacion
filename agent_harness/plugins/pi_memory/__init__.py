"""pi-memory, the Pi-only memory plugin.

The per-plugin half of the integration bundle writer
(``agent_harness.integrations.Integrations``): the files a complete
pi-memory source carries, how the configured source is resolved, the
memory tools a Pi worker call attaches when the plugin is active, the
memory store's separation and grant rules, and the pinned ``pi-memory/``
parts — the extension, CLI, lib and prompts plus the executable
``memory-cli`` wrapper — for worker and maintenance bundles alike. The
generic writer (the safe collect, the content-addressed bundle, the
manifest) stays in core and reaches this module only through
``plugins.plugin('pi_memory', cfg, project_root)``.

``resources/pi_memory_guard.ts`` is the lifecycle/readiness adapter
template a mandatory-memory Pi call loads beside the memory extension.
"""
import sys
from pathlib import Path

from .. import MEMORY_FILES
from ...config import MEMORY_TOOLS, MCP_TOOLS
from ...integrations import IntegrationError, REVIEW_ROLES

#: The files a complete pi-memory source carries. The registry's
#: install-detection list (``plugins.MEMORY_FILES``) stays in core because
#: ``doctor`` and ``plugins list`` detect installation without importing any
#: plugin package; the bundle constant names the same set for the writer.
PI_MEMORY_BUNDLE_FILES = MEMORY_FILES

#: The extension leaf a Pi worker loads by explicit ``-e`` path.
EXTENSION = "extensions/pi-memory/index.ts"


def source_root(settings, cfg):
    """The Pi-only pi-memory source, with the refusal messages the unified
    roots() check always produced."""
    value = (settings or {}).get("source") or cfg.integration_sources.get("pi_memory")
    if not value or not Path(value).expanduser().is_absolute():
        raise IntegrationError("Missing configured integration source: pi_memory")
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise IntegrationError(f"Missing integration source directory: {path}")
    return path


def source_complete(root):
    """Whether the resolved source carries every file the bundle pins."""
    return all((Path(root) / part).is_file() for part in PI_MEMORY_BUNDLE_FILES)


def memory_cli():
    """The executable ``memory-cli`` wrapper bytes every bundle writes beside
    the pinned pi-memory tree (one construction, worker and maintenance)."""
    return (f"#!{sys.executable}\nimport runpy\nfrom pathlib import Path\n"
            "runpy.run_path(str(Path(__file__).parent / 'pi-memory/bin/memory'), run_name='__main__')\n").encode()


def check_store(memory_dir, repository, controller_runtime, grants):
    """The separation and grant checks a Pi worker's memory store passes
    (the same refusals the unified writer always produced)."""
    for protected in (Path(repository).resolve(), Path(controller_runtime)):
        if memory_dir and (memory_dir == protected or memory_dir in protected.parents
                           or protected in memory_dir.parents):
            raise IntegrationError("Memory store must be separate from the repository and controller runtime")
    if not memory_dir or not any(memory_dir == Path(p).resolve() or Path(p).resolve() in memory_dir.parents
                                 for p in grants):
        raise IntegrationError("Required memory store needs an explicit writable memory directory grant")


def attach_tools(effective, role, has_skills):
    """Attach the memory tools a Pi worker with memory carries (and, outside
    the review roles, mcp and read: skills never add tools on the runtimes
    without the memory extension)."""
    for name in MEMORY_TOOLS:
        if name not in effective:
            effective.append(name)
    if role not in REVIEW_ROLES:
        effective.extend(name for name in MCP_TOOLS if name not in effective)
    if has_skills and "read" not in effective:
        effective.append("read")


def bundle_parts(root, collect):
    """The pinned ``pi-memory/`` tree and ``memory-cli`` for a Pi worker
    bundle, collected through the generic writer's collect."""
    files = {}
    for part in ("extensions", "bin", "lib", "prompts"):
        source = Path(root) / part
        if source.exists():
            collect(source, Path("pi-memory") / part, Path(root), files)
    for required in ("pi-memory/extensions/pi-memory/index.ts", "pi-memory/bin/memory",
                     "pi-memory/extensions/pi-memory/tools.json", "pi-memory/lib/memlib.py",
                     "pi-memory/lib/schema.sql", "pi-memory/prompts/inject.jinja2"):
        if required not in files:
            raise IntegrationError(f"Missing required pi-memory resource: {required}")
    files["memory-cli"] = (memory_cli(), True)
    return files


def native_extension(root):
    """The extension leaf path a Pi worker loads by explicit ``-e``."""
    return str(Path(root) / EXTENSION)


def worker_environment(memory_dir, bundle):
    """The PI_MEMORY_* variables a Pi worker with memory launches with."""
    return {"PI_MEMORY_CLI": str(Path(bundle) / "memory-cli"), "PI_MEMORY_DIR": str(memory_dir),
            "PI_MEMORY_DB": str(Path(memory_dir) / "memory.db")}


def maintenance_parts(root, collect):
    """The pinned ``pi-memory/`` files and ``memory-cli`` for the maintenance
    bundle — exactly the files the maintenance session loads — or None when
    the source is incomplete (the session runs without the plugin)."""
    if not all((Path(root) / name).is_file() for name in PI_MEMORY_BUNDLE_FILES):
        return None
    files = {}
    for name in PI_MEMORY_BUNDLE_FILES:
        collect(Path(root) / name, Path("pi-memory") / name, Path(root), files)
    files["memory-cli"] = (memory_cli(), True)
    return files
