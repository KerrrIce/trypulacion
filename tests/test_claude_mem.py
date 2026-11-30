"""Stage 5 Task 3c: claude-mem as the read-only memory backend.

`agent_harness.memory` owns the controller-side adapter: loopback-only HTTP
to the local claude-mem worker (port found with the plugin's own rule), the
bridge adapter surface (search/read/write), project naming by claude-mem's
own rule, and the reference block the state snapshot carries. Every test
here runs against a task-owned fake worker (stdlib ``http.server`` on
127.0.0.1, random port) or synthetic configuration files: the real worker
is never called (the manager runs the one gated live check on the outer
host) and nothing under ``~/.claude-mem`` is ever written.
"""
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked (the tests.test_worker convention).
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness.config import Config
from test_worker import FolderTestCase, git

try:  # Task 3c adds the module; keep the import failure readable at RED
    from agent_harness import memory
except ImportError as missing:  # pragma: no cover - the RED state only
    memory = missing

#: The one live gate (outer host, manager-run): read-only /api/health plus
#: one search against the real worker for THIS worktree's project.
LIVE_ENV = "AGENT_MANAGER_LIVE_CLAUDE_MEM"
#: A credential the redaction case plants in fake memory content.
PLANTED_SECRET = "API_KEY=sk-live-9f8e7d6c5b4a3210"


