"""Plugin configuration, availability and lazy access to existing modules."""
import importlib
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Descriptor:
    name: str
    kind: str
    runtimes: tuple
    module: str

    def installed(self, settings, cfg):
        return installed(self.name, settings, cfg)


_ALL = ("pi", "jcode", "codex", "claude")
REGISTRY = {entry.name: entry for entry in (
    Descriptor("superpowers", "harness", _ALL, "plugins.superpowers"),
    Descriptor("ponytail", "harness", _ALL, "plugins.ponytail"),
    Descriptor("ecc", "harness", _ALL, "plugins.ecc"),
    Descriptor("pi_memory", "harness", ("pi",), "plugins.pi_memory"),
    Descriptor("graphify", "harness", ("pi",), "plugins.graphify"),
    Descriptor("ocr", "harness", ("ocr",), "plugins.ocr"),
    Descriptor("rtk", "harness", ("pi",), "plugins.rtk"),
    Descriptor("claude_mem", "host", ("claude",), "manager_profile"),
    Descriptor("context_mode", "host", ("claude", "codex"), "manager_profile"),
)}

_OCR_KEYS = ("bin", "provider", "model", "effort", "timeout_minutes", "token_budget", "rule_file", "tools_file")
MEMORY_FILES = ("extensions/pi-memory/index.ts", "bin/memory", "extensions/pi-memory/tools.json",
                "lib/memlib.py", "lib/schema.sql", "prompts/inject.jinja2")


def check_plugins(section, project=False):
    if not isinstance(section, dict):
        raise ValueError("plugins must be an object")
    for name, values in section.items():
        if name not in REGISTRY or not isinstance(values, dict):
            raise ValueError(f"Invalid plugin {name!r}")
        allowed = {"enabled"}
        if not project:
            if name in ("superpowers", "ponytail", "ecc", "pi_memory"):
                allowed.add("source")
            elif name == "graphify":
                allowed.update(("python", "query_budget_tokens", "query_max_bytes",
                                "build_timeout_seconds", "query_timeout_seconds"))
            elif name == "ocr":
                allowed.update(_OCR_KEYS)
        if set(values) - allowed:
            raise ValueError(f"Invalid settings for plugin {name}: {sorted(set(values) - allowed)}")
        if "enabled" in values and type(values["enabled"]) is not bool:
            raise ValueError(f"plugins.{name}.enabled must be a boolean")
        if "source" in values and (not isinstance(values["source"], str)
                                   or not Path(values["source"]).expanduser().is_absolute()):
            raise ValueError(f"plugins.{name}.source must be an absolute path")
    return section


def resolve_plugins(cfg, project_root=None):
    from ..config import legacy_ocr_configured, load_project_config, project_config_path
    integrated = cfg.integration_mode == "superpowers"
    result = {name: {"enabled": integrated} for name in ("superpowers", "ponytail", "ecc", "pi_memory")}
    for name in result:
        source = cfg.integration_sources.get(name)
        if source:
            result[name]["source"] = source
    result["graphify"] = {"enabled": False, **(cfg.graphify or {})}
    project = load_project_config(project_config_path(project_root)) if project_root else {}
    reviewer = (project.get("roles", {}).get("reviewer", {}).get("runtime") or
                (getattr(cfg, "roles", None) or {}).get("reviewer", {}).get("runtime"))
    result["ocr"] = {"enabled": reviewer == "ocr" or (reviewer is None and legacy_ocr_configured(cfg)),
                     **{key: getattr(cfg, "ocr_" + key) for key in _OCR_KEYS}}
    result["rtk"] = {"enabled": True}
    result["claude_mem"] = {"enabled": True}
    result["context_mode"] = {"enabled": True}
    global_plugins = check_plugins(getattr(cfg, "plugins", None) or {})
    project_plugins = project.get("plugins", {})
    for layer in (global_plugins, project_plugins):
        for name, values in layer.items():
            result[name].update(values)
    return result


def plugin(name, cfg, project_root=None):
    if name not in REGISTRY:
        raise ValueError(f"Unknown plugin: {name}")
    if not resolve_plugins(cfg, project_root)[name]["enabled"]:
        return None
    return importlib.import_module("agent_harness." + REGISTRY[name].module)


def installed(name, settings, cfg):
    if name in ("superpowers", "ponytail", "ecc", "pi_memory"):
        value = settings.get("source")
        if not value or not Path(value).expanduser().is_dir():
            return False
        root = Path(value).expanduser()
        if name == "pi_memory":
            return bool(cfg.memory_dir and Path(cfg.memory_dir).expanduser().is_dir()
                        and all((root / part).is_file() for part in MEMORY_FILES))
        required = {"superpowers": "skills/using-superpowers/SKILL.md",
                    "ponytail": "skills/ponytail/SKILL.md", "ecc": "skills"}[name]
        return (root / required).exists()
    if name == "ocr":
        return bool(shutil.which(settings.get("bin", "ocr")))
    if name == "rtk":
        return bool(shutil.which("rtk"))
    if name == "graphify":
        if settings.get("enabled") is False:
            return False
        from ..graph_bridge import _backend
        from ..config import Config
        from ..graph_config import parse_graphify
        adapter = _backend(Config(graphify={"enabled": True, **settings})).adapter
        try:
            return bool(adapter.GraphifyAdapter(parse_graphify(settings).python).version())
        except (adapter.GraphifyError, OSError):
            return False
    from .. import manager_profile
    for host in ("claude", "codex"):
        root = manager_profile._config_root(host)
        host_settings = manager_profile._read_json(root / "settings.json")
        if name == "context_mode":
            entries, _ = manager_profile._context_mode_plugin_entries(host, root, host_settings)
        else:
            entries, _ = manager_profile._claude_mem_plugin_entries(host, root, host_settings, Path.cwd())
        if any(entries.values()):
            return True
    return False
