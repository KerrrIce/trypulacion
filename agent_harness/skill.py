"""Link and unlink the bundled skills/trypulacion directory for other agents.

Claude Code loads user skills from ~/.claude/skills/<name>/ and Codex from
~/.agents/skills/<name>/; a symlink per target keeps both pointed at this
checkout, so the skill never goes stale.

Publish 3: the skill is ``trypulacion``; a link of the former ``agent-manager``
name that points at this harness is replaced (never left beside the new one:
two skills with one purpose must not both be listed), and ``uninstall_skill``
removes both names. A former-name link pointing anywhere else is foreign and
is left alone.
"""
import os
from pathlib import Path

SKILL_NAME = "trypulacion"
LEGACY_SKILL_NAME = "agent-manager"
SKILL_SOURCE = Path(__file__).resolve().parent.parent / "skills" / SKILL_NAME


def skill_targets(claude=True, codex=True, home=None, pi=False, jcode=False):
    home = Path.home() if home is None else Path(home)
    targets = []
    if claude:
        targets.append(home / ".claude" / "skills" / SKILL_NAME)
    if codex:
        targets.append(home / ".agents" / "skills" / SKILL_NAME)
    if pi:
        targets.append(home / ".pi" / "agent" / "skills" / SKILL_NAME)
    if jcode:
        targets.append(home / ".jcode" / "skills" / SKILL_NAME)
    return targets


def legacy_target(target):
    """The former-name link beside ``target``."""
    return Path(target).with_name(LEGACY_SKILL_NAME)


def _require_no_job():
    if os.environ.get("AGENT_MANAGER_JOB"):
        raise ValueError("Skill links live outside the repository; they need the user's approval "
                         "and cannot be made from inside a job")


def _link_state(target, source):
    if not os.path.lexists(target):
        return "absent"
    if target.is_symlink() and target.resolve() == source:
        return "ours"
    return "foreign"


def _legacy_state(target, source):
    """``"ours"`` when the former-name link beside ``target`` points at this
    harness's former skill directory (``<skills>/agent-manager`` beside
    ``source``), ``"foreign"`` when it exists but points elsewhere, else
    ``"absent"``. A dangling link still names its target, so a checkout
    whose old directory is already gone is recognised too."""
    legacy = legacy_target(target)
    if not os.path.lexists(legacy):
        return "absent"
    if legacy.is_symlink() and legacy.resolve() == Path(source).with_name(LEGACY_SKILL_NAME):
        return "ours"
    return "foreign"


def _plan(targets, source, refuse_foreign):
    """Prevalidate every target before the first change: ``[(target, state,
    legacy_state), ...]``. Install refuses a foreign new-name link like
    before (nothing changes anywhere); uninstall only reports it."""
    source = Path(source).resolve()
    plan = []
    for target in targets:
        state = _link_state(target, source)
        if state == "foreign" and refuse_foreign:
            raise ValueError(f"{target} already exists and is not a link to {source}; not touching it")
        plan.append((target, state, _legacy_state(target, source)))
    return plan


def install_skill(targets, source=SKILL_SOURCE, dry_run=False):
    """Link every target at ``source`` (``linked`` / ``already_installed``),
    replacing a former-name link of this harness (``replaced``: the old link
    goes, the new one appears, never both). ``dry_run`` reports
    ``would_link`` / ``would_replace`` and changes nothing."""
    _require_no_job()
    source = Path(source).resolve()
    results = []
    for target, state, legacy in _plan(targets, source, refuse_foreign=True):
        if state == "ours":
            action = "already_installed"
        elif dry_run:
            action = "would_replace" if legacy == "ours" else "would_link"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if legacy == "ours":
                legacy_target(target).unlink()
                action = "replaced"
            else:
                action = "linked"
            target.symlink_to(source)
        entry = {"target": str(target), "action": action}
        if legacy == "ours":
            entry["replaced"] = str(legacy_target(target))
        results.append(entry)
    return results


def uninstall_skill(targets, source=SKILL_SOURCE, dry_run=False):
    """Remove this harness's links at every target under either name
    (``removed`` / ``would_remove`` / ``not_installed`` / ``skipped_foreign``)."""
    _require_no_job()
    source = Path(source).resolve()
    results = []
    for target, state, legacy in _plan(targets, source, refuse_foreign=False):
        ours = state == "ours"
        legacy_ours = legacy == "ours"
        if not ours and not legacy_ours:
            action = "skipped_foreign" if state == "foreign" else "not_installed"
        elif dry_run:
            action = "would_remove"
        else:
            if ours:
                target.unlink()
            if legacy_ours:
                legacy_target(target).unlink()
            action = "removed"
        entry = {"target": str(target), "action": action}
        if legacy_ours:
            entry["removed_legacy"] = str(legacy_target(target))
        results.append(entry)
    return results
