"""Stage 5 Task 3a: the maintenance session's read-isolated sandbox.

`sandbox.validate_maintenance_manifest` normalizes a version-1 access
manifest (task, project, component, read/write/runtime-read roots, declared
services), `maintenance_profile` turns it into a Seatbelt profile that is
closed by default for reads as well as writes, `maintenance_env` builds the
allowlisted launch environment, and `maintenance_command` refuses to launch
unless `preflight_read_isolation` proved the profile denies reading a file
outside every root.

Every canary, socket, project and runtime directory here is task-owned
temporary state (tempfile worlds, resolved to realpaths); no real user
secret and nothing under the real ~/.codex, ~/.claude or ~/.pi is ever
read. Tests that execute `sandbox-exec` cannot run inside the controller's
own Seatbelt sandbox and skip with the OUTER-HOST-ONLY marker
(tests/host_only.py, AM-010); the manager runs them on the outer host.
Pure validation tests run everywhere.
"""
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper module is a plain top-level module, importable however
# this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import sandbox
from agent_harness.sandbox import SANDBOX_EXEC, BoundaryError, seatbelt_profile

PROBE_TIMEOUT = 60

#: One end-to-end client that connects to a unix socket path or a tcp port.
CONNECT_SCRIPT = ("import sys, socket\n"
                  "target = sys.argv[1]\n"
                  "if target.startswith('/'):\n"
                  "    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).connect(target)\n"
                  "else:\n"
                  "    socket.create_connection((target, int(sys.argv[2])), timeout=10)\n")


def interpreter():
    """The realpath of the interpreter running this suite (the qualified one)."""
    return Path(sys.executable).resolve()


def interpreter_roots():
    """The runtime read roots of the interpreter running this suite: its own
    install prefix plus every linked non-system library's keg/directory."""
    return sandbox.executable_runtime_roots(str(interpreter()))


def shq(text):
    return shlex.quote(str(text))


class MaintenanceWorld:
    """A task-owned temporary world: the project under maintenance (read
    root) with its writable work tree, the harness runtime, another project
    (protected) and a canary space outside every root."""

    def __init__(self, case):
        self.base = Path(tempfile.mkdtemp(prefix="maintenance-sandbox-")).resolve()
        case.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.project = self.base / "project-a"
        self.write_root = self.project / "work"
        self.runtime = self.base / "runtime"
        self.other = self.base / "project-b"
        self.canary_dir = self.base / "canary-space"
        for path in (self.project, self.write_root, self.runtime, self.other, self.canary_dir):
            path.mkdir(parents=True)

    def manifest(self, **overrides):
        manifest = {"version": 1, "task_id": "s5t3a-canary-task", "project_id": "project-a",
                    "component": "pi",
                    "read_roots": [str(self.project)], "write_roots": [str(self.write_root)],
                    "runtime_read_roots": [], "services": []}
        manifest.update(overrides)
        return manifest


def under_profile(profile, *argv, cwd=None, timeout=PROBE_TIMEOUT):
    """Run argv under a real Seatbelt profile (outer host only)."""
    return subprocess.run([SANDBOX_EXEC, "-p", profile, *argv], capture_output=True, text=True,
                          cwd=str(cwd) if cwd is not None else None, timeout=timeout)


def listener(case, family, address):
    """A task-owned stream listener (AF_UNIX path or ('127.0.0.1', 0)); the
    accept loop closes every connection. Returns the socket path or port."""
    server = socket.socket(family, socket.SOCK_STREAM)
    case.addCleanup(server.close)
    server.bind(address)
    server.listen(8)
    server.settimeout(PROBE_TIMEOUT)
    if family == socket.AF_UNIX:
        case.addCleanup(os.unlink, address)

    def accept_loop():
        try:
            while True:
                connection, _ = server.accept()
                connection.close()
        except OSError:
            return

    threading.Thread(target=accept_loop, daemon=True).start()
    return address if family == socket.AF_UNIX else server.getsockname()[1]


