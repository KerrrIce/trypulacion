"""ECC, the engineering-catalogue skill plugin.

Per-plugin knowledge for the generic integration bundle writer in
``agent_harness.integrations``: the catalogue skills each role admits and
the admission itself — the manager role admits the whole catalogue, a
worker exactly the project manifest's skills, every path checked against
the configured source. The generic writer stays in core and reaches this
module only through ``plugins.plugin('ecc', cfg, project_root)``.
"""
from pathlib import Path

from ...integrations import IntegrationError, skill_info

WORKER_SKILLS = ["python-patterns", "error-handling", "content-hash-cache-pattern",
                 "regex-vs-llm-structured-text", "security-review", "agent-security-hardening",
                 "coding-standards", "change-impact"]
MANAGER_SKILLS = ["change-impact", "agent-harness-construction", "contract-first",
                  "agent-introspection-debugging", "python-patterns", "error-handling",
                  "content-hash-cache-pattern", "regex-vs-llm-structured-text", "security-review",
                  "agent-security-hardening", "coding-standards", "module-regression", "ai-regression-testing"]


def source_complete(value):
    """Whether the configured source is present and complete enough to use."""
    return bool(value) and Path(value).expanduser().is_dir()


def catalogue(root, role, worker_skills):
    """The admitted ECC entries and warnings for one call: the manager role
    admits the whole catalogue, a worker exactly the project manifest's
    admitted skills (every path resolved and checked against the source)."""
    candidates = ([str(Path(root) / "skills" / n) for n in MANAGER_SKILLS] if role == "manager"
                  else worker_skills)
    eligible = MANAGER_SKILLS if role == "manager" else WORKER_SKILLS
    warnings, entries = [], []
    seen = set()
    for raw in candidates:
        path = Path(raw).resolve()
        if path.parent != Path(root) / "skills" or path.name not in eligible:
            raise IntegrationError(f"Unadmitted ECC source or path escape: {raw}")
        if not (path / "SKILL.md").is_file():
            warnings.append(f"Unavailable optional skill: {raw}")
            continue
        info = skill_info(path, "ecc:" + path.name)
        if info["name"] in seen:
            raise IntegrationError(f"Skill name collision: {info['name']}")
        seen.add(info["name"])
        entries.append(info)
    return entries, warnings