def closed_port():
    """A loopback port that is (almost certainly) closed right now: reserved
    by binding, then released. Tests pin CLAUDE_MEM_WORKER_PORT to it so the
    adapter never reaches the real worker that may run on this host."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    try:
        return probe.getsockname()[1]
    finally:
        probe.close()


def pin_closed_port(testcase):
    """Pin claude-mem's port to a closed loopback port for one whole test
    world: every default_adapter / memory_refs / profile consult in the suite
    stays hermetic (no real worker is ever reached; unavailable is instant).
    The gated live test never uses this."""
    patcher = mock.patch.dict(os.environ, {"CLAUDE_MEM_WORKER_PORT": str(closed_port())},
                              clear=False)
    patcher.start()
    testcase.addCleanup(patcher.stop)


class FakeClaudeMem:
    """A task-owned stand-in for the claude-mem worker service: stdlib
    ``http.server`` on 127.0.0.1 at a random port. It serves exactly the
    read endpoints the adapter may call, records every request it receives
    (method and path, query, body) for the allowlist assertions, and writes
    nothing anywhere."""

    VERSION = "15.9.9-fake"

    def __init__(self, observations):
        self.observations = [dict(item) for item in observations]
        self.requests = []   # (method, path) for EVERY request, 404s included
        self.queries = []    # parsed query dicts of /api/search
        self.bodies = []     # decoded JSON bodies of POSTs
        # Test switches: answering /api/search with a 301 to this path (the
        # never-follow-a-redirect case) and the real worker's zero-result
        # shape (a {"content": [...]} text object, no observations key).
        self.redirect_search_to = None
        self.zero_result_query = "zz-no-results"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _reply(self, code, document):
                payload = json.dumps(document).encode("utf-8")
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                outer.requests.append(("GET", path))
                if path == "/api/health":
                    self._reply(200, {"status": "ok", "version": outer.VERSION})
                    return
                if path == "/api/search":
                    query = {}
                    for part in self.path.split("?", 1)[1:].__iter__():
                        for pair in part.split("&"):
                            name, _, value = pair.partition("=")
                            query[name] = value
                    outer.queries.append(query)
                    if outer.redirect_search_to:
                        self.send_response(301)
                        self.send_header("location", outer.redirect_search_to)
                        self.send_header("content-length", "0")
                        self.end_headers()
                        return
                    if query.get("query") == outer.zero_result_query:
                        self._reply(200, {"content": [{
                            "type": "text",
                            "text": f'No results found matching "{outer.zero_result_query}"'}]})
                        return
                    self._reply(200, {"observations": [dict(item)
                                                      for item in outer.observations]})
                    return
                self._reply(404, {"error": "no such endpoint"})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                outer.requests.append(("POST", path))
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) \
                    if length else {}
                outer.bodies.append(body)
                if path == "/api/observations/batch":
                    wanted = {str(item) for item in body.get("ids") or []}
                    found = [dict(item) for item in outer.observations
                             if str(item.get("id")) in wanted]
                    self._reply(200, found)
                    return
                self._reply(404, {"error": "no such endpoint"})

            def log_message(self, *args):
                pass  # the suite's output stays pristine

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def observations():
    """The fake worker's small observations: an ordinary one and one
    carrying a planted credential (the redaction case). The bounding case
    plants its own bulk observation."""
    return [
        {"id": 11131, "kind": "observation", "title": "Added JWT authentication",
         "content": "the token endpoint got its own rate limiter", "project": None},
        {"id": 10942, "kind": "observation", "title": "Rotated the deploy key",
         "content": f"we rotated {PLANTED_SECRET} after the leak", "project": None},
        {"id": 10700, "kind": "observation", "title": "Ordinary third note",
         "content": "nothing secret here", "project": None},
    ]


class ClaudeMemWorld(unittest.TestCase):
    """A fake worker, a hermetic environment pointing at it and a Config."""

    def setUp(self):
        self.worker = FakeClaudeMem(observations())
        self.addCleanup(self.worker.close)
        self.temp = tempfile.TemporaryDirectory(prefix="claude-mem-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data_dir = self.root / "claude-mem-data"
        self.data_dir.mkdir()
        self.cfg = Config(profile="manager", scratch_dir=str(self.root / "scratch"))
        (self.root / "scratch").mkdir()

    def env(self, **extra):
        return {"CLAUDE_MEM_WORKER_PORT": str(self.worker.port),
                "CLAUDE_MEM_DATA_DIR": str(self.data_dir),
                "HOME": str(self.root / "home"), **extra}

    def adapter(self):
        with mock.patch.dict(os.environ, self.env(), clear=False):
            return memory.ClaudeMemAdapter(self.cfg)


# -- the port rule -----------------------------------------------------------

class PortRuleTests(unittest.TestCase):
    """The worker port is found with claude-mem's own rule (read from the
    installed plugin's source): environment, then the ``CLAUDE_MEM_WORKER_PORT``
    key of ``~/.claude-mem/settings.json``, then the per-UID default."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-mem-ports-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        self.data_dir.mkdir()

    def settings(self, document):
        (self.data_dir / "settings.json").write_text(json.dumps(document), encoding="utf-8")

    def env(self, **extra):
        return {"HOME": str(Path(self.temp.name) / "home"),
                "CLAUDE_MEM_DATA_DIR": str(self.data_dir), **extra}

    def test_environment_beats_settings_and_default(self):
        self.settings({"CLAUDE_MEM_WORKER_PORT": "41001"})
        self.assertEqual(memory.resolve_worker_port(self.env()), 41001)
        self.assertEqual(memory.resolve_worker_port(self.env(CLAUDE_MEM_WORKER_PORT="41002")),
                         41002)

    def test_settings_beat_the_default_with_synthetic_files(self):
        self.settings({"CLAUDE_MEM_WORKER_PORT": 41234})
        self.assertEqual(memory.resolve_worker_port(self.env()), 41234)
        # The flat shape and the plugin's nested {"env": {...}} shape both count.
        self.settings({"env": {"CLAUDE_MEM_WORKER_PORT": "41235"}})
        self.assertEqual(memory.resolve_worker_port(self.env()), 41235)

    def test_invalid_values_fall_through_to_the_next_source(self):
        self.settings({"CLAUDE_MEM_WORKER_PORT": "not-a-port"})
        self.assertNotIsInstance(memory.resolve_worker_port(self.env()), str)
        with mock.patch.object(memory, "default_worker_port", return_value=49999):
            self.assertEqual(memory.resolve_worker_port(self.env()), 49999)
            self.assertEqual(memory.resolve_worker_port(
                self.env(CLAUDE_MEM_WORKER_PORT="70000")), 49999)

    def test_the_default_is_the_plugins_per_uid_rule(self):
        # WORKER_PORT_BASE 37700 plus (uid % 100), the plugin's own default.
        self.assertEqual(memory.PORT_BASE, 37700)
        self.assertEqual(memory.default_worker_port(uid=501), 37701)
        self.assertEqual(memory.default_worker_port(uid=7), 37707)


# -- project naming ----------------------------------------------------------

class ProjectNamingTests(FolderTestCase):
    """claude-mem names projects with its own rule: the git checkout root's
    basename, and for a linked worktree ``<parent repo>/<worktree>`` — so two
    worktrees of one repository stay separate projects."""

    def worktree(self, name):
        path = self.root / name
        git(self.repo, "worktree", "add", "-q", str(path))
        return path  # both trees die with FolderTestCase's temp dir

    def test_a_linked_worktree_is_parent_slash_leaf(self):
        leaf = self.worktree("wt-leaf")
        # The parent checkout's basename names the project, the worktree's
        # leaf separates it (claude-mem's buildWorktreeProjectKey).
        self.assertEqual(memory.claude_mem_project(str(leaf)),
                         f"{self.repo.name}/wt-leaf")

    def test_two_worktrees_stay_separate(self):
        first, second = self.worktree("wt-one"), self.worktree("wt-two")
        self.assertNotEqual(memory.claude_mem_project(str(first)),
                            memory.claude_mem_project(str(second)))
        self.assertEqual(memory.claude_mem_project(str(second)),
                         f"{self.repo.name}/wt-two")

    def test_a_plain_repo_is_its_basename(self):
        self.assertEqual(memory.claude_mem_project(str(self.repo)), self.repo.name)

    def test_a_directory_without_git_is_its_basename(self):
        loose = self.root / "loose-folder"
        loose.mkdir()
        self.assertEqual(memory.claude_mem_project(str(loose)), "loose-folder")