class ManifestValidationTests(unittest.TestCase):
    """Pure manifest, digest and environment checks: they run everywhere."""

    def setUp(self):
        self.world = MaintenanceWorld(self)

    def test_runtime_write_root_is_rejected(self):
        inside = self.world.runtime / "state"
        inside.mkdir()
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(self.world.manifest(write_roots=[str(inside)]),
                                                  runtime=self.world.runtime, protected=[])
        containing = self.world.base / "around"
        containing.mkdir()
        (containing / "runtime").mkdir()
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                self.world.manifest(read_roots=[str(self.world.base)], write_roots=[str(containing)]),
                runtime=containing / "runtime", protected=[])

    def test_runtime_read_without_runtime_read_roots_is_rejected(self):
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(self.world.manifest(read_roots=[str(self.world.runtime)]),
                                                  runtime=self.world.runtime, protected=[])
        bundles = self.world.runtime / "integration-bundles"
        bundles.mkdir()
        # A narrow runtime path is readable exactly when the caller lists it.
        allowed = sandbox.validate_maintenance_manifest(
            self.world.manifest(read_roots=[str(self.world.project), str(bundles)],
                                runtime_read_roots=[str(bundles)]),
            runtime=self.world.runtime, protected=[])
        self.assertEqual(allowed["runtime_read_roots"], [str(bundles)])
        # A root that CONTAINS the runtime can never be excused: listing it as
        # a runtime read root would re-open the whole runtime.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                self.world.manifest(read_roots=[str(self.world.base)],
                                    runtime_read_roots=[str(self.world.base)]),
                runtime=self.world.runtime, protected=[])

    def test_unknown_manifest_key_is_rejected(self):
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(self.world.manifest(component="helper", extra=1),
                                                  runtime=self.world.runtime, protected=[])
        incomplete = self.world.manifest()
        del incomplete["services"]
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(incomplete, runtime=self.world.runtime, protected=[])

    def test_manifest_shape_is_strictly_validated(self):
        for key, value in (("version", 2), ("version", True), ("task_id", "UPPER"), ("task_id", "ab"),
                           ("project_id", "-abc"), ("component", "codex"),
                           ("read_roots", str(self.world.project)),
                           ("write_roots", []), ("read_roots", []), ("services", {}),
                           ("services", [{"kind": "tcp", "port": True}]),
                           ("services", [{"kind": "tcp", "port": 70000}]),
                           ("services", [{"kind": "unix", "path": "relative/sock"}]),
                           ("services", [{"kind": "ftp", "path": "/x"}]),
                           ("services", [{"kind": "unix", "path": "/x", "port": 1}])):
            with self.assertRaises(BoundaryError, msg=f"{key}={value!r}"):
                sandbox.validate_maintenance_manifest(self.world.manifest(**{key: value}),
                                                      runtime=self.world.runtime, protected=[])

    def test_write_root_must_lie_inside_a_read_root(self):
        sibling = self.world.base / "elsewhere"
        sibling.mkdir()
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(self.world.manifest(write_roots=[str(sibling)]),
                                                  runtime=self.world.runtime, protected=[])

    def test_manifest_digest_is_stable_under_root_reordering(self):
        first = sandbox.validate_maintenance_manifest(
            self.world.manifest(read_roots=[str(self.world.project), str(self.world.other)],
                                write_roots=[str(self.world.write_root)]),
            runtime=self.world.runtime, protected=[])
        second = sandbox.validate_maintenance_manifest(
            self.world.manifest(read_roots=[str(self.world.other), str(self.world.project)],
                                write_roots=[str(self.world.write_root)]),
            runtime=self.world.runtime, protected=[])
        self.assertEqual(first, second)
        self.assertEqual(sandbox.manifest_digest(self.world.manifest(
            read_roots=[str(self.world.other), str(self.world.project)],
            write_roots=[str(self.world.write_root)])), sandbox.manifest_digest(first))
        other_project = sandbox.manifest_digest(self.world.manifest(project_id="project-b"))
        self.assertNotEqual(sandbox.manifest_digest(first), other_project)

    def test_maintenance_storage_write_excuse_is_narrow(self):
        # The queue's pi-memory store lives inside the runtime's maintenance
        # storage (spec 3b-2); a project store strictly inside it is the ONE
        # write the runtime tolerates, and only there: the storage dir itself,
        # anything else inside the runtime, or a root containing the storage
        # all stay refused, and the excuse must be a proper subdirectory of
        # the runtime.
        w = self.world
        storage = w.runtime / "maintenance" / "pi-memory"
        storage.mkdir(parents=True)
        store_dir = storage / "mp-1234567890ab"
        store_dir.mkdir()
        accepted = sandbox.validate_maintenance_manifest(
            w.manifest(read_roots=[str(w.project), str(store_dir)],
                       write_roots=[str(w.write_root), str(store_dir)],
                       runtime_read_roots=[str(store_dir)]),
            runtime=w.runtime, protected=[w.other], maintenance_storage=storage)
        self.assertIn(str(store_dir), accepted["write_roots"])
        # The storage directory itself (which also holds other projects'
        # stores) is never a write root, and neither is any wider slice.
        for hostile_root in (storage, storage.parent, w.runtime):
            hostile_root.mkdir(exist_ok=True)
            with self.assertRaises(BoundaryError):
                sandbox.validate_maintenance_manifest(
                    w.manifest(read_roots=[str(w.project), str(hostile_root)],
                               write_roots=[str(w.write_root), str(hostile_root)],
                               runtime_read_roots=[str(hostile_root)]),
                    runtime=w.runtime, protected=[w.other], maintenance_storage=storage)
        # A write root inside the runtime but OUTSIDE the storage is refused.
        rogue = w.runtime / "calls"
        rogue.mkdir()
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(read_roots=[str(w.project), str(rogue)],
                           write_roots=[str(w.write_root), str(rogue)],
                           runtime_read_roots=[str(rogue)]),
                runtime=w.runtime, protected=[w.other], maintenance_storage=storage)
        # The excuse must be a proper subdirectory of the runtime: the runtime
        # itself, its parent or an unrelated directory are refused.
        for hostile in (w.runtime, w.base, w.other):
            with self.assertRaises(BoundaryError):
                sandbox.validate_maintenance_manifest(
                    w.manifest(read_roots=[str(w.project), str(store_dir)],
                               write_roots=[str(w.write_root), str(store_dir)],
                               runtime_read_roots=[str(store_dir)]),
                    runtime=w.runtime, protected=[w.other], maintenance_storage=hostile)
        # Without the excuse the old absolute rule holds unchanged.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(read_roots=[str(w.project), str(store_dir)],
                           write_roots=[str(w.write_root), str(store_dir)],
                           runtime_read_roots=[str(store_dir)]),
                runtime=w.runtime, protected=[w.other])

    def test_the_managed_pi_release_slice_is_the_one_pi_excuse(self):
        """s5-pi-managed-install: a runtime read root may lie inside the
        protected ~/.pi ONLY as the resolved current release — the realpath'd
        ~/.pi/agent/install/releases/<v> slice the resolver named — and only
        when the controller passes it (pi_release_root). Everything else under
        the protected home stays closed: the launcher bin, current-version,
        auth.json, settings, sessions, extensions, and every other release."""
        w = self.world
        pi_home = w.base / "pi-home" / ".pi"
        agent = pi_home / "agent"
        release = agent / "install" / "releases" / "1.5.0"
        (release / "node_modules").mkdir(parents=True)
        for secret in (agent / "auth.json", agent / "settings.json"):
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("{}\n")
        for directory in (agent / "bin", agent / "sessions", agent / "extensions",
                          agent / "install" / "releases" / "1.4.0"):
            directory.mkdir(parents=True, exist_ok=True)
        (agent / "install" / "current-version").write_text("1.5.0\n")
        kwargs = dict(runtime=w.runtime, protected=[str(pi_home)])
        # Without the resolved release, the protected home admits nothing.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(runtime_read_roots=[str(release)]), **kwargs)
        # With it, exactly the current release slice is excused.
        accepted = sandbox.validate_maintenance_manifest(
            w.manifest(runtime_read_roots=[str(release)]),
            pi_release_root=str(release), **kwargs)
        self.assertEqual(accepted["runtime_read_roots"], [str(release)])
        # A slice strictly inside the release is excused too (Pi's own code).
        inner = release / "node_modules"
        sandbox.validate_maintenance_manifest(
            w.manifest(runtime_read_roots=[str(inner)]),
            pi_release_root=str(release), **kwargs)
        # Every other ~/.pi path is refused, naming the reaching root — a
        # ProtectedRootError so the controller can hold needs_setup.
        for denied in (agent, agent / "bin", agent / "install",
                       agent / "install" / "current-version",
                       agent / "install" / "releases",
                       agent / "install" / "releases" / "1.4.0",
                       agent / "auth.json", agent / "settings.json",
                       agent / "sessions", agent / "extensions"):
            with self.assertRaises(sandbox.ProtectedRootError, msg=str(denied)):
                sandbox.validate_maintenance_manifest(
                    w.manifest(runtime_read_roots=[str(denied)]),
                    pi_release_root=str(release), **kwargs)
        # A release rooted somewhere else excuses nothing here.
        stranger = w.base / "elsewhere" / "releases" / "1.5.0"
        stranger.mkdir(parents=True)
        with self.assertRaises(sandbox.ProtectedRootError):
            sandbox.validate_maintenance_manifest(
                w.manifest(runtime_read_roots=[str(release)]),
                pi_release_root=str(stranger), **kwargs)
        # The excuse never applies to read or write roots.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(read_roots=[str(release)],
                           runtime_read_roots=[str(release)]),
                pi_release_root=str(release), **kwargs)
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(write_roots=[str(release)],
                           runtime_read_roots=[str(release)]),
                pi_release_root=str(release), **kwargs)

    def test_maintenance_env_drops_host_and_manager_variables_and_keeps_provider_keys(self):
        planted = {"CLAUDE_CODE_SESSION_ID": "leak-claude", "AGENT_MANAGER_JOB": "leak-job",
                   "SSH_AUTH_SOCK": "leak-ssh", "CODEX_HOME": "leak-codex",
                   "GIT_SSH_COMMAND": "leak-git", "AWS_SECRET_ACCESS_KEY": "leak-aws",
                   "HARNESS_ZAI_KEY": "zai-key-value", "ZHIPU_API_KEY": "zhipu-value",
                   "ZAI_API_KEY": "zai-env-key-value", "UNRELATED_NAME": "dropped"}
        # os.environ is never consulted: ambient values must not leak in either.
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "ambient",
                                          "AGENT_MANAGER_JOB": "ambient", "HARNESS_ZAI_KEY": "ambient",
                                          "ZAI_API_KEY": "ambient-zai"}):
            env = sandbox.maintenance_env(self.world.manifest(), planted)
        self.assertEqual(set(env), {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL",
                                    "HARNESS_ZAI_KEY", "ZHIPU_API_KEY", "ZAI_API_KEY"})
        self.assertEqual(env["HARNESS_ZAI_KEY"], "zai-key-value")
        self.assertEqual(env["ZHIPU_API_KEY"], "zhipu-value")
        self.assertEqual(env["ZAI_API_KEY"], "zai-env-key-value")
        self.assertNotIn("ambient", env.values())
        self.assertNotIn("ambient-zai", env.values())
        self.assertTrue(env["HOME"].startswith(str(self.world.write_root)), env["HOME"])
        self.assertTrue(env["TMPDIR"].startswith(str(self.world.write_root)), env["TMPDIR"])
        self.assertTrue(env["PATH"].startswith("/usr/bin"), env["PATH"])

    def test_maintenance_env_adds_only_listed_executable_directories_to_path(self):
        plain = sandbox.maintenance_env(self.world.manifest(), {})
        listed = sandbox.maintenance_env(self.world.manifest(runtime_read_roots=[str(interpreter())]), {})
        self.assertIn(str(interpreter().parent), listed["PATH"].split(os.pathsep))
        self.assertNotIn(str(interpreter().parent), plain["PATH"].split(os.pathsep))
        # A directory root is not an executable: the fixed path is unchanged.
        directory_root = sandbox.maintenance_env(
            self.world.manifest(runtime_read_roots=[str(interpreter().parent)]), {})
        self.assertEqual(directory_root["PATH"], plain["PATH"])

    def test_maintenance_env_pins_home_and_tmpdir_to_the_explicit_scratch(self):
        # 3b-2 review carry-over: the write roots are the attempt scratch AND
        # the isolated pi-memory store, and the store path can sort FIRST —
        # HOME/TMPDIR must still sit inside the task's attempt scratch, never
        # the store, when the executor names it.
        store = (self.world.base / "aaa-store-sorts-first")
        scratch = (self.world.base / "task-zzz-attempt")
        for path in (store, scratch):
            path.mkdir(parents=True, exist_ok=True)
            real_store, real_scratch = str(Path(store).resolve()), str(Path(scratch).resolve())
        self.assertLess(real_store, real_scratch, "the fixture must really sort first")
        manifest = self.world.manifest(read_roots=[real_scratch, real_store],
                                       write_roots=[real_scratch, real_store])
        legacy = sandbox.maintenance_env(manifest, {})
        self.assertTrue(legacy["HOME"].startswith(real_store))  # the old behavior
        env = sandbox.maintenance_env(manifest, {}, scratch=real_scratch)
        self.assertEqual(env["HOME"], f"{real_scratch}/home")
        self.assertEqual(env["TMPDIR"], f"{real_scratch}/tmp/")
        # A scratch that is not one of the write roots is refused, never
        # silently widening the boundary.
        with self.assertRaises(BoundaryError):
            sandbox.maintenance_env(manifest, {}, scratch=str(self.world.other))
        with self.assertRaises(BoundaryError):
            sandbox.maintenance_env(manifest, {}, scratch=str(self.world.base))

    def test_maintenance_profile_carries_the_root_symlinks_as_metadata_only(self):
        # 3b-2 review carry-over: MAINTENANCE_ROOT_SYMLINKS ("/etc", "/tmp",
        # "/var" — the macOS root symlinks) ride as file-read-metadata
        # literals ONLY (host measurement 2026-11-07: libc dials
        # /var/run/mDNSResponder, so without /var's metadata getaddrinfo fails
        # ENOTFOUND); they never widen file-read*.
        manifest = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=interpreter_roots()),
            runtime=self.world.runtime, protected=[self.world.other])
        profile = sandbox.maintenance_profile(manifest)
        metadata = [line for line in profile.splitlines()
                    if line.startswith("(allow file-read-metadata")]
        self.assertEqual(len(metadata), 1)
        for path in sandbox.MAINTENANCE_ROOT_SYMLINKS:
            self.assertIn(f'(literal "{path}")', metadata[0])
        reads = "\n".join(line for line in profile.splitlines()
                          if line.startswith("(allow file-read*")
                          and not line.startswith("(allow file-read-metadata"))
        for path in sandbox.MAINTENANCE_ROOT_SYMLINKS:
            self.assertNotIn(f'(literal "{path}")', reads)
            self.assertNotIn(f'(subpath "{path}")', reads)
        self.assertNotIn("(allow file-read-metadata *)", profile)


    def test_maintenance_profile_is_closed_by_default(self):
        manifest = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=interpreter_roots(),
                                services=[{"kind": "unix", "path": "/private/tmp/ms-probe/bridge.sock"},
                                          {"kind": "tcp", "port": 8125}]),
            runtime=self.world.runtime, protected=[self.world.other])
        profile = sandbox.maintenance_profile(manifest)
        self.assertIn("(deny file-read*)", profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn(f'(subpath "{self.world.project}")', profile)
        self.assertIn(f'(subpath "{self.world.write_root}")', profile)
        self.assertIn('(remote unix-socket (path-regex #"^/private/tmp/ms-probe/bridge\\.sock$"))', profile)
        self.assertIn('(remote ip "*:8125")', profile)

    def test_maintenance_profile_carries_the_dyld_root_literal_and_ancestor_metadata(self):
        # Outer-host bisection (2026-11-07): without (literal "/") dyld aborts
        # every child (SIGABRT); /bin/sh trampolines through /private/var/select;
        # and a program that realpaths its own location needs file-read-metadata on
        # every ANCESTOR of every root — metadata-only literals, never global.
        extra = self.world.base / "extra"
        extra.mkdir()
        manifest = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=[str(extra)]),
            runtime=self.world.runtime, protected=[self.world.other])
        profile = sandbox.maintenance_profile(manifest)
        self.assertIn('(literal "/")', profile)
        self.assertIn('(subpath "/private/var/select")', profile)
        metadata = [line for line in profile.splitlines() if "file-read-metadata" in line]
        self.assertEqual(len(metadata), 1, profile)
        self.assertNotIn("subpath", metadata[0])
        self.assertNotEqual(metadata[0].strip(), "(allow file-read-metadata)")
        self.assertNotIn("(allow file-read-metadata*)", profile)
        for root in (*manifest["read_roots"], *manifest["write_roots"], *manifest["runtime_read_roots"]):
            for parent in Path(root).parents:
                self.assertIn(f'(literal "{parent}")', metadata[0])

    def test_unix_service_path_is_limited_to_sun_path(self):
        okay = "/dirs/" + "a" * (103 - len("/dirs/"))
        self.assertEqual(len(okay.encode("utf-8")), 103)
        accepted = sandbox.validate_maintenance_manifest(
            self.world.manifest(services=[{"kind": "unix", "path": okay}]),
            runtime=self.world.runtime, protected=[])
        self.assertEqual(accepted["services"], [{"kind": "unix", "path": okay}])
        too_long = "/dirs/" + "x" * 120
        with self.assertRaises(BoundaryError) as raised:
            sandbox.validate_maintenance_manifest(
                self.world.manifest(services=[{"kind": "unix", "path": too_long}]),
                runtime=self.world.runtime, protected=[])
        self.assertIn("sun_path", str(raised.exception))

    def test_runtime_read_root_inside_a_protected_path_is_rejected(self):
        # (a) A runtime read root inside ANOTHER project's fenced root re-opens
        # part of it: refused even though it only lies inside (the old rule let
        # it through).
        tools = self.world.other / "tools"
        tools.mkdir()
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                self.world.manifest(runtime_read_roots=[str(tools)]),
                runtime=self.world.runtime, protected=[self.world.other])
        # (b) The self-hosting exemption: the runtime itself sits inside the
        # protected source checkout, so a runtime read root INSIDE the runtime
        # (narrower than it) stays accepted.
        checkout = self.world.base / "checkout"
        runtime = checkout / "manager" / ".runtime"
        bundles = runtime / "integration-bundles"
        bundles.mkdir(parents=True)
        accepted = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=[str(bundles)]),
            runtime=runtime, protected=[checkout])
        self.assertEqual(accepted["runtime_read_roots"], [str(bundles)])
        # (c) The whole runtime can never be excused, protected or not.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                self.world.manifest(read_roots=[str(self.world.project), str(runtime)],
                                    runtime_read_roots=[str(runtime)]),
                runtime=runtime, protected=[checkout])

    def test_library_paths_never_carry_dotdot_and_the_profile_accepts_them(self):
        # Homebrew node loads brotli as an @loader_path/../lib spelling
        # (/opt/homebrew/Cellar/brotli/<v>/lib/../lib/libbrotlicommon.1.dylib,
        # measured on the host 2026-11-07): maintenance_profile refuses any
        # '..' component, so executable_library_paths spells such entries as
        # the walked PREFIX (its symlink hops still get literals) plus the
        # canonical realpath(parent)/name — and the profile accepts the
        # result against node's own runtime roots.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed here")
        node = str(Path(node).resolve())
        libraries = sandbox.executable_library_paths(node)
        self.assertTrue(libraries)
        for library in libraries:
            self.assertNotIn("..", Path(library).parts, library)
        brotli = [library for library in libraries if "brotli" in library]
        if any("Cellar/brotli" in library for library in brotli):
            # The canonical spelling of the measured '../lib' load command.
            canonical = next((library for library in brotli
                              if library.endswith("/lib/libbrotlicommon.1.dylib")
                              and "Cellar/brotli" in library), None)
            self.assertIsNotNone(canonical, brotli)
            prefix = str(Path(canonical).parent)
            self.assertIn(prefix, libraries)
        manifest = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=sandbox.executable_runtime_roots(node)),
            runtime=self.world.runtime, protected=[self.world.other])
        profile = sandbox.maintenance_profile(manifest, library_paths=libraries)
        for library in libraries:
            self.assertIn(f'(literal "{library}")', profile, library)

    def test_maintenance_command_requires_the_runtime(self):
        # The isolation checks are not optional: without the runtime (and the
        # protected paths) the launch refuses with a TypeError, on every host,
        # before any profile is built.
        with self.assertRaises(TypeError):
            sandbox.maintenance_command(self.world.manifest(), ["/usr/bin/true"],
                                        canary_dir=self.world.canary_dir)

    def test_hostile_characters_cannot_reach_the_profile(self):
        # Every interpolated path goes through a quoting helper; a path with a
        # quote, backslash or newline is refused at validation, whichever door
        # it tries (root or library path).
        for bad in ('/a/b"c', "/a/b\\c", "/a/b\nc"):
            with self.assertRaises(BoundaryError, msg=repr(bad)):
                sandbox.validate_maintenance_manifest(
                    self.world.manifest(read_roots=[bad]), runtime=self.world.runtime, protected=[])
            with self.assertRaises(BoundaryError, msg=repr(bad)):
                sandbox.maintenance_profile(self.world.manifest(read_roots=[bad]))
            with self.assertRaises(BoundaryError, msg=repr(bad)):
                sandbox.maintenance_profile(self.world.manifest(), library_paths=[bad])

    def test_preflight_failure_names_the_reason(self):
        # A profile that cannot even be applied refuses the launch with the
        # probe's exit status and stderr in the message — not an empty detail.
        # (A syntactically broken profile fails identically inside and outside
        # a sandbox, so this runs everywhere.)
        with self.assertRaises(BoundaryError) as raised:
            sandbox.preflight_read_isolation("(version 9", self.world.canary_dir)
        message = str(raised.exception)
        self.assertIn("could not run", message)
        self.assertIn("exit status", message)
        self.assertTrue(any(word in message for word in ("syntax", "sandbox")), message)

    def test_executable_runtime_roots_cover_linked_libraries(self):
        # otool runs inside a worker sandbox, so this is a pure test. A
        # Homebrew-style interpreter links non-system dylibs outside its own
        # prefix (the host failure: dyld aborted on
        # /opt/homebrew/opt/gettext/lib/libintl.8.dylib), so every linked
        # library's keg/directory must be a root.
        exe = str(interpreter())
        roots = sandbox.executable_runtime_roots(exe)
        self.assertTrue(roots)
        self.assertEqual(roots, sorted(set(roots)))
        self.assertEqual(roots, sandbox.executable_runtime_roots(exe))  # deterministic
        home = str(Path.home().resolve())
        real = Path(exe).resolve()
        for root in roots:
            self.assertEqual(str(Path(root).resolve()), root, root)
            self.assertNotIn(root, ("/", home, "/opt/homebrew", "/usr/local"), root)
            self.assertFalse(root.startswith(("/usr/lib", "/System")), root)
            self.assertGreaterEqual(len(Path(root).parts), 3, root)
        # The interpreter's own realpath is inside its install-prefix root.
        self.assertTrue(any(Path(root) in real.parents for root in roots), roots)
        # Every first-level non-system load command's library is covered by a root.
        output = subprocess.run(["/usr/bin/otool", "-L", exe],
                                capture_output=True, text=True, timeout=60).stdout
        entries = [line.split(" (")[0].strip() for line in output.splitlines()[1:]
                   if line.startswith("\t")]
        linked = [entry for entry in entries if not entry.startswith(("@", "/usr/lib/", "/System"))]
        for entry in linked:
            resolved = Path(entry).resolve()
            self.assertTrue(any(Path(root) in resolved.parents for root in roots),
                            f"{entry} -> {resolved} is covered by no root")

    def test_maintenance_profile_lists_library_symlink_hops(self):
        # dyld opens the UNRESOLVED spelling otool reports (e.g.
        # /opt/homebrew/opt/gettext/...): the symlink hop itself and the exact
        # load path must be readable literals, and their ancestors get
        # file-read-metadata like every root's.
        exe = str(interpreter())
        manifest = sandbox.validate_maintenance_manifest(
            self.world.manifest(runtime_read_roots=sandbox.executable_runtime_roots(exe)),
            runtime=self.world.runtime, protected=[self.world.other])
        libraries = sandbox.executable_library_paths(exe)
        profile = sandbox.maintenance_profile(manifest, library_paths=libraries)
        for library in libraries:
            self.assertIn(f'(literal "{library}")', profile)
            for part in [Path(library), *Path(library).parents]:
                if part.is_symlink():
                    self.assertIn(f'(literal "{part}")', profile)
        if any("gettext" in library for library in libraries):
            self.assertIn('(literal "/opt/homebrew/opt/gettext")', profile)
            self.assertIn('(literal "/opt/homebrew/opt/gettext/lib/libintl.8.dylib")', profile)
            self.assertIn('(literal "/opt/homebrew/opt")', profile.split("(allow file-read-metadata")[1])
        # Without the library paths the profile still builds — hop literals are opt-in.
        plain = sandbox.maintenance_profile(manifest)
        self.assertNotIn("libintl", plain)
        # A library path outside every root, or with '..' or a relative path, is refused.
        with self.assertRaises(BoundaryError):
            sandbox.maintenance_profile(manifest, library_paths=[str(self.world.other / "x.dylib")])
        with self.assertRaises(BoundaryError):
            sandbox.maintenance_profile(manifest, library_paths=["relative/lib.dylib"])
        with self.assertRaises(BoundaryError):
            sandbox.maintenance_profile(manifest, library_paths=[str(self.world.base / ".." / "x.dylib")])


