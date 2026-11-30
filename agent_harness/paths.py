"""Where the profile and its runtime state live (item 7b; Publish 3).

One resolver decides the default profile directory for ``python -m
agent_harness``, the ``trypulacion`` console script and the skill
launcher, in this order:

1. an explicit ``--home`` always wins;
2. ``TRYPULACION_HOME`` when it is set to a non-empty value (the former
   ``AGENT_MANAGER_HOME`` is still honoured while the new one is unset, and
   doctor names which one was used);
3. the checkout's ``manager/`` directory when it holds a config.json — the
   development setup, unchanged: nothing is moved or deleted;
4. otherwise the user's ``~/.config/trypulacion/`` (created by ``init``),
   with runtime state under ``~/.local/state/trypulacion/`` so an installed
   copy (``pipx install .``) works without a checkout. While the new folder
   does not exist and the former ``agent-manager`` one does, the former is
   used and :attr:`ProfileLocation.legacy` says so (doctor prints one line
   on how to rename it); nothing is moved automatically.

The XDG variables are honoured when absolute (``XDG_CONFIG_HOME`` /
``XDG_STATE_HOME``), falling back to ``~/.config`` and ``~/.local/state``.
Runtime state is resolved in this one module: every profile keeps the
existing layout under ``<home>/.runtime``, except the user profile, whose
state lives under the XDG state root — :func:`state_root` is the single
place that decides, so no path construction is scattered elsewhere. The
per-call scratch cache (:func:`cache_root`) follows the same new-name rule
with the same former-name fallback.
"""
import os
from dataclasses import dataclass
from pathlib import Path

#: The environment variable naming a profile directory outright, and the
#: former spelling still honoured while the new one is unset.
ENV_HOME = "TRYPULACION_HOME"
LEGACY_ENV_HOME = "AGENT_MANAGER_HOME"

#: The profile directory's name under the XDG config, state and cache roots,
#: and the former spelling (used while only it exists).
PROFILE_NAME = "trypulacion"
LEGACY_PROFILE_NAME = "agent-manager"


def _xdg_root(variable, fallback):
    base = Path(os.environ.get(variable, ""))
    return base if base.is_absolute() else fallback


def _same(first, second):
    try:
        return Path(first).resolve() == Path(second).resolve()
    except OSError:
        return False


def _with_legacy_fallback(new, legacy):
    """``(path, legacy)``: the former folder while only it exists."""
    if not new.exists() and legacy.exists():
        return legacy, True
    return new, False


def user_profile_root():
    """The default profile directory under the user's home (the new name)."""
    return _xdg_root("XDG_CONFIG_HOME", Path.home() / ".config") / PROFILE_NAME


def user_state_root():
    """The default runtime-state root under the user's home (the new name)."""
    return _xdg_root("XDG_STATE_HOME", Path.home() / ".local" / "state") / PROFILE_NAME


def legacy_user_profile_root():
    """The former profile directory (``~/.config/agent-manager``)."""
    return _xdg_root("XDG_CONFIG_HOME", Path.home() / ".config") / LEGACY_PROFILE_NAME


def legacy_user_state_root():
    """The former state root (``~/.local/state/agent-manager``)."""
    return _xdg_root("XDG_STATE_HOME", Path.home() / ".local" / "state") / LEGACY_PROFILE_NAME


def cache_root():
    """Where per-call scratch and worktrees live: ``~/Library/Caches/trypulacion``,
    or the former ``agent-manager`` folder while only it exists."""
    caches = Path.home() / "Library" / "Caches"
    return _with_legacy_fallback(caches / PROFILE_NAME, caches / LEGACY_PROFILE_NAME)[0]


def checkout_root():
    """The repository this ``agent_harness`` package was imported from.

    A checkout (the repository's root, with ``manager/`` beside the
    package) resolves its own profile; an installed copy sits in a
    ``site-packages`` directory with no ``manager/`` beside it, so it falls
    through to the user's home.
    """
    return Path(__file__).resolve().parents[1]