# -- the adapter -------------------------------------------------------------

class AdapterSearchTests(ClaudeMemWorld):
    def test_search_shape_and_tagging(self):
        adapter = self.adapter()
        response = adapter.search("some/project", "authentication", 10)
        self.assertEqual(response["status"], "ok", response)
        self.assertEqual([item["id"] for item in response["results"]],
                         [11131, 10942, 10700])
        for item in response["results"]:
            self.assertEqual(item["source"], "claude-mem")
            self.assertEqual(item["authority"], "none")

    def test_search_sends_the_bounded_project_query_and_limit(self):
        adapter = self.adapter()
        adapter.search("harness-dev/sandbox-context-debug", "auth", 50)
        self.assertEqual(self.worker.requests, [("GET", "/api/search")])
        query = self.worker.queries[0]
        self.assertEqual(query["project"], "harness-dev%2Fsandbox-context-debug")
        self.assertEqual(query["query"], "auth")
        self.assertEqual(query["limit"], "20")  # the worker's own clamp

    def test_search_redacts_credentials_in_results(self):
        response = self.adapter().search("p", "key", 10)
        texts = json.dumps(response)
        self.assertNotIn("sk-live-9f8e7d6c5b4a3210", texts)
        self.assertIn("API_KEY=[redacted]", texts)

    def test_search_bounds_its_response(self):
        self.worker.observations = observations()[:1] + [
            {"id": 10800, "title": "Bulk log import", "content": "z" * 200_000}]
        response = self.adapter().search("p", "huge", 10)
        self.assertTrue(response.get("truncated"), response)
        self.assertLessEqual(len(json.dumps(response).encode()), 64 * 1024)

    def test_read_uses_the_observation_batch_endpoint(self):
        response = self.adapter().read("p", "11131")
        self.assertEqual(response["status"], "ok", response)
        self.assertEqual(self.worker.requests, [("POST", "/api/observations/batch")])
        self.assertEqual(self.worker.bodies, [{"ids": [11131]}])
        note = response["note"]
        self.assertEqual(note["id"], 11131)
        self.assertEqual(note["source"], "claude-mem")
        self.assertEqual(note["authority"], "none")

    def test_read_bounds_its_response_with_its_own_shape(self):
        # The Task 3c review carry-over: an oversized read answers in the
        # read shape (a truncated note), never the search-shaped results.
        self.worker.observations = [{"id": 10800, "kind": "observation",
                                     "title": "Bulk log import",
                                     "content": "z" * 200_000, "project": None}]
        response = self.adapter().read("p", "10800")
        self.assertEqual(response["status"], "ok", response)
        self.assertTrue(response.get("truncated"), response)
        self.assertNotIn("results", response)
        note = response["note"]
        self.assertEqual(note["source"], "claude-mem")
        self.assertEqual(note["authority"], "none")
        self.assertLessEqual(len(json.dumps(response).encode()), 64 * 1024)

    def test_read_of_an_unknown_id_reports_missing(self):
        response = self.adapter().read("p", "999999")
        self.assertEqual(response["status"], "missing")
        self.assertEqual(response["reason"], "no observation with that id")

    def test_write_is_unsupported_and_sends_nothing(self):
        before = list(self.worker.requests)
        response = self.adapter().write("p", {"id": "n1", "text": "body"}, None)
        self.assertEqual(response, {"status": "unsupported",
                                    "reason": "memory is captured by claude-mem itself; "
                                              "the harness writes none"})
        self.assertEqual(self.worker.requests, before)  # nothing was sent

    def test_only_allowlisted_endpoints_are_ever_called(self):
        adapter = self.adapter()
        adapter.health()
        adapter.search("p", "auth", 10)
        adapter.read("p", "11131")
        adapter.write("p", {"id": "n1"}, None)
        allowed = {("GET", "/api/health"), ("GET", "/api/search"),
                   ("POST", "/api/observations/batch")}
        for request in self.worker.requests:
            self.assertIn(request, allowed, request)
        self.assertEqual(memory.ALLOWED_REQUESTS, allowed)

    def test_a_down_worker_reports_unavailable_and_never_raises(self):
        port = closed_port()
        with mock.patch.dict(os.environ, {"CLAUDE_MEM_WORKER_PORT": str(port),
                                          "CLAUDE_MEM_DATA_DIR": str(self.data_dir)},
                             clear=False):
            adapter = memory.ClaudeMemAdapter(self.cfg)
            for call in (lambda: adapter.search("p", "auth", 10),
                         lambda: adapter.read("p", "11131"),
                         adapter.health):
                response = call()
                self.assertEqual(response["status"], "unavailable", response)
                self.assertIn("reason", response)

    def test_a_non_loopback_host_is_refused(self):
        with mock.patch.dict(os.environ,
                             {"CLAUDE_MEM_WORKER_HOST": "10.1.2.3",
                              "CLAUDE_MEM_WORKER_PORT": str(self.worker.port)},
                             clear=False):
            with self.assertRaises(ValueError):
                memory.ClaudeMemAdapter(self.cfg)

    def test_a_non_loopback_configured_host_is_refused_without_dialing(self):
        # claude-mem's own remote-worker setting must never send a harness
        # request off the machine: health answers unavailable (the reason
        # names the host) and the one default-URL builder refuses it.
        hostile = self.env(CLAUDE_MEM_WORKER_HOST="worker.example.com")
        with mock.patch.dict(os.environ, hostile, clear=False):
            health = memory.worker_health()
            self.assertEqual(health, {"status": "unavailable",
                                      "reason": "claude-mem worker host is not "
                                                "loopback: worker.example.com"})
            with self.assertRaises(ValueError):
                memory.default_base_url()
        self.assertEqual(self.worker.requests, [])  # nothing was dialed

    def test_a_loopback_host_name_is_resolved_to_the_address(self):
        with mock.patch.dict(os.environ,
                             self.env(CLAUDE_MEM_WORKER_HOST="localhost"),
                             clear=False):
            self.assertEqual(memory.worker_health()["status"], "ok")
            self.assertTrue(memory.default_base_url().startswith("http://127.0.0.1:"))
        self.assertEqual(self.worker.requests[-1:], [("GET", "/api/health")])

    def test_a_redirect_is_reported_never_followed(self):
        self.worker.redirect_search_to = "/api/health"
        response = self.adapter().search("p", "auth", 10)
        self.assertEqual(response["status"], "unavailable")
        # The one search request happened; the 301 was never followed.
        self.assertEqual(self.worker.requests, [("GET", "/api/search")])

    def test_a_zero_result_search_is_ok_and_empty(self):
        # The real worker answers a matchless search with a {"content": ...}
        # text object and no observations key — a completed, empty search,
        # never an error.
        response = self.adapter().search("p", "zz-no-results", 10)
        self.assertEqual(response, {"status": "ok", "truncated": False,
                                    "results": []})

    def test_timeouts_stay_short(self):
        self.assertLessEqual(memory.HEALTH_TIMEOUT_SECONDS, 3.0)
        self.assertLessEqual(memory.REQUEST_TIMEOUT_SECONDS, 3.0)


