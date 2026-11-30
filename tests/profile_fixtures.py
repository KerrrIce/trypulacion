"""Explicit identities for tests concerned with behavior other than defaults.

Two helpers, one purpose (Publish 5, .docs/specs/publish-5-ci-hermetic.md):
a profile that names no worker and no manager is resolved by looking for a
supported CLI on PATH (claude, codex, pi, jcode — item 2a's detection), and a
clean runner that has none of them (GitHub Actions, ci_like_suite.sh) fails
such a test with "No supported CLI found on PATH". Tests that are not about
the detection name the identities instead; the tests that ARE about it
control PATH themselves.
"""
from agent_harness.config import Config

#: The manager an explicit profile names: the legacy supervisor shape.
EXPLICIT_MANAGER = {"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"}
#: The worker an explicit profile names: the legacy Pi worker keys.
EXPLICIT_WORKER = {"worker_runtime": "pi", "worker_model": "glm-5.3", "worker_effort": "max"}


def explicit_profile(**document):
    """A minimal profile document for a hand-written config.json: the
    documented defaults plus the manager and worker named explicitly, with
    `document` layered on top (a key it sets wins, so a test keeps control of
    every value it asserts a source for). Plain data — the caller dumps it:

        (home / "config.json").write_text(json.dumps(explicit_profile()))

    Use :class:`LegacyConfig` instead when the test builds its Config in
    memory or needs the full document `Config.save` writes.
    """
    profile = {"profile": "manager", "supervisor": dict(EXPLICIT_MANAGER), **EXPLICIT_WORKER}
    profile.update(document)
    return profile


class LegacyConfig(Config):
    def __init__(self, **overrides):
        values = {
            "supervisor": {"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
            "failover": {"provider": "codex", "model": "gpt-6-sol", "effort": "high"},
            "worker_runtime": "pi", "worker_provider": "zai", "worker_model": "glm-5.3",
            "worker_effort": "max", "wake_probe_provider": "zai", "wake_probe_model": "glm-5.3",
            "review_backend": "pi",
            "wake_probe_effort": "low", "ocr_model": "glm-5.3", "ocr_effort": "high",
            "claude_metadata_probe_model": "claude-haiku-4-5-20251001",
            "claude_metadata_probe_effort": "low",
        }
        values.update(overrides)
        super().__init__(**values)
