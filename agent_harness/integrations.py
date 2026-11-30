"""Project availability, admitted expertise, and immutable resources for a task.

This module never provisions projects, grants permissions, or enables global plugins.

Two worker runtimes share this flow. The default `pi` runtime keeps its exact
bundle bytes, ids, native extension flags, memory grants, tools and contracts.
The optional `jcode` runtime (plan Part B, stage B4) reuses the same admission,
`_collect` pinning and verification, but bundles only the selected skills plus
a deterministic prompt overlay, needs no pi-memory source, grant or tools, and
refuses the Pi-only memory/mcp/graph selections up front.

Item 6c: this is the GENERIC bundle writer — the admission flow, the safe
`_collect`, the content-addressed bundle and the manifest — for every enabled
plugin. The per-plugin knowledge (source layout, skill and file lists,
plugin-specific checks) lives in `agent_harness/plugins/<name>/` and is
reached only through `plugins.plugin(name, cfg, project_root)`, which
returns None for a disabled plugin: core then degrades for defaults and
refuses explicit requests, never importing the plugin package.
"""
import hashlib
import importlib
import json
import os
import re
import sys
import subprocess
from pathlib import Path

from .config import GRAPH_TOOLS, MEMORY_TOOLS, MCP_TOOLS, WORKER_TOOLS
from .jcode import JcodeSetupError

ROLES = ["investigate", "implement", "task_review", "final_review", "verify"]
REVIEW_ROLES = ("task_review", "final_review")
#: The roles the 6a spec names for the worker output filter: Pi IMPLEMENTATION
#: and VERIFY workers — the roles that run bash commands whose output the
#: filter sees. Investigate and every other non-manager role never bundle the
#: leaf (the spec's "load the extension for Pi implementation/verify workers
#: when enabled").
RTK_WORKER_ROLES = ("implement", "verify")
REVIEW_TOOLS = ["read", "grep", "find", "ls"]
DISABLE_FLAGS = ["--no-skills", "--no-prompt-templates", "--no-themes",
                 "--no-context-files", "--no-approve"]
RESOURCES = Path(__file__).parent / "resources"

# The harness-owned graph query skill (stage 4): a short query skill plus the
# pinned helper, its lib copy of the query modules and one Pi extension leaf
# that registers the single read-only `graph_query` tool. It appears in the
# worker catalogue only while the profile's graphify section is enabled.
HARNESS_SKILL = "harness:graphify-query"
HARNESS_SKILL_NAME = "graphify-query"
# Exactly the agent_harness modules resources/graph_query_helper.py needs at
# runtime (what graph_query.py transitively imports), nothing else.
#: The harness modules the pinned graph bundle carries: the graph tool's
#: own library (graph.py imports sandbox.py for the helper-build Boundary
#: mapping, Task 7a, and sandbox.py is stdlib-only).
GRAPH_PINNED_MODULES = ("__init__.py", "folder.py", "sandbox.py", "graph.py",
                        "graph_adapter.py", "graph_query.py", "graph_config.py", "graph_support.py",
                        "plugins/__init__.py", "plugins/graphify/__init__.py",
                        "plugins/graphify/graph.py", "plugins/graphify/adapter.py",
                        "plugins/graphify/query.py")
GRAPH_BUNDLE_SKILL = f"harness/skills/{HARNESS_SKILL_NAME}/SKILL.md"
GRAPH_BUNDLE_EXTENSION = "graphify/graph-query-extension.ts"
GRAPH_BUNDLE_HELPER = "graphify/graph_query_helper.py"

#: The harness maintenance extension leaf (Stage 5 Task 3b-2).
MAINTENANCE_EXTENSION_RESOURCE = RESOURCES / "maintenance_extension.ts"

#: The worker output-filter extension leaf and its helper (Stage 5 Task 6a).
#: The leaf filters bash tool RESULTS through RTK; the helper is the pinned
#: copy of the RTK plugin's module (its CLI entry) the leaf execs. Item 6c:
#: both live inside the plugin package, but the bundle keys — and so the
#: pinned bytes' layout — stay exactly what they were.
RTK_PLUGIN_DIR = Path(__file__).resolve().parent / "plugins" / "rtk"
RTK_EXTENSION_RESOURCE = RTK_PLUGIN_DIR / "resources" / "rtk_extension.ts"
RTK_BUNDLE_EXTENSION = "rtk/rtk_extension.ts"
RTK_BUNDLE_HELPER = "rtk/output_filters.py"

# The runtime-accurate mapping pinned into every jcode prompt overlay (B4).
# The Pi mapping (harness_mapping.md) and every Pi bundle byte stay unchanged.
JCODE_MAPPING_RESOURCE = RESOURCES / "jcode_mapping.md"
# The overlay file name both in the integration bundle and at the per-call
# JCODE_HOME root, one of the two load points B1 verified (§4).
JCODE_OVERLAY = "prompt-overlay.md"