# -- the bridge binds the project --------------------------------------------

class BridgeProjectTests(ClaudeMemWorld, FolderTestCase):
    """The maintenance bridge binds the project from the task — never from
    model input — and the task's project is claude-mem's own name for its
    worktree, so the HTTP request is scoped to exactly this checkout."""

    def setUp(self):
        FolderTestCase.setUp(self)
        ClaudeMemWorld.setUp(self)
        # Short, task-owned socket base: sun_path must stay under 104 bytes
        # and the world's temp roots are already deep (the MaintenanceWorld
        # convention).
        self._bridge_world = tempfile.TemporaryDirectory(prefix="cmb")
        self.addCleanup(self._bridge_world.cleanup)
        self.bridge_base = self._bridge_world.name
        from agent_harness.context import ContextStore
        from agent_harness.folder import Folder
        from agent_harness.graph import repository_identity
        from agent_harness.maintenance import MaintenanceBridge, MaintenanceQueue
        from agent_harness.store import Store
        self.Store, self.ContextStore = Store, ContextStore
        self.MaintenanceBridge, self.MaintenanceQueue = MaintenanceBridge, MaintenanceQueue
        self.Folder, self.repository_identity = Folder, repository_identity
        self.store = Store(self.root / "runtime")
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.worktree = self.root / "wt-bound"
        git(self.repo, "worktree", "add", "-q", str(self.worktree))
        folder = Folder(self.worktree)
        self.session = self.contexts.open_session(
            {"host": "claude", "host_session_id": "hs-1",
             "repository_id": repository_identity(folder),
             "worktree": str(folder.root), "branch": "main",
             "head": git(folder.root, "rev-parse", "HEAD"),
             "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0})
        self.contexts.append_event(self.session["session_id"], {
            "kind": "worker_call_started", "event_id": "evt-bound-0",
            "payload": {"index": 0}})
        self.queue = MaintenanceQueue(
            self.cfg, self.store, executor=self.fake_executor(),
            adapter=memory.ClaudeMemAdapter(self.cfg, base_url=self.worker.url),
            bridge_dir=self.bridge_base)
        self.task = self.queue.enqueue(self.session["session_id"], through_seq=1)

    @staticmethod
    def fake_executor():
        class Done:
            def __call__(self, task, manifest, bridge):
                return {"status": "done"}
        return Done()

    def opened_bridge(self):
        bridge = self.MaintenanceBridge(self.queue, self.task["task_id"],
                                        self.queue.adapter).open()
        self.addCleanup(bridge.close)
        return bridge

    def ask(self, bridge, request):
        import socket as socket_module
        client = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        client.settimeout(15)
        client.connect(str(bridge.path))
        try:
            client.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(64 * 1024)
                if not chunk:
                    break
                data += chunk
            return json.loads(data.decode())
        finally:
            client.close()

    def test_the_task_project_is_claude_mems_name_for_the_worktree(self):
        self.assertEqual(self.task["project_id"],
                         memory.claude_mem_project(str(self.worktree)))
        self.assertEqual(self.task["project_id"], f"{self.repo.name}/wt-bound")

    def test_the_http_project_is_bound_from_the_task(self):
        bridge = self.opened_bridge()
        response = self.ask(bridge, {"token": bridge.token, "task_id": self.task["task_id"],
                                     "op": "notes.search", "args": {"query": "authentication"}})
        self.assertEqual(response["status"], "ok", response)
        self.assertEqual(self.worker.queries[0]["project"],
                         f"{self.repo.name}%2Fwt-bound")

    def test_a_model_supplied_project_is_refused(self):
        bridge = self.opened_bridge()
        response = self.ask(bridge, {"token": bridge.token, "task_id": self.task["task_id"],
                                     "op": "notes.search",
                                     "args": {"query": "x", "project": "other-project"}})
        self.assertEqual(response, {"status": "bad_request",
                                    "reason": "project is bound to the task"})
        self.assertEqual(self.worker.requests, [])


# -- the maintenance switch --------------------------------------------------

class MaintenanceSwitchTests(ClaudeMemWorld, FolderTestCase):
    def setUp(self):
        FolderTestCase.setUp(self)
        ClaudeMemWorld.setUp(self)
        from agent_harness.context import ContextStore
        from agent_harness.maintenance import (MaintenanceQueue,
                                               UnavailableMemoryAdapter)
        from agent_harness.store import Store
        self.MaintenanceQueue = MaintenanceQueue
        self.UnavailableMemoryAdapter = UnavailableMemoryAdapter
        self.store = Store(self.root / "runtime")
        self.addCleanup(self.store.db.close)
        self._bridge_world = tempfile.TemporaryDirectory(prefix="cms")
        self.addCleanup(self._bridge_world.cleanup)
        self.bridge_base = self._bridge_world.name
        self.contexts = ContextStore(self.store)
        from agent_harness.folder import Folder
        from agent_harness.graph import repository_identity
        folder = Folder(self.repo)
        self.session = self.contexts.open_session(
            {"host": "claude", "host_session_id": "hs-1",
             "repository_id": repository_identity(folder),
             "worktree": str(folder.root), "branch": "main",
             "head": git(folder.root, "rev-parse", "HEAD"),
             "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0})
        self.contexts.append_event(self.session["session_id"], {
            "kind": "worker_call_started", "event_id": "evt-sw-0", "payload": {}})

    def queue(self, **overrides):
        return self.MaintenanceQueue(self.cfg, self.store, bridge_dir=self.bridge_base,
                                     **overrides)

    def test_the_default_adapter_is_claude_mem_when_the_worker_is_healthy(self):
        from agent_harness import maintenance
        with mock.patch.dict(os.environ, self.env(), clear=False):
            adapter = maintenance.default_adapter(self.cfg)
        self.assertEqual(getattr(adapter, "name", None), "claude-mem")

    def test_the_default_adapter_is_unavailable_when_the_worker_is_down(self):
        from agent_harness import maintenance
        with mock.patch.dict(os.environ, self.env(CLAUDE_MEM_WORKER_PORT=str(closed_port())),
                             clear=False):
            adapter = maintenance.default_adapter(self.cfg)
        self.assertIsInstance(adapter, self.UnavailableMemoryAdapter)

    def test_a_run_under_claude_mem_records_it_as_managed(self):
        queue = self.queue(adapter=memory.ClaudeMemAdapter(self.cfg, base_url=self.worker.url))
        task = queue.enqueue(self.session["session_id"], through_seq=1)
        with mock.patch.object(queue, "executor", lambda *args: {"status": "done"}):
            result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(queue.task(task["task_id"])["notes_sync"],
                         "managed_by_claude_mem")

    def test_a_run_without_memory_records_it_as_unavailable(self):
        queue = self.queue(adapter=self.UnavailableMemoryAdapter())
        task = queue.enqueue(self.session["session_id"], through_seq=1)
        with mock.patch.object(queue, "executor", lambda *args: {"status": "done"}):
            result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(queue.task(task["task_id"])["notes_sync"], "unavailable")

    def test_the_store_directory_stays_one_path_component(self):
        queue = self.queue(adapter=self.UnavailableMemoryAdapter())
        git(self.repo, "worktree", "add", "-q", str(self.root / "wt-store"))
        from agent_harness.folder import Folder
        from agent_harness.graph import repository_identity
        folder = Folder(self.root / "wt-store")
        session = self.contexts.open_session(
            {"host": "claude", "host_session_id": "hs-2",
             "repository_id": repository_identity(folder),
             "worktree": str(folder.root), "branch": "main",
             "head": git(folder.root, "rev-parse", "HEAD"),
             "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0})
        self.contexts.append_event(session["session_id"], {
            "kind": "worker_call_started", "event_id": "evt-sw-1", "payload": {}})
        task = queue.enqueue(session["session_id"], through_seq=1)
        self.assertIn("/", task["project_id"])  # claude-mem's own name
        store_dir = queue.memory_store_dir(task)
        self.assertEqual(store_dir.parent, Path(queue.maintenance_storage_root))
        protected = queue.protected_paths(task)
        self.assertNotIn(str(store_dir), protected)


# -- the snapshot's memory_refs ----------------------------------------------

class MemoryRefsTests(ClaudeMemWorld, FolderTestCase):
    def setUp(self):
        FolderTestCase.setUp(self)
        ClaudeMemWorld.setUp(self)
        from agent_harness.context import ContextStore
        from agent_harness.store import Store
        from agent_harness import restore
        self.Store, self.ContextStore, self.restore = Store, ContextStore, restore
        self.store = Store(self.root / "runtime")
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.session = self.contexts.open_session(
            {"host": "claude", "host_session_id": "hs-1",
             "repository_id": str(self.repo), "worktree": str(self.repo),
             "branch": "main", "head": git(self.repo, "rev-parse", "HEAD"),
             "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0})
        self.sid = self.session["session_id"]

    def test_the_snapshot_carries_references_only(self):
        with mock.patch.dict(os.environ, self.env(), clear=False):
            snapshot = self.restore.state_snapshot(self.store, self.sid)
        refs = snapshot["memory_refs"]
        self.assertEqual(refs["backend"], "claude-mem")
        self.assertEqual(refs["status"], "ok")
        self.assertEqual(refs["version"], self.worker.VERSION)
        self.assertEqual(refs["project"], self.repo.name)
        self.assertEqual(refs["how_to_search"],
                         "claude-mem mem-search skill / MCP search tools")
        # References only: no memory content and never part of authority.
        self.assertNotIn("memory", json.dumps(snapshot["authority"]))
        self.assertNotIn(PLANTED_SECRET.split("=")[1], json.dumps(snapshot))

    def test_an_unavailable_worker_is_reported_honestly(self):
        with mock.patch.dict(os.environ, self.env(CLAUDE_MEM_WORKER_PORT=str(closed_port())),
                             clear=False):
            snapshot = self.restore.state_snapshot(self.store, self.sid)
        refs = snapshot["memory_refs"]
        self.assertEqual(refs["backend"], "claude-mem")
        self.assertEqual(refs["status"], "unavailable")
        self.assertIsNone(refs["version"])
        self.assertEqual(refs["project"], self.repo.name)

    def test_the_rendered_block_says_memory_is_not_authority(self):
        with mock.patch.dict(os.environ, self.env(), clear=False):
            snapshot = self.restore.state_snapshot(self.store, self.sid)
        rendered = self.restore.render(snapshot)
        self.assertIn("memory", rendered)
        self.assertIn("never authority", rendered)
        self.assertIn(self.worker.VERSION, rendered)


# -- the profile component ---------------------------------------------------

class ProfileComponentTests(ClaudeMemWorld):
    def setUp(self):
        super().setUp()
        self._case = 0

    def fresh_repo(self, name):
        self._case += 1
        folder = self.root / f"repo-{name}-{self._case}"
        folder.mkdir(exist_ok=True)
        git(folder, "init", "-q", "-b", "main")
        git(folder, "config", "user.name", "T")
        git(folder, "config", "user.email", "t@example.invalid")
        (folder / "README.md").write_text("x\n")
        git(folder, "add", ".")
        git(folder, "commit", "-q", "-m", "init")
        return folder

    def resolve(self, host, *, claude_user=None, codex_global=None,
                claude_project=None, codex_project=None, mode="interactive",
                folder=None):
        from agent_harness import manager_profile
        # Each resolve gets its OWN folder: the project settings it writes
        # must never leak into the next case.
        folder = folder or self.fresh_repo("case")
        root = self.root / ("claude-home" if host == "claude" else "codex-home")
        root.mkdir(exist_ok=True)
        settings = None
        if host == "claude":
            if claude_user is not None:
                (root / "settings.json").write_text(json.dumps(claude_user))
                settings = json.loads(json.dumps(claude_user))
        elif codex_global is not None:
            (root / "config.toml").write_text(codex_global)
        if claude_project is not None:
            (folder / ".claude").mkdir(exist_ok=True)
            (folder / ".claude" / "settings.json").write_text(json.dumps(claude_project))
        if codex_project is not None:
            (folder / ".codex").mkdir(exist_ok=True)
            (folder / ".codex" / "config.toml").write_text(codex_project)
        with mock.patch.dict(os.environ, self.env(), clear=False):
            return manager_profile._claude_mem_component(
                self.cfg, host, root, settings, mode, folder)

    def test_claude_enabled_disabled_and_missing(self):
        enabled = self.resolve("claude",
                               claude_user={"enabledPlugins": {"x@y": True}},
                               claude_project={"enabledPlugins":
                                               {"claude-mem@thedotmack": True}})
        self.assertEqual(enabled["state"], "enabled")
        disabled = self.resolve("claude",
                                claude_user={"enabledPlugins":
                                             {"claude-mem@thedotmack": False}})
        self.assertEqual(disabled["state"], "disabled")
        missing = self.resolve("claude",
                               claude_user={"enabledPlugins": {"x@y": True}})
        self.assertEqual(missing["state"], "missing")

    def test_codex_project_and_global_enablement(self):
        enabled = self.resolve(
            "codex",
            codex_project='[plugins."claude-mem@claude-mem-local"]\nenabled = true\n')
        self.assertEqual(enabled["state"], "enabled")
        via_global = self.resolve(
            "codex",
            codex_global='[plugins."claude-mem@claude-mem-local"]\nenabled = true\n')
        self.assertEqual(via_global["state"], "enabled")
        disabled = self.resolve(
            "codex",
            codex_project='[plugins."claude-mem@claude-mem-local"]\nenabled = false\n')
        self.assertEqual(disabled["state"], "disabled")

    def test_pi_workers_load_it_for_implementers_only(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, self.env(HOME=str(home)), clear=False):
            from agent_harness import manager_profile
            absent = manager_profile._claude_mem_pi_workers()
        self.assertFalse(absent["extension_present"])
        self.assertFalse(absent["implementers"]["loads"])
        extension = home / ".pi" / "agent" / "extensions" / "claude-mem"
        extension.mkdir(parents=True)
        with mock.patch.dict(os.environ, self.env(HOME=str(home)), clear=False):
            from agent_harness import manager_profile
            present = manager_profile._claude_mem_pi_workers()
        self.assertTrue(present["extension_present"])
        self.assertTrue(present["implementers"]["loads"])
        self.assertTrue(present["implementers"]["extension_discovery"])
        self.assertFalse(present["reviewers"]["loads"])
        self.assertFalse(present["reviewers"]["extension_discovery"])

    def test_the_component_carries_worker_health_and_the_boundary(self):
        component = self.resolve("claude",
                                 claude_project={"enabledPlugins":
                                                 {"claude-mem@thedotmack": True}})
        self.assertEqual(component["worker"]["status"], "ok")
        self.assertEqual(component["worker"]["version"], self.worker.VERSION)
        self.assertIn("loopback", component["boundary"])
        self.assertIn("never writes", component["boundary"])

    def test_resolve_profile_carries_the_component(self):
        from agent_harness import manager_profile
        folder = self.fresh_repo("resolve")
        with mock.patch.dict(os.environ,
                             {**self.env(), "CLAUDE_CONFIG_DIR": str(self.root / "claude-home")},
                             clear=False):
            profile = manager_profile.resolve_profile(self.cfg, host="claude",
                                                      mode="interactive", folder=folder)
        self.assertIn("claude_mem", profile)
        self.assertEqual(profile["claude_mem"]["state"], "missing")


# -- carry-overs -------------------------------------------------------------

class CarryOverTests(unittest.TestCase):
    """The three small carry-overs this task owns."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-mem-carry-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_probe_outcomes_report_the_resolved_package(self):
        # Timeout and non-zero-exit outcomes name the pi_package the probe
        # ran against, like the pass outcome already does.
        from agent_harness import output_filters
        hanging = self.root / "hanging-node"
        hanging.write_text("#!/bin/sh\nsleep 30\n")
        hanging.chmod(0o755)
        script = self.root / "probe.mjs"
        script.write_text("// never executed\n")
        with mock.patch.object(output_filters, "PROBE_TIMEOUT_SECONDS", 0.2):
            timed_out = output_filters.run_extension_probe(
                self.root / "c1.json", node=str(hanging), script=script,
                pi_package="/opt/pi", timeout=0.2)
        self.assertEqual(timed_out["status"], "fail")
        self.assertEqual(timed_out["pi_package"], "/opt/pi")
        failing = self.root / "failing-node"
        failing.write_text("#!/bin/sh\necho boom >&2; exit 3\n")
        failing.chmod(0o755)
        failed = output_filters.run_extension_probe(
            self.root / "c2.json", node=str(failing), script=script, pi_package="/opt/pi")
        self.assertEqual(failed["status"], "fail")
        self.assertEqual(failed["pi_package"], "/opt/pi")

    def test_the_deprecated_pi_package_shim_is_gone(self):
        from agent_harness import maintenance
        self.assertFalse(hasattr(maintenance, "_pi_package_dir"))

    def test_the_rtk_probe_carries_no_unused_create_require(self):
        source = (Path(__file__).resolve().parents[1]
                  / "agent_harness" / "plugins" / "rtk" / "resources" / "rtk_probe.mjs").read_text()
        self.assertNotIn("createRequire", source)


class MaintenancePromptTests(unittest.TestCase):
    """The maintenance session's prompt and tool descriptions describe the
    read-only claude-mem backend (manager decision, Task 3c review): the
    session reads its export, may search/read memory for context, records
    its findings ONLY in task.report, and notes.write is unsupported — while
    the registered tool list stays unchanged."""

    RESOURCE = Path(__file__).resolve().parents[1] / "agent_harness" / "resources"

    def test_the_prompt_records_findings_only_in_the_report(self):
        prompt = (self.RESOURCE / "maintenance_prompt.md").read_text(encoding="utf-8")
        self.assertIn("claude-mem", prompt)
        self.assertIn("task_report", prompt)
        self.assertIn("unsupported", prompt)
        self.assertNotIn("notes_write records", prompt)

    def test_the_extension_keeps_every_tool_and_marks_write_unsupported(self):
        source = (self.RESOURCE / "maintenance_extension.ts").read_text(encoding="utf-8")
        for tool in ("export_list", "export_read", "notes_search", "notes_read",
                     "notes_write", "task_report"):
            self.assertIn(f'"{tool}"', source)
        self.assertNotIn("Record one durable project observation", source)
        self.assertIn("unsupported", source)


# -- the gated live check (outer host, manager-run) --------------------------

class LiveClaudeMemTests(unittest.TestCase):
    """Read-only against the REAL worker: /api/health and one search scoped
    to this worktree's own claude-mem project. Never a write. Gated by
    AGENT_MANAGER_LIVE_CLAUDE_MEM=1; the manager runs it on the outer host.
    This test uses the REAL environment: no port pin (the module's hermetic
    worlds never leak in — the cache is cleared so no earlier answer can
    survive) and claude-mem's own documented probe query."""

    def test_health_and_one_scoped_search(self):
        if os.environ.get(LIVE_ENV) != "1":
            self.skipTest("OUTER-HOST-ONLY: live claude-mem check gated by "
                          f"{LIVE_ENV}=1 (the manager runs it once; read-only)")
        memory._health_cache.clear()
        adapter = memory.ClaudeMemAdapter(Config(profile="manager"))
        health = adapter.health()
        self.assertEqual(health["status"], "ok", health)
        project = memory.claude_mem_project(os.getcwd())
        response = adapter.search(project, "*", 5)
        self.assertEqual(response["status"], "ok", response)
        for item in response["results"]:
            self.assertEqual(item["source"], "claude-mem")
            self.assertEqual(item["authority"], "none")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
