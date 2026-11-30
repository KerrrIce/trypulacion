"""Superpowers, the workflow-skill bundle plugin.

Per-plugin knowledge for the generic integration bundle writer in
``agent_harness.integrations``: the workflow skills each role may be
assigned, the dependency closure between them, how the configured source
root is validated, the whole-skills pin a Pi worker bundle carries, and
the manager prompt's bootstrap skill and workflow catalogue. The generic
writer stays in core and reaches this module only through
``plugins.plugin('superpowers', cfg, project_root)``.
"""
from pathlib import Path

from ...integrations import body, skill_info

SKILLS = ["using-superpowers", "brainstorming", "writing-plans", "executing-plans",
          "subagent-driven-development", "dispatching-parallel-agents", "test-driven-development",
          "systematic-debugging", "verification-before-completion", "requesting-code-review",
          "receiving-code-review", "using-git-worktrees", "finishing-a-development-branch",
          "writing-skills", "diagnosing-superpowers"]
WORKER_SKILLS = ["test-driven-development", "systematic-debugging", "verification-before-completion"]
DEPENDENCIES = {"superpowers:systematic-debugging": ["superpowers:test-driven-development",
                                                   "superpowers:verification-before-completion"]}

#: The skill whose body bootstraps the manager prompt.
BOOTSTRAP_SKILL = "using-superpowers"


def source_complete(value):
    """Whether the configured source is present and complete enough to use."""
    if not value or not Path(value).expanduser().is_dir():
        return False
    return (Path(value).expanduser() / "skills" / BOOTSTRAP_SKILL / "SKILL.md").is_file()


def role_skills(role):
    """The workflow skills one role may be assigned."""
    return SKILLS if role == "manager" else WORKER_SKILLS


def bundle_parts(root):
    """The whole-skills pin a Pi worker bundle carries: every skill directory
    under the source, so relative references and scripts remain intact."""
    return [(Path(root) / "skills", Path("superpowers") / "skills", Path(root))]


def bootstrap_text(bundle):
    """The manager prompt's bootstrap body from a pinned bundle."""
    return body(Path(bundle) / "superpowers" / "skills" / BOOTSTRAP_SKILL / "SKILL.md")


def workflow_entries(bundle):
    """The manager prompt's workflow catalogue from a pinned bundle."""
    return [skill_info(Path(bundle) / "superpowers" / "skills" / name, "superpowers:" + name)
            for name in SKILLS if (Path(bundle) / "superpowers" / "skills" / name / "SKILL.md").is_file()]