# The maintenance bundle (Stage 5 Task 3b-2): the files the maintenance
# session loads, pinned the same way a worker bundle is. Exactly what the
# native extensions read — each enabled plugin's parts through the lookup
# (the Ponytail pi-extension with the hooks and skill text it requires, the
# pi-memory extension with its CLI, lib and prompts) plus the harness
# maintenance extension leaf — so the session's read roots never reach the
# integration SOURCES, only this bundle.
MAINTENANCE_EXTENSION_BUNDLE = "maintenance/maintenance_extension.ts"
MAINTENANCE_PROMPT_RESOURCE = RESOURCES / "maintenance_prompt.md"


class IntegrationError(ValueError):
    """Invalid/missing integration setup, never account exhaustion or network retry."""


def body(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise IntegrationError(f"Cannot read required integration source: {path}") from exc
    return re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.S)


def skill_info(path, ident):
    try:
        text = (path / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise IntegrationError(f"Cannot read required skill: {path}") from exc
    name = re.search(r"^name:[ \t]*([^\n]+)", text, re.M)
    description = re.search(r"^description:[ \t]*([^\n]*)", text, re.M)
    if not name or not description:
        raise IntegrationError(f"Invalid SKILL.md metadata: {path}")
    desc = description[1].strip().strip('"\'')
    if desc in (">", ">-", "|", "|-"):
        rest = text[description.end():].splitlines()
        lines = []
        for line in rest:
            if line and not line[0].isspace():
                break
            lines.append(line.strip())
        desc = " ".join(lines).strip()
    return {"id": ident, "name": name[1].strip().strip('"\''), "description": desc,
            "path": str(path)}


class Integrations:
    def __init__(self, cfg, runtime):
        self.cfg = cfg
        self.runtime = Path(runtime).resolve()

    def roots(self, repository=None):
        """The runtime-independent integration sources: ECC, Superpowers and
        Ponytail, each admitted through the plugin lookup (a disabled or
        incomplete plugin is simply absent). The pi-memory source is a
        Pi-runtime requirement (its extension and CLI are bundled only
        there), so `prepare` adds it for Pi worker roles; a jcode-only
        profile has no pi-memory directory at all."""
        from .plugins import plugin, resolve_plugins
        settings = resolve_plugins(self.cfg, repository)
        roots = {}
        for key in ("ecc", "superpowers", "ponytail"):
            entry = plugin(key, self.cfg, repository)
            value = settings[key].get("source")
            if entry is None or not entry.source_complete(value):
                continue
            if not value or not Path(value).expanduser().is_absolute():
                raise IntegrationError(f"Missing configured integration source: {key}")
            path = Path(value).expanduser().resolve()
            if not path.is_dir():
                raise IntegrationError(f"Missing integration source directory: {path}")
            roots[key] = path
        return roots

    def project(self, folder, repository, roots):
        current, stop = Path(folder).resolve(), Path(repository).resolve()
        if current != stop and stop not in current.parents:
            raise IntegrationError("Project folder lies outside its repository")
        from .plugins import plugin
        while True:
            file = current / ".dev-repo.json"
            if file.exists():
                try:
                    raw = file.read_bytes()
                    data = json.loads(raw)
                except (OSError, ValueError) as exc:
                    raise IntegrationError(f"Invalid project manifest {file}: {exc}") from exc
                if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
                    raise IntegrationError(f"Unsupported project manifest version: {file}")
                worker = data.get("worker", {})
                if not isinstance(worker, dict):
                    raise IntegrationError("Manifest worker must be an object")
                for key in ("skills", "append_system_prompt"):
                    values = worker.get(key, [])
                    if not isinstance(values, list) or any(not isinstance(p, str) or not Path(p).is_absolute() for p in values):
                        raise IntegrationError(f"Manifest worker.{key} must contain absolute paths")
                # The one admissible rule is the Ponytail baseline skill,
                # named by the plugin through the lookup.
                rule_path = (plugin("ponytail", self.cfg, repository).SYSTEM_PROMPT_RULE
                             if "ponytail" in roots else None)
                for rule in worker.get("append_system_prompt", []):
                    if rule_path is not None and Path(rule).resolve() != roots["ponytail"] / rule_path:
                        raise IntegrationError(f"Unadmitted system prompt source: {rule}")
                return {"path": str(file), "root": str(current), "worker": worker,
                        "sha256": hashlib.sha256(raw).hexdigest()}
            if current == stop:
                return {"path": None, "root": str(Path(folder).resolve()), "worker": {}, "sha256": None}
            current = current.parent

    def catalogue(self, folder, repository, role="worker"):
        roots = self.roots(repository)
        project = self.project(folder, repository, roots)
        warnings, entries = [], []
        if "ecc" in roots:
            # The ECC admission (the whole catalogue for a manager, exactly the
            # manifest's skills for a worker) is the plugin's own knowledge.
            from .plugins import plugin
            admitted, admitted_warnings = plugin("ecc", self.cfg, repository).catalogue(
                roots["ecc"], role, project["worker"].get("skills", []))
            entries.extend(admitted)
            warnings.extend(admitted_warnings)
        return entries, project, warnings

    def graph_enabled(self, repository=None):
        """Whether the profile's optional graphify section is enabled."""
        from .plugins import resolve_plugins
        return resolve_plugins(self.cfg, repository)["graphify"]["enabled"]

    def task_catalogue(self, folder, repository, role="worker"):
        entries, project, warnings = self.catalogue(folder, repository, role)
        roots = self.roots(repository)
        from .plugins import plugin
        for package in ("superpowers", "ponytail"):
            if package not in roots:
                warnings.append(f"Unavailable optional plugin: {package}")
                continue
            for name in plugin(package, self.cfg, repository).role_skills(role):
                path = roots[package] / "skills" / name
                if (path / "SKILL.md").is_file():
                    entries.append(skill_info(path, package + ":" + name))
                else:
                    warnings.append(f"Unavailable optional skill: {package}:{name}")
        # The harness graph skill is a worker capability gated by profile
        # configuration; the manager role never sees or assigns it.
        if role != "manager" and self.graph_enabled(repository):
            harness_skill = RESOURCES / "skills" / HARNESS_SKILL_NAME
            if (harness_skill / "SKILL.md").is_file():
                entries.append(skill_info(harness_skill, HARNESS_SKILL))
            else:
                warnings.append(f"Unavailable optional skill: {HARNESS_SKILL}")
        seen = set()
        for entry in entries:
            if entry["name"] in seen:
                raise IntegrationError(f"Skill name collision: {entry['name']}")
            seen.add(entry["name"])
        return entries, project, warnings

    @staticmethod
    def _collect(source, destination, allowed_root, files):
        if not source.exists():
            raise IntegrationError(f"Missing required integration source: {source}")
        paths = sorted(source.rglob("*")) if source.is_dir() else [source]
        for path in paths:
            if any(part in (".git", "node_modules", "__pycache__", ".runtime") for part in path.relative_to(allowed_root).parts):
                continue
            resolved = path.resolve()
            if resolved != allowed_root and allowed_root not in resolved.parents:
                raise IntegrationError(f"Integration support file escapes source root: {path}")
            if path.is_file():
                relative = path.relative_to(source) if source.is_dir() else Path(path.name)
                target = destination / relative if source.is_dir() else destination
                files[target.as_posix()] = (path.read_bytes(), bool(path.stat().st_mode & 0o111))
        if sum(len(data) for data, _ in files.values()) > 64 * 1024 * 1024:
            raise IntegrationError("Integration bundle exceeds the supported 64 MiB limit")

    def prepare(self, folder, repository, role, skills, tools, grants=(), runtime="pi"):
        if runtime not in ("pi", "jcode", "codex", "claude"):
            raise IntegrationError(f"Unsupported worker runtime: {runtime}")
        if role not in [*ROLES, "manager"]:
            raise IntegrationError(f"Unsupported integration role: {role}")
        if not isinstance(skills, list) or len(skills) > 16 or any(not isinstance(s, str) for s in skills):
            raise IntegrationError("skills must be a bounded list of admitted IDs")
        if runtime != "pi":
            refused = [tool for tool in tools or [] if tool in (*MEMORY_TOOLS, *MCP_TOOLS, *GRAPH_TOOLS)]
            if refused:
                raise IntegrationError(f"The {runtime} runtime has no {', '.join(refused)}: Pi extension tools "
                                       "require the default pi runtime")
            if HARNESS_SKILL in skills:
                raise IntegrationError(f"{HARNESS_SKILL} is a Pi extension leaf; use the default pi runtime")
        entries, project, warnings = self.task_catalogue(folder, repository, role)
        roots = self.roots(repository)
        from .plugins import plugin, resolve_plugins
        settings = resolve_plugins(self.cfg, repository)
        for name in ("superpowers", "ecc"):
            if name not in roots:
                warnings.append(f"Unavailable optional plugin: {name}")
        # Item 6c: the pi-memory source, its checks and its refusal messages
        # are the plugin's own knowledge, reached through the lookup (None
        # means the plugin is off: the call runs without memory tools).
        memory = plugin("pi_memory", self.cfg, repository)
        if runtime == "pi" and role != "manager" and memory is not None:
            if self.cfg.memory_dir:
                try:
                    memory_root = memory.source_root(settings["pi_memory"], self.cfg)
                    if not memory.source_complete(memory_root):
                        raise IntegrationError("Incomplete pi_memory source")
                    roots["pi_memory"] = memory_root
                except IntegrationError:
                    warnings.append("Unavailable optional plugin: pi_memory")
            else:
                warnings.append("Unavailable optional plugin: pi_memory (no memory store configured)")
        available = {s["id"]: s for s in entries}
        selected = []
        for ident in dict.fromkeys(skills):
            package = ident.split(":", 1)[0]
            unavailable = ((package in ("ecc", "ponytail", "superpowers") and package not in roots)
                           or (ident == HARNESS_SKILL and (runtime != "pi" or not settings["graphify"]["enabled"])))
            if unavailable:
                raise IntegrationError(f"Skill not available for {role}: {ident}")
            selected.append(ident)
        superpowers = plugin("superpowers", self.cfg, repository)
        for ident in list(selected):
            selected.extend(s for s in (superpowers.DEPENDENCIES if superpowers else {}).get(ident, [])
                            if s not in selected)
        if len(selected) > 16:
            raise IntegrationError("Skill dependency closure exceeds the 16-skill limit")
        for ident in selected:
            if ident not in available:
                raise IntegrationError(f"Skill not available for {role}: {ident}")
        effective = list(dict.fromkeys(tools))
        graph_selected = HARNESS_SKILL in selected
        if runtime == "pi" and "pi_memory" not in roots:
            refused = [tool for tool in effective if tool in MEMORY_TOOLS]
            if refused:
                raise IntegrationError(f"{', '.join(refused)} requires the unavailable pi_memory plugin")
        if not graph_selected:
            if runtime == "pi" and any(tool in effective for tool in GRAPH_TOOLS):
                raise IntegrationError("Unsupported worker tool: graph_query requires the graphify skill")
        if runtime != "pi":
            if any(t not in WORKER_TOOLS for t in effective):
                raise IntegrationError("Unsupported worker tool")
        elif any(t not in [*WORKER_TOOLS, *MEMORY_TOOLS, *MCP_TOOLS,
                           *(GRAPH_TOOLS if graph_selected else [])] for t in effective):
            raise IntegrationError("Unsupported worker tool")
        if role in REVIEW_ROLES and any(t not in ([*REVIEW_TOOLS] if runtime != "pi" else
                                                  [*REVIEW_TOOLS, *MEMORY_TOOLS,
                                                   *(GRAPH_TOOLS if graph_selected else [])])
                                        for t in effective):
            raise IntegrationError("A review role must be read-only; no write/edit/bash tools")
        memory_dir = Path(self.cfg.memory_dir).expanduser().resolve() if self.cfg.memory_dir else None
        if role != "manager":
            if runtime != "pi" or "pi_memory" not in roots:
                # No Pi memory extension runs on jcode, codex or claude (item
                # 4a: the codex worker runs without every Pi-only plugins; item
                # 8c-1: so does the claude worker): no memory store is
                # required, granted or offered, and skills never add tools.
                memory_dir = None
            else:
                # The store's separation and grant rules and the memory-tool
                # attachment are the plugin's own knowledge.
                memory.check_store(memory_dir, repository, self.runtime, grants)
                memory.attach_tools(effective, role, bool(selected))
        if graph_selected:
            effective.extend(name for name in GRAPH_TOOLS if name not in effective)
        files = {}
        if runtime != "pi":
            # Bundle and pin exactly the admitted selected skills (with every
            # referenced file, via the same safe _collect) plus the governance
            # baseline — jcode's runtime-accurate overlay — never the whole
            # catalogue, which the runtime would expose as available skills
            # in its system prompt. The ponytail baseline itself is pinned
            # once below, for pi and codex alike (item 4a: the codex worker
            # carries it in the prompt).
            if runtime == "jcode":
                ponytail = plugin("ponytail", self.cfg, repository)
                if "ponytail" in roots:
                    try:
                        mapping = JCODE_MAPPING_RESOURCE.read_text(encoding="utf-8")
                    except (OSError, UnicodeError) as exc:
                        raise IntegrationError(
                            f"Cannot read required integration resource: {JCODE_MAPPING_RESOURCE}") from exc
                    overlay = ponytail.jcode_overlay(roots["ponytail"], mapping)
                else:
                    overlay = JCODE_MAPPING_RESOURCE.read_text()
                files[JCODE_OVERLAY] = (overlay.encode("utf-8"), False)
            for ident in selected:
                package, name = ident.split(":", 1)
                self._collect(Path(available[ident]["path"]), Path(package) / "skills" / name,
                              roots[package], files)
        else:
            files["harness-mapping.md"] = ((RESOURCES / "harness_mapping.md").read_bytes(), False)
            # Keep complete skill directories, so relative references/scripts remain intact.
            for entry in entries:
                package, name = entry["id"].split(":", 1)
                if package in ("superpowers", "harness"):
                    # Superpowers pins its whole skills tree instead (below);
                    # the harness skill is bundled only when selected (below):
                    # never for unselected or legacy bundles, whose bytes and
                    # ids must stay unchanged.
                    continue
                self._collect(Path(entry["path"]), Path(package) / "skills" / name, roots[package], files)
            if "superpowers" in roots:
                for source, destination, allowed in superpowers.bundle_parts(roots["superpowers"]):
                    self._collect(source, destination, allowed, files)
        if runtime != "jcode" and "ponytail" in roots:
            # One assignment for every runtime that pins the plain ponytail
            # baseline (pi loads it beside its extensions; the codex worker
            # reads it into its prompt — the adapter's worker_prompt).
            files["ponytail.txt"] = (plugin("ponytail", self.cfg, repository)
                                     .baseline(roots["ponytail"]).encode("utf-8"), False)
        if role != "manager" and runtime == "pi" and "pi_memory" in roots:
            files.update(memory.bundle_parts(roots["pi_memory"], self._collect))
        if graph_selected:
            # Pinned graph resources, only ever for this selection: the skill,
            # the extension leaf that registers graph_query, the fixed helper
            # entry point and the exact agent_harness modules it imports, so
            # the helper runs from the pinned bundle bytes (its sibling 'lib'
            # preference) rather than any checkout on this machine.
            self._collect(RESOURCES / "skills" / HARNESS_SKILL_NAME,
                          Path("harness") / "skills" / HARNESS_SKILL_NAME, RESOURCES, files)
            package_dir = Path(__file__).resolve().parent
            pinned = {
                GRAPH_BUNDLE_EXTENSION: (RESOURCES / "graphify_query_extension.ts", False),
                GRAPH_BUNDLE_HELPER: (RESOURCES / "graph_query_helper.py", True),
                **{f"graphify/lib/agent_harness/{module}": (package_dir / module, False)
                   for module in GRAPH_PINNED_MODULES},
            }
            for key, (source, executable) in pinned.items():
                try:
                    files[key] = (Path(source).read_bytes(), executable)
                except OSError as exc:
                    raise IntegrationError(f"Cannot read required graph resource: {source}") from exc
            for required in (GRAPH_BUNDLE_SKILL, GRAPH_BUNDLE_EXTENSION, GRAPH_BUNDLE_HELPER,
                             *(f"graphify/lib/agent_harness/{module}" for module in GRAPH_PINNED_MODULES)):
                if required not in files:
                    raise IntegrationError(f"Missing required graph resource: {required}")
        # Stage 5 Task 6a: the worker output filter, for Pi implementation and
        # verify workers only — the roles the 6a spec names (RTK_WORKER_ROLES):
        # never a manager, never a reviewer (they run no bash commands), never
        # investigate or any other non-manager role, never jcode. `"rtk"` in
        # the profile enables a qualified rtk; None (auto) enables it when the installed
        # rtk qualifies (>= 1.1.0) AND the extension probe passes (its cached
        # result or the AGENT_MANAGER_RTK_PROBE override — the 6a spec's second
        # gate, consulted through output_filters.extension_probe).
        rtk_filter = {"enabled": False, "mode": "off", "rtk_version": None, "probe": "off",
                      "detail": "not a Pi implementation/verify worker"}
        # Item 6c: the qualification surface loads through the plugin lookup
        # only (never imported while rtk is disabled; None runs unfiltered).
        rtk = (plugin("rtk", self.cfg, repository)
               if runtime == "pi" and role in RTK_WORKER_ROLES and settings["rtk"]["enabled"] else None)
        if rtk is not None:
            filters = rtk.output_filters
            RTK_BIN_ENV = filters.RTK_BIN_ENV
            mode = getattr(self.cfg, "worker_output_filter", None)
            qualified = filters.qualify_rtk()
            qualified_bin = filters.resolve_rtk_bin()
            probe = filters.extension_probe(filters.probe_cache_path(self.cfg))
            # Forcing "rtk" is the operator's explicit choice: it bypasses
            # an unrun probe when the binary qualifies (a probe that
            # ran and failed still disables auto mode and is recorded).
            enabled = qualified["qualified"] and (mode == "rtk" or probe["status"] == "pass")
            detail = qualified["detail"]
            if qualified["qualified"] and not enabled:
                detail = (f"{qualified['detail']}; the extension probe is {probe['status']} "
                          f"({probe['detail']}) — the filter stays off until it passes")
            rtk_filter = {"enabled": enabled, "mode": mode or "auto",
                          "rtk_version": qualified["version"],
                          "probe": probe["status"], "probe_detail": probe["detail"],
                          "detail": detail}
            if not qualified["qualified"]:
                warnings.append(f"RTK unavailable: {qualified['detail']}")
            if rtk_filter["enabled"]:
                pinned_rtk = {
                    RTK_BUNDLE_EXTENSION: (RTK_EXTENSION_RESOURCE, False),
                    RTK_BUNDLE_HELPER: (RTK_PLUGIN_DIR / "output_filters.py", True),
                }
                for key, (source, executable) in pinned_rtk.items():
                    try:
                        files[key] = (Path(source).read_bytes(), executable)
                    except OSError as exc:
                        raise IntegrationError(f"Cannot read required rtk resource: {source}") from exc
        hashes = {key: hashlib.sha256(value[0]).hexdigest() for key, value in sorted(files.items())}
        executables = sorted(key for key, value in files.items() if value[1])
        bundle_id = hashlib.sha256(json.dumps([hashes, executables], sort_keys=True).encode()).hexdigest()
        bundle = self.runtime / "integration-bundles" / bundle_id
        for key, (data, executable) in files.items():
            target = bundle / key
            if target.exists():
                if target.is_symlink() or target.read_bytes() != data:
                    raise IntegrationError(f"Pinned integration source changed: {target}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o700 if executable else 0o600)
        paths = [str(bundle / ident.replace(":", "/skills/")) for ident in selected]
        flags = [] if runtime != "pi" else [*DISABLE_FLAGS]
        native_extensions = []
        if role != "manager" and runtime == "pi":
            # Use the same native files as project discovery. Pi deduplicates explicit/discovered paths.
            # Explicit leaf paths also work when CWD is a subdirectory or protected review snapshot;
            # passing the whole package via -e would expose all its skills despite --no-skills.
            native_extensions = ([memory.native_extension(roots["pi_memory"])]
                                 if "pi_memory" in roots else [])
            if "ponytail" in roots:
                native_extensions.append(plugin("ponytail", self.cfg, repository)
                                         .native_extension(roots["ponytail"]))
            if graph_selected:
                native_extensions.append(str(bundle / GRAPH_BUNDLE_EXTENSION))
            if rtk_filter["enabled"]:
                # Loaded exactly like the graph leaf: an explicit -e path from
                # this call's pinned bundle (providers.command passes -e
                # through for version-2 manifests).
                native_extensions.append(str(bundle / RTK_BUNDLE_EXTENSION))
            for path in native_extensions:
                if not Path(path).is_file():
                    raise IntegrationError(f"Missing required native extension: {path}")
                flags.extend(["-e", path])
            flags.extend(["--append-system-prompt", str(bundle / "harness-mapping.md")])
        if runtime == "pi":
            # Pi loads its selected skills through explicit --skill flags; jcode
            # finds exactly the selected skills in its per-call home instead.
            for path in paths:
                flags.extend(["--skill", path])
        provenance = {}
        for name, root in roots.items():
            result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
            dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
                                   capture_output=True, text=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
            provenance[name] = {"source": str(root), "revision": result.stdout.strip() if result.returncode == 0 else None,
                                "local_changes": bool(dirty.stdout) if dirty.returncode == 0 else None}
        result = {"version": 2, "mode": "superpowers", "role": role, "worker_runtime": runtime,
                  "sources": provenance,
                  "plugins": sorted(provenance),
                  "extension_policy": "none" if runtime != "pi" else "native",
                  # Stage 5 (s5-reviewer-no-discovery): the recorded discovery
                  # policy providers.command turns into --no-extensions — false
                  # for review roles (a fresh reviewer loads only the explicit
                  # -e leaves, never discovered extensions such as claude-mem),
                  # true for everyone else. Pinned pre-change manifests carry no
                  # key and keep the argv they recorded.
                  "extension_discovery": (role not in REVIEW_ROLES and
                                          (runtime != "pi" or
                                           ("ponytail" in roots and "pi_memory" in roots
                                            and settings["claude_mem"]["enabled"]))),
                  "native_extensions": native_extensions,
                  "project_root": project["root"], "project_manifest": project,
                  "available_skills": list(available), "catalogue": entries, "skills": selected,
                  "skill_paths": paths, "tools": effective, "warnings": warnings,
                  "bundle": str(bundle), "hashes": hashes, "executables": executables, "worker_flags": flags,
                  "pony_prompt": (str(bundle / (JCODE_OVERLAY if runtime == "jcode" else "ponytail.txt"))
                                  if runtime == "jcode" or "ponytail" in roots else None),
                  "memory_dir": str(memory_dir) if memory_dir else None,
                  "environment": {} if role == "manager" or runtime != "pi" else {
                      **(memory.worker_environment(memory_dir, bundle) if memory_dir else {}),
                      **(plugin("ponytail", self.cfg, repository).worker_environment()
                         if "ponytail" in roots else {}),
                      **({"AGENT_MANAGER_GRAPH_HELPER": str(bundle / GRAPH_BUNDLE_HELPER),
                          "AGENT_MANAGER_GRAPH_PYTHON": sys.executable}
                         if graph_selected else {}),
                      **({"AGENT_MANAGER_RTK_HELPER": str(bundle / RTK_BUNDLE_HELPER),
                          "AGENT_MANAGER_RTK_PYTHON": sys.executable,
                          # The qualified binary is pinned here; the per-call
                          # scratch variable is added by the worker launcher
                          # through output_filters.worker_launch_env, which
                          # owns it (never a manifest, which serves many calls).
                          RTK_BIN_ENV: str(qualified_bin)}
                         if rtk_filter["enabled"] else {})},
                  "worker_output_filter": rtk_filter}
        self.verify(result)
        return result

    def maintenance_bundle(self, repository=None):
        """The pinned maintenance bundle (Stage 5 Task 3b-2).

        Collects, under one content-addressed bundle in the runtime, exactly
        the files a maintenance session loads: the harness maintenance
        extension plus, through the plugin lookup, each enabled plugin's
        maintenance parts — the Ponytail pi-extension with the hooks and
        skill text it requires, and the pi-memory extension with its CLI,
        lib and prompts (plus the executable `memory-cli` wrapper, the same
        bytes the worker bundle writes). A configured-but-incomplete or
        missing source is named in ``missing``; the maintenance session runs
        without that plugin. Returns
        ``{"bundle", "missing", "ponytail", "pi_memory", "memory_cli"}``."""
        files = {MAINTENANCE_EXTENSION_BUNDLE: (self._resource(MAINTENANCE_EXTENSION_RESOURCE), False)}
        from .config import load_project_config, project_config_path
        from .plugins import plugin, resolve_plugins
        settings = resolve_plugins(self.cfg, repository)
        project = load_project_config(project_config_path(repository)) if repository else {}
        switches = {**(getattr(self.cfg, "plugins", None) or {}), **project.get("plugins", {})}
        roots = {}
        for key in ("ponytail", "pi_memory"):
            if switches.get(key, {}).get("enabled") is False:
                continue
            value = settings[key].get("source")
            if value and Path(value).expanduser().is_absolute():
                roots[key] = Path(value).expanduser().resolve()
        missing = []
        ponytail = pi_memory = False
        for key, label in (("ponytail", "ponytail source"), ("pi_memory", "pi-memory source")):
            parts = None
            if key in roots:
                entry = plugin(key, self.cfg, repository)
                if entry is None:
                    # The maintenance bundle keeps its own switch layer
                    # (stage 5 Task 3b-2): it never consulted
                    # integration_mode, so a legacy profile with configured
                    # sources still pins both plugins. The module loads for
                    # that recorded behaviour even though the lookup would
                    # refuse a new attachment.
                    entry = importlib.import_module("agent_harness.plugins." + key)
                parts = entry.maintenance_parts(roots[key], self._collect)
            if parts is None:
                missing.append(label)
                continue
            files.update(parts)
            if key == "pi_memory":
                pi_memory = True
            else:
                ponytail = True
        hashes = {key: hashlib.sha256(value[0]).hexdigest() for key, value in sorted(files.items())}
        executables = sorted(key for key, value in files.items() if value[1])
        bundle_id = hashlib.sha256(json.dumps([hashes, executables], sort_keys=True).encode()).hexdigest()
        bundle = self.runtime / "integration-bundles" / bundle_id
        for key, (data, executable) in files.items():
            target = bundle / key
            if target.exists():
                if target.is_symlink() or target.read_bytes() != data:
                    raise IntegrationError(f"Pinned integration source changed: {target}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o700 if executable else 0o600)
        return {"bundle": str(bundle), "missing": sorted(missing), "ponytail": ponytail,
                "pi_memory": pi_memory,
                "memory_cli": str(bundle / "memory-cli") if pi_memory else None}

    @staticmethod
    def _resource(path):
        try:
            return Path(path).read_bytes()
        except OSError as exc:
            raise IntegrationError(f"Cannot read required integration resource: {path}") from exc

    def verify(self, manifest):
        bundle = Path(manifest["bundle"])
        if not bundle.resolve().is_relative_to(self.runtime / "integration-bundles"):
            raise IntegrationError("Integration bundle lies outside the controller runtime")
        for relative, expected in manifest["hashes"].items():
            path = bundle / relative
            if (not path.resolve().is_relative_to(bundle.resolve()) or path.is_symlink() or not path.is_file() or
                    hashlib.sha256(path.read_bytes()).hexdigest() != expected):
                raise IntegrationError(f"Pinned integration source changed: {path}")
            if bool(path.stat().st_mode & 0o111) != (relative in manifest.get("executables", [])):
                raise IntegrationError(f"Pinned integration executable mode changed: {path}")

    def install_jcode_home(self, home, manifest):
        """Copy the pinned selected skills and the deterministic prompt overlay
        from the verified integration bundle into the call's isolated
        JCODE_HOME (the load points B1 verified: JCODE_HOME/skills/<name>/ and
        JCODE_HOME/prompt-overlay.md). Returns {home-relative path: sha256},
        the pin a call re-verifies before every attempt; a changed, missing or
        extra file there is refused, never repaired."""
        if manifest.get("worker_runtime") != "jcode":
            raise IntegrationError("Not a jcode integration manifest")
        self.verify(manifest)
        bundle = Path(manifest["bundle"])
        home = Path(home)
        # The same canonical-home protections the pinned config uses: the
        # home must be an absolute, fully resolved real directory, so no
        # symlinked home (or parent of it) can redirect the copy.
        if not home.is_absolute() or home.resolve() != home or home.is_symlink():
            raise IntegrationError(f"Refusing a symlinked jcode home: {home}")
        pinned = {}
        for ident in manifest["skills"]:
            package, name = ident.split(":", 1)
            pinned.update(self._copy_pinned(bundle / package / "skills" / name,
                                            Path("skills") / name, bundle, manifest, home))
        pinned.update(self._copy_pinned(bundle / JCODE_OVERLAY, Path(JCODE_OVERLAY), bundle, manifest, home))
        return pinned

    def _copy_pinned(self, source, home_relative, bundle, manifest, home):
        """Copy one pinned bundle tree to home/<home_relative>, refusing any
        destination escape: a symlink anywhere on the way — the target itself
        or any intermediate directory — is refused, never written through."""
        if not source.exists():
            raise IntegrationError(f"Missing required integration source: {source}")
        pinned = {}
        for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
            if not path.is_file():
                continue
            relative = path.relative_to(source) if source.is_dir() else Path("")
            target_relative = home_relative / relative if str(relative) else home_relative
            through = _symlinked_component(home, target_relative)
            if through is not None:
                raise IntegrationError(f"Refusing to write through a symlink in the jcode home: {through}")
            target = home / target_relative
            data = path.read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o700 if path.relative_to(bundle).as_posix() in manifest.get("executables", []) else 0o600)
            pinned[target_relative.as_posix()] = hashlib.sha256(data).hexdigest()
        return pinned

    def manager_prompt(self, folder, repository, pinned=None):
        manifest = pinned or self.prepare(folder, repository, "manager", [], [])
        self.verify(manifest)
        bundle = Path(manifest["bundle"])
        from .plugins import plugin
        superpowers = plugin("superpowers", self.cfg, repository)
        recorded = "plugins" not in manifest or "superpowers" in manifest["plugins"]
        if recorded and superpowers is None:
            # A recorded call keeps its recorded behaviour: its pinned bundle
            # still carries the superpowers skills, so the plugin module loads
            # to describe them even though a NEW call would run without the
            # plugin.
            superpowers = importlib.import_module("agent_harness.plugins.superpowers")
        bootstrap = superpowers.bootstrap_text(bundle) if recorded else ""
        mapping = (bundle / "harness-mapping.md").read_text()
        catalogue = [{**entry, "path": str(bundle / entry["id"].replace(":", "/skills/"))}
                     for entry in manifest["catalogue"] if entry["id"].startswith(("ecc:", "ponytail:"))]
        workflows = (superpowers.workflow_entries(bundle) if superpowers is not None else [])
        pony = (Path(manifest["pony_prompt"]).read_text() if manifest.get("pony_prompt") else "")
        text = (pony + "\n" + bootstrap + "\n" + mapping +
                "\nAvailable main-agent ECC and Ponytail skills (read only when relevant):\n" + json.dumps(catalogue) +
                "\nAvailable Superpowers workflows (read when applicable):\n" + json.dumps(workflows) + "\n")
        return text, manifest


def _symlinked_component(home, relative):
    """The first symlinked path on the way from `home` to `home/relative`
    (the target itself or any intermediate directory), or None when every
    component is real. A symlinked parent is an escape even when the bytes
    at its target happen to match the pin."""
    current = Path(home)
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def verify_jcode_home(home, pinned):
    """Refuse a jcode home whose pinned skills or overlay changed, went
    missing, grew extra files or reached its target through a symlink (a
    worker-writable tree): like the pinned config, tampering means a fresh
    call, never a silent repair."""
    home = Path(home)
    for relative, digest in sorted(pinned.items()):
        through = _symlinked_component(home, relative)
        if through is not None:
            raise JcodeSetupError(f"the pinned jcode home path {through} is a symlink; start a fresh call")
        path = home / relative
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise JcodeSetupError(f"the pinned jcode home file {relative} changed; start a fresh call")
    skills = home / "skills"
    if _symlinked_component(home, "skills") is not None:
        raise JcodeSetupError("the pinned jcode skills directory is a symlink; start a fresh call")
    # Canonical comparison: both sides are home-relative paths, so an
    # unchanged valid tree verifies and any extra or missing file refuses.
    expected = {relative for relative in pinned if relative.startswith("skills/")}
    present = set()
    if skills.is_dir():
        for path in skills.rglob("*"):
            home_relative = "skills/" + path.relative_to(skills).as_posix()
            if path.is_symlink():
                raise JcodeSetupError(f"the pinned jcode skills changed (symlink at {home_relative}); "
                                      "start a fresh call")
            if not path.is_dir():
                present.add(home_relative)
    if present != expected:
        raise JcodeSetupError("the pinned jcode skills changed (extra or missing files); start a fresh call")
