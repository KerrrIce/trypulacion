"""Account usage state shared by the headless engine and folder worker calls.

Z.ai publishes no account endpoint, so the worker's own traffic is its usage
metadata: a completed call or greeting retires a cooldown, and a rejected call
caches one from the reported reset or, failing that, a labelled retry delay.

Since item 4a the worker runtimes span two accounts — pi and jcode share the
one Z.ai account, the codex worker runs on the Codex account — so every
writer and reader of a worker cooldown keys it through :func:`worker_account`
(the runtime's own account), never ``roles.worker.provider`` (which the
roles validation pins to "zai"): a drained Codex call and a drained Z.ai
call each block exactly their own account.
"""


def worker_account(cfg, runtime=None, project_root=None):
    """The quota key of the worker's account: the runtime's own account —
    the one Z.ai account for pi/jcode, the Codex account for the codex worker
    (the adapter's ``quota_provider``). `runtime` names one call's runtime
    (a fallback call may differ from the profile's); the default is the
    effective worker's runtime, resolved through the project's roles when
    `project_root` is given."""
    from .config import effective_roles
    from .runtimes import get
    if runtime is None:
        runtime = effective_roles(cfg, project_root=project_root)["worker"]["runtime"]
    return "zai" if runtime == "ocr" else get(runtime).quota_provider


def fallback_identity(cfg, roles, runtime, role="worker"):
    """Return the role's fallback when it uses a different account."""
    from .runtimes import UnknownRuntime, worker_names
    fallback = (roles.get(role) or {}).get("fallback")
    if not isinstance(fallback, dict) or fallback.get("runtime") not in worker_names():
        return None
    try:
        if worker_account(cfg, fallback["runtime"]) == worker_account(cfg, runtime):
            return None
    except UnknownRuntime:
        return None
    return fallback


def record_exhaustion(store, cfg, provider, exc, now):
    from .runtimes import get, names
    provider = get(provider).quota_provider if provider in names() else provider
    cached = store.meta(f"quota_{provider}", {})
    reset = exc.reset_at or cached.get("blocked_until") or cfg.reset_timestamp(provider) or cached.get("reset_at")
    reset = reset if reset and reset > now else None
    # Unknown limits use a labelled probe delay, never a fabricated reset time.
    delays = {"claude": cfg.claude_retry_seconds, "zai": cfg.worker_retry_seconds}
    retry = reset or now + delays.get(provider, cfg.quota_retry_seconds)
    store.set_meta(f"quota_{provider}", {"reset_at": reset, "blocked_until": retry,
                                         "source": "provider_error" if reset else "retry_backoff"})
    store.event("usage_exhausted", provider=provider, reset_at=reset, retry_at=retry)
    return retry


def retire_cooldown(store, provider):
    """A successful greeting retires a cooldown without inventing a reset."""
    from .runtimes import get, names
    provider = get(provider).quota_provider if provider in names() else provider
    cached = store.meta(f"quota_{provider}", {})
    if cached.get("blocked_until"):
        store.set_meta(f"quota_{provider}", {**cached, "blocked_until": None,
                                             "source": "wake_greeting_accepted"})
        store.event("usage_available", provider=provider)


def worker_blocked_until(store, cfg, now, runtime=None):
    """The cached worker cooldown, if it has not expired yet. The account is
    the one the call will actually run on (item 4a): the given `runtime`'s
    own account — a `--runtime codex` flag start checks the Codex account —
    or, by default, the effective worker's."""
    provider = worker_account(cfg, runtime=runtime)
    blocked = store.meta(f"quota_{provider}", {}).get("blocked_until") or 0
    return blocked if blocked > now else None