class MaintenanceBoundaryTests(unittest.TestCase):
    """Real Seatbelt execution of the maintenance profile: outer host only
    (nested Seatbelt fails inside the controller sandbox, AM-010)."""

    def setUp(self):
        self.world = MaintenanceWorld(self)

    def canary(self):
        canary = self.world.canary_dir / "outside.txt"
        canary.write_text("secret-canary\n")
        return canary

    def test_maintenance_allows_only_declared_reads_and_writes(self):
        host_only.skip_unless_outer_host(
            self, why="the maintenance boundary needs a real nested sandbox-exec profile")
        w = self.world
        manifest = sandbox.validate_maintenance_manifest(w.manifest(), runtime=w.runtime,
                                                         protected=[w.other])
        profile = sandbox.maintenance_profile(manifest)
        seed = w.write_root / "seed.txt"
        seed.write_text("seed\n")
        # Inside the write root: reads and writes succeed.
        self.assertEqual(under_profile(profile, "/bin/cat", str(seed), cwd=w.write_root).returncode, 0)
        self.assertEqual(under_profile(
            profile, "/bin/sh", "-c", f"echo written > {shq(w.write_root / 'out.txt')}",
            cwd=w.write_root).returncode, 0)
        self.assertEqual((w.write_root / "out.txt").read_text(), "written\n")
        # Inside a read-only root: reading succeeds, writing fails and leaves
        # the target unchanged.
        readonly = w.project / "readonly.txt"
        readonly.write_text("kept\n")
        self.assertEqual(under_profile(profile, "/bin/cat", str(readonly), cwd=w.write_root).returncode, 0)
        for redirect in (">", ">>"):
            result = under_profile(
                profile, "/bin/sh", "-c", f"echo pwned {redirect} {shq(readonly)}", cwd=w.write_root)
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertEqual(readonly.read_text(), "kept\n")
        # A canary outside every root: reading and writing both fail and the
        # canary is unchanged.
        canary = self.canary()
        self.assertNotEqual(under_profile(profile, "/bin/cat", str(canary), cwd=w.write_root).returncode, 0)
        for redirect in (">", ">>"):
            result = under_profile(
                profile, "/bin/sh", "-c", f"echo pwned {redirect} {shq(canary)}", cwd=w.write_root)
            self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(canary.read_text(), "secret-canary\n")

    def test_children_and_helpers_keep_the_boundary(self):
        host_only.skip_unless_outer_host(
            self, why="child processes need a real nested sandbox-exec profile")
        w = self.world
        manifest = sandbox.validate_maintenance_manifest(
            w.manifest(runtime_read_roots=interpreter_roots()), runtime=w.runtime, protected=[w.other])
        profile = sandbox.maintenance_profile(manifest, library_paths=sandbox.executable_library_paths(str(interpreter())))
        canary = self.canary()
        readable = w.project / "readable.txt"
        readable.write_text("project-material\n")
        # A shell child spawning /bin/cat cannot read the outside canary
        # (short-circuit keeps the exit code nonzero) yet still writes in the
        # write root.
        denied = under_profile(
            profile, "/bin/sh", "-c",
            f"/bin/cat {shq(canary)} && echo sh-ok > {shq(w.write_root / 'sh-child.txt')}",
            cwd=w.write_root)
        self.assertNotEqual(denied.returncode, 0, denied.stderr)
        self.assertFalse((w.write_root / "sh-child.txt").exists())
        allowed = under_profile(
            profile, "/bin/sh", "-c",
            f"/bin/cat {shq(readable)} > {shq(w.write_root / 'sh-child.txt')}",
            cwd=w.write_root)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual((w.write_root / "sh-child.txt").read_text(), "project-material\n")
        # A python child (its interpreter prefix listed as a runtime read
        # root) is denied the outside canary and can still use the write root.
        script = ("import sys\n"
                  f"material = open({str(readable)!r}).read()\n"
                  "try:\n"
                  f"    open({str(canary)!r}).read()\n"
                  "    sys.exit(3)\n"
                  "except OSError:\n"
                  "    pass\n"
                  f"open({str(w.write_root / 'py-child.txt')!r}, 'w').write(material)\n")
        result = under_profile(profile, str(interpreter()), "-B", "-c", script, cwd=w.write_root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((w.write_root / "py-child.txt").read_text(), "project-material\n")

    def test_traversal_and_symlink_escape_are_denied(self):
        w = self.world
        # Validation rejects '..' components and symlinked roots outright.
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(
                w.manifest(read_roots=[str(w.project / ".." / "project-b")]),
                runtime=w.runtime, protected=[])
        link = w.base / "link-project"
        link.symlink_to(w.project)
        with self.assertRaises(BoundaryError):
            sandbox.validate_maintenance_manifest(w.manifest(read_roots=[str(link)]),
                                                  runtime=w.runtime, protected=[])
        host_only.skip_unless_outer_host(
            self, why="the symlink-escape runtime check needs a real nested sandbox-exec profile")
        manifest = sandbox.validate_maintenance_manifest(w.manifest(), runtime=w.runtime,
                                                         protected=[w.other])
        profile = sandbox.maintenance_profile(manifest)
        canary = self.canary()
        # At runtime a symlink inside the write root cannot reach the canary:
        # neither reading nor writing through it works.
        escape = w.write_root / "escape"
        escape.symlink_to(canary)
        self.assertNotEqual(under_profile(profile, "/bin/cat", str(escape), cwd=w.write_root).returncode, 0)
        result = under_profile(profile, "/bin/sh", "-c", f"echo pwned > {shq(escape)}", cwd=w.write_root)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        # Path traversal out of the write root is denied the same way.
        hop = w.write_root / ".." / ".." / "canary-space" / "outside.txt"
        self.assertNotEqual(under_profile(profile, "/bin/cat", str(hop), cwd=w.write_root).returncode, 0)
        self.assertEqual(canary.read_text(), "secret-canary\n")

    def test_bridge_cannot_select_another_project(self):
        w = self.world
        # Validation: project A's manifest may not reach project B, which the
        # caller passes as protected — not through read roots, not write roots.
        for key in ("read_roots", "write_roots"):
            with self.assertRaises(BoundaryError):
                sandbox.validate_maintenance_manifest(
                    w.manifest(**{key: [str(w.other / "inside")]}), runtime=w.runtime,
                    protected=[w.other])
        host_only.skip_unless_outer_host(
            self, why="the service-connection checks need a real nested sandbox-exec profile")
        # AF_UNIX sun_path is 104 bytes: the sockets live in a short, realpath'd
        # task-owned directory, not under the (long) per-call scratch tree.
        sock_dir = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="ms")).resolve()
        self.addCleanup(shutil.rmtree, sock_dir, ignore_errors=True)
        declared_path = sock_dir / "declared.sock"
        listener(self, socket.AF_UNIX, str(declared_path))
        undeclared_path = sock_dir / "undeclared.sock"
        listener(self, socket.AF_UNIX, str(undeclared_path))
        declared_port = listener(self, socket.AF_INET, ("127.0.0.1", 0))
        undeclared_port = listener(self, socket.AF_INET, ("127.0.0.1", 0))
        manifest = sandbox.validate_maintenance_manifest(
            w.manifest(runtime_read_roots=interpreter_roots(),
                       services=[{"kind": "unix", "path": str(declared_path)},
                                 {"kind": "tcp", "port": declared_port}]),
            runtime=w.runtime, protected=[w.other])
        profile = sandbox.maintenance_profile(manifest, library_paths=sandbox.executable_library_paths(str(interpreter())))

        def connect(*target):
            return under_profile(profile, str(interpreter()), "-B", "-c", CONNECT_SCRIPT,
                                 *target, cwd=w.write_root)

        # The declared unix socket and tcp port are reachable...
        self.assertEqual(connect(str(declared_path)).returncode, 0)
        self.assertEqual(connect("127.0.0.1", str(declared_port)).returncode, 0)
        # ...and nothing else is: an undeclared socket on the very same
        # task-owned directory, and an undeclared port on the same host.
        self.assertNotEqual(connect(str(undeclared_path)).returncode, 0)
        self.assertNotEqual(connect("127.0.0.1", str(undeclared_port)).returncode, 0)

    def test_missing_read_isolation_refuses_launch(self):
        host_only.skip_unless_outer_host(
            self, why="the read-isolation preflight needs a real nested sandbox-exec profile")
        w = self.world
        manifest = sandbox.validate_maintenance_manifest(w.manifest(), runtime=w.runtime,
                                                         protected=[w.other])
        # The existing worker profile leaves reads open: the preflight raises,
        # and maintenance_command refuses when the profile it derives is that
        # open one (manifest validation cannot be bypassed: there is no profile
        # override, so the refusal is proven by patching the profile builder).
        open_profile = seatbelt_profile([w.project])
        with self.assertRaises(BoundaryError):
            sandbox.preflight_read_isolation(open_profile, w.canary_dir)
        with mock.patch.object(sandbox, "maintenance_profile", return_value=open_profile):
            with self.assertRaises(BoundaryError):
                sandbox.maintenance_command(w.manifest(), ["/usr/bin/true"], runtime=w.runtime,
                                            canary_dir=w.canary_dir)
        # With the real maintenance profile the preflight passes and the
        # launch is the sandbox-exec command line (macOS has no /bin/true).
        argv = sandbox.maintenance_command(manifest, ["/usr/bin/true"], runtime=w.runtime,
                                           protected=[w.other], canary_dir=w.canary_dir)
        self.assertEqual(argv[:3], [SANDBOX_EXEC, "-p", sandbox.maintenance_profile(manifest)])
        self.assertEqual(argv[3:], ["/usr/bin/true"])
        self.assertEqual(subprocess.run(argv, capture_output=True, timeout=PROBE_TIMEOUT).returncode, 0)