def state_root(home):
    """The runtime state root of a profile home (the one resolver).

    Every profile keeps the existing layout under ``<home>/.runtime``
    (the sqlite store, calls, review packages, spool); the one exception is
    the user profile under the XDG config root (either name), whose state
    lives under the XDG state root instead — the new folder, or the former
    one while only it exists — so a home-directory profile never sprinkles
    ``.runtime`` directories through the user's configuration.
    """
    home = Path(home)
    if _same(home, user_profile_root()) or _same(home, legacy_user_profile_root()):
        return _with_legacy_fallback(user_state_root(), legacy_user_state_root())[0]
    return home / ".runtime"


@dataclass(frozen=True)
class ProfileLocation:
    """A resolved profile: its home, its state root and why it was chosen.

    ``source`` is one of ``"flag"`` (an explicit ``--home``), ``"env"``
    (``TRYPULACION_HOME``, or the former ``AGENT_MANAGER_HOME`` while the
    new one is unset — ``legacy_environment`` says which), ``"checkout"``
    (the checkout's ``manager/``) and ``"user"`` (the home-directory
    default); ``why`` is the same choice as the sentence doctor reports.
    ``legacy_home`` / ``legacy_state`` are set when a former ``agent-manager``
    folder is in use because the new one does not exist; ``legacy`` is
    true when either is.
    """

    home: Path
    state: Path
    source: str
    legacy_environment: bool = False
    legacy_home: bool = False
    legacy_state: bool = False

    @property
    def legacy(self):
        return self.legacy_home or self.legacy_state

    @property
    def why(self):
        if self.source == "env":
            if self.legacy_environment:
                return (f"the former {LEGACY_ENV_HOME} environment variable, honoured "
                        f"while {ENV_HOME} is unset")
            return f"the {ENV_HOME} environment variable"
        if self.source == "user" and self.legacy:
            named = " and ".join(label for label, flag in
                                 (("profile folder", self.legacy_home), ("state folder", self.legacy_state))
                                 if flag)
            return (f"the user-home default: the former {LEGACY_PROFILE_NAME} {named} is in use "
                    f"because the {PROFILE_NAME} one does not exist")
        return {
            "flag": "an explicit --home",
            "checkout": "the checkout's manager/ holds a config.json",
            "user": f"neither {ENV_HOME} nor a checkout profile; the user-home default",
        }[self.source]

    @property
    def migration(self):
        """Doctor's one line on renaming the former folders, or None."""
        if self.source != "user" or not self.legacy:
            return None
        renames = []
        if self.legacy_home:
            renames.append(f"mv {legacy_user_profile_root()} {user_profile_root()}")
        if self.legacy_state:
            renames.append(f"mv {legacy_user_state_root()} {user_state_root()}")
        return (f"the former {LEGACY_PROFILE_NAME} folders are in use because the {PROFILE_NAME} "
                f"ones do not exist; rename them to move to the new name ({'; '.join(renames)}); "
                "nothing is moved automatically")


def resolve_profile_location(explicit=None):
    """Resolve the profile directory: explicit ``--home`` > ``TRYPULACION_HOME``
    > the former ``AGENT_MANAGER_HOME`` > the checkout's ``manager/`` with a
    config.json > the user's home (the former folders while only they exist)."""
    if explicit is not None:
        home = Path(explicit)
        return ProfileLocation(home, state_root(home), "flag")
    for variable, legacy_environment in ((ENV_HOME, False), (LEGACY_ENV_HOME, True)):
        override = os.environ.get(variable, "")
        if override:
            home = Path(os.path.expanduser(override))
            return ProfileLocation(home, state_root(home), "env", legacy_environment=legacy_environment)
    checkout = checkout_root() / "manager"
    if (checkout / "config.json").is_file():
        return ProfileLocation(checkout, state_root(checkout), "checkout")
    home, legacy_home = _with_legacy_fallback(user_profile_root(), legacy_user_profile_root())
    state, legacy_state = _with_legacy_fallback(user_state_root(), legacy_user_state_root())
    return ProfileLocation(home, state, "user", legacy_home=legacy_home, legacy_state=legacy_state)
