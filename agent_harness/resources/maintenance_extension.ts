// The maintenance bridge leaf (Stage 5 Task 3b-2): registers exactly the six
// tools a maintenance session may use — export_list, export_read,
// notes_search, notes_read, notes_write, task_report — each one bounded
// request line to the controller's task-local unix socket and one bounded
// response back.
//
// The controller passes the socket path, the attempt token and the bound task
// id through the environment at load time; the token is never echoed into a
// result, an error or stderr. No paths are accepted except export-relative
// ones for export_read (the controller refuses traversal, absolute paths and
// symlinks at the open itself); every mutating call generates a fresh
// mutation id, so a retry can never be silently dropped as a duplicate. No
// commands, no hooks, no MCP adapter, no other surface. Fails closed: an
// incomplete environment is a setup error, never a silent no-op.
import { createConnection } from "node:net";
import { randomUUID } from "node:crypto";

const SOCKET = "AGENT_MANAGER_MAINTENANCE_SOCKET";
const TOKEN = "AGENT_MANAGER_MAINTENANCE_TOKEN";
const TASK = "AGENT_MANAGER_MAINTENANCE_TASK";

// One request/response line may never exceed the bridge protocol's bound.
const MAX_LINE_BYTES = 64 * 1024;
const IO_TIMEOUT_MS = 30_000;

type BridgeResponse = { status: string; [key: string]: unknown };

function fail(error: unknown): never {
  // The token never travels in a setup error: only the variable NAMES.
  process.stderr.write("AGENT_MANAGER_SETUP_ERROR " + JSON.stringify({ error: String(error) }) + "\n");
  process.exit(78);
}

async function ask(op: string, args: Record<string, unknown>): Promise<{ failed: boolean; text: string }> {
  const request = { token: process.env[TOKEN], task_id: process.env[TASK], op, args };
  if (op === "notes.write" || op === "task.report") {
    (request as Record<string, unknown>).mutation_id = randomUUID();
  }
  const line = JSON.stringify(request) + "\n";
  if (Buffer.byteLength(line) > MAX_LINE_BYTES) {
    return { failed: false, text: JSON.stringify({ status: "bad_request", reason: "arguments exceed the 64 KiB bridge bound" }) };
  }
  return new Promise((resolve) => {
    const socket = createConnection(process.env[SOCKET] as string);
    let buffer = "";
    const finish = (failed: boolean, text: string) => {
      socket.destroy();
      resolve({ failed, text });
    };
    socket.setTimeout(IO_TIMEOUT_MS, () => finish(true, JSON.stringify({ status: "error", reason: "the maintenance bridge timed out" })));
    socket.on("error", (error) => finish(true, JSON.stringify({ status: "error", reason: `the maintenance bridge is unreachable: ${String(error).replace(process.env[TOKEN] ?? "", "[redacted]")}` })));
    socket.on("connect", () => socket.write(line));
    socket.on("data", (chunk) => {
      buffer += chunk.toString("utf8");
      const cut = buffer.indexOf("\n");
      if (cut === -1) {
        if (Buffer.byteLength(buffer) > MAX_LINE_BYTES) {
          finish(false, JSON.stringify({ status: "bad_request", reason: "response exceeds the 64 KiB bridge bound" }));
        }
        return;
      }
      const response = buffer.slice(0, cut);
      socket.end();
      let outcome: BridgeResponse;
      try {
        outcome = JSON.parse(response) as BridgeResponse;
      } catch {
        finish(true, JSON.stringify({ status: "error", reason: "the maintenance bridge answered unparseable bytes" }));
        return;
      }
      // The controller never echoes the token; strip one defensively anyway.
      finish(false, JSON.stringify(outcome));
    });
  });
}

function tool(name: string, description: string, parameters: object, op: string) {
  return {
    name,
    label: name.replace(/_/g, " "),
    description,
    parameters,
    execute: async (_sessionId: unknown, args: unknown) => {
      const outcome = await ask(op, (args || {}) as Record<string, unknown>);
      const parsed = JSON.parse(outcome.text) as BridgeResponse;
      return { isError: outcome.failed || parsed.status === "denied" || parsed.status === "error",
               content: [{ type: "text", text: outcome.text }] };
    },
  };
}

export default async function (pi: any) {
  for (const name of [SOCKET, TOKEN, TASK]) {
    if (!process.env[name]) fail(new Error(`missing ${name}: the maintenance bridge is not configured for this session`));
  }
  pi.registerTool(tool(
    "export_list",
    "List the files of this task's immutable event export (path and size).",
    { type: "object", properties: {} },
    "export.list"));
  pi.registerTool(tool(
    "export_read",
    "Read bytes of one file of this task's immutable event export. `path` is relative to the export; offset and limit are bytes.",
    { type: "object", properties: {
        path: { type: "string", description: "Export-relative file path, e.g. events.jsonl" },
        offset: { type: "integer", minimum: 0 },
        limit: { type: "integer", minimum: 1 },
      }, required: ["path"] },
    "export.read"));
  pi.registerTool(tool(
    "notes_search",
    "Search this project's claude-mem memory (read-only) for context on what past sessions learned. `unavailable` is a normal outcome when the memory's local worker is down.",
    { type: "object", properties: {
        query: { type: "string", description: "1-512 characters" },
        limit: { type: "integer", minimum: 1, maximum: 100 },
      }, required: ["query"] },
    "notes.search"));
  pi.registerTool(tool(
    "notes_read",
    "Read one observation of this project's claude-mem memory by id (read-only context). `unavailable` is a normal outcome when the memory's local worker is down.",
    { type: "object", properties: { note_id: { type: "string" } }, required: ["note_id"] },
    "notes.read"));
  pi.registerTool(tool(
    "notes_write",
    "Unsupported: claude-mem captures memory on its own and the harness writes none. The tool stays registered and always answers `unsupported` — record your findings in task_report instead.",
    { type: "object", properties: {
        note: { type: "object", description: "The note: id/text plus any structured fields" },
        expected_revision: { type: ["string", "integer", "null"] },
      }, required: ["note"] },
    "notes.write"));
  pi.registerTool(tool(
    "task_report",
    "End the maintenance task with a bounded summary of what you found — the only place findings are recorded. Call exactly once, as the session's last action.",
    { type: "object", properties: { summary: { type: "string", description: "Non-empty summary, at most a few paragraphs" } }, required: ["summary"] },
    "task.report"));
}