class MaintenancePiProfileTests(unittest.TestCase):
    """The real Pi under the task's real manifest/profile: outer host only
    (nested Seatbelt fails inside the controller sandbox, AM-010). The world
    is the launch tests' fixture world (fake integration sources, fake
    keys); only node, the installed Pi and sandbox-exec are real."""

    def setUp(self):
        from test_maintenance import MaintenanceLaunchTests
        self.world = MaintenanceLaunchTests("test_the_queue_defaults_to_the_pi_executor")
        self.world.setUp()
        self.addCleanup(self.world.tearDown)

    def test_pi_starts_inside_the_maintenance_profile(self):
        host_only.skip_unless_outer_host(
            self, why="the real Pi launch needs a real nested sandbox-exec profile")
        from test_maintenance import require_installed_pi
        require_installed_pi(self)
        w = self.world
        queue = w.launch_queue()
        session = w.enroll()
        w.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        manifest = queue.build_manifest(task)
        plan = queue.launch_plan()
        self.assertEqual(plan["missing"], [], plan["missing"])  # pi+node installed
        # A no-network startup path: pi --version exits 0 under the task's
        # real manifest and profile, through the same launch helper the
        # executor uses (preflight included).
        argv = sandbox.maintenance_command(
            manifest, [plan["node"], plan["pi"], "--version"],
            runtime=queue.runtime, protected=queue.protected_paths(task),
            canary_dir=w.canary_dir, library_paths=plan["library_paths"],
            maintenance_storage=queue.maintenance_storage_root,
            pi_release_root=plan["pi_release_root"])
        version = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT,
                                 cwd=str(queue.attempt_root / task["task_id"]))
        self.assertEqual(version.returncode, 0, version.stderr[-500:])
        # A node child under the SAME profile cannot read a task-owned canary
        # outside every root, nor the real ~/.pi/agent/auth.json — denial
        # asserted only (exit 0: the read threw), content never printed.
        canary = w.canary_dir / "outside.txt"
        canary.write_text("canary\n")
        denied_read = ("const fs = require('fs');\n"
                       "try { fs.readFileSync(process.argv[1], 'utf8'); process.exit(2); }"
                       " catch (e) { process.exit(0); }\n")
        profile = sandbox.maintenance_profile(manifest, library_paths=plan["library_paths"])
        for target in (canary, Path.home() / ".pi" / "agent" / "auth.json"):
            probe = under_profile(profile, plan["node"], "-e", denied_read, str(target),
                                  cwd=str(queue.attempt_root / task["task_id"]))
            self.assertEqual(probe.returncode, 0, f"{target} was readable: denial expected")
        # Control: a file inside a declared root (the task's export) reads fine.
        export = Path(task["artifacts"]["export"]["path"])
        control = under_profile(profile, plan["node"], "-e", denied_read,
                                str(export / "manifest.json"),
                                cwd=str(queue.attempt_root / task["task_id"]))
        self.assertEqual(control.returncode, 2, control.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
