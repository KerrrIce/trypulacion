"""Stage 5 Task 9a: the offline workflow-qualification kit.

``fixtures`` drives the real controller code (context store, restore,
maintenance queue, engine, reviewers) through the recovery scenarios the
memory-context plan qualifies, with fakes for every outside actor: Pi,
OCR, claude-mem and the two manager hosts.  ``measure`` compares versioned
run manifests into the quality/recovery/usage/output-volume/latency report
the plan's completion gates read.

Nothing in this package makes a model call, reads a real transcript, or
touches the real ``~/.claude``/``~/.codex``/``~/.pi``: every world is a
temp directory with synthetic host configuration, and claude-mem's port is
pinned closed unless a task-owned fake worker is serving on loopback.
"""
import os


def hook_env(home):
    env = {key: value for key, value in os.environ.items()
           if key not in ("TRYPULACION_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_STATE_HOME=str(home / ".local" / "state"))
    return env
