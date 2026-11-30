// Harness graph_query leaf (stage 4): registers exactly one read-only tool,
// `graph_query`, bound to this call's controller-published code graph.
//
// The controller passes the binding file, the pinned helper script and the
// interpreter through the environment at load time; the model only ever
// chooses the question/seeds/mode/depth/budget arguments. No graph paths,
// executables or build/prepare operations are accepted, no commands or hooks
// are registered, and no MCP adapter or service is initialized. Graph-level
// outcomes (no_match, ambiguous, stale freshness) are normal results; only
// infrastructure failure (the helper could not run) is an error.
import { execFile } from "node:child_process";

const BINDING = "AGENT_MANAGER_GRAPH_BINDING";
const HELPER = "AGENT_MANAGER_GRAPH_HELPER";
const PYTHON = "AGENT_MANAGER_GRAPH_PYTHON";
const WORKING_ROOT = "AGENT_MANAGER_GRAPH_WORKING_ROOT";
const TIMEOUT_MS = "AGENT_MANAGER_GRAPH_TIMEOUT_MS";
// The helper itself enforces the binding's query timeout; this outer margin
// only bounds the whole helper process (imports and freshness scans included).
const DEFAULT_TIMEOUT_MS = 60000;
const PARAMETERS = {
  type: "object",
  properties: {
    question: { type: "string", description: "One question naming real identifiers, e.g. 'how does tools/cli.py use Greeter?'" },
    seeds: { type: "array", items: { type: "string" }, maxItems: 8, description: "Exact node labels/ids or scope-relative file paths returned by earlier results" },
    mode: { type: "string", enum: ["bfs", "dfs"] },
    depth: { type: "integer", minimum: 1, maximum: 4 },
    budget_tokens: { type: "integer", minimum: 1 },
  },
};
const ALLOWED = new Set(Object.keys(PARAMETERS.properties));

function fail(error: unknown): never {
  process.stderr.write("AGENT_MANAGER_SETUP_ERROR " + JSON.stringify({ error: String(error) }) + "\n");
  process.exit(78);
}

function invalid(message: string) {
  return { content: [{ type: "text", text: JSON.stringify({ schema: "agent-manager-graph-query/1", status: "invalid_query", message }) }] };
}

export default async function (pi: any) {
  for (const name of [BINDING, HELPER, PYTHON]) {
    if (!process.env[name]) fail(new Error(`missing ${name}: graph_query is not configured for this call`));
  }
  const binding = process.env[BINDING] as string;
  const helper = process.env[HELPER] as string;
  const python = process.env[PYTHON] as string;
  const workingRoot = process.env[WORKING_ROOT] || "";
  const requested = Number(process.env[TIMEOUT_MS]);
  const timeoutMs = Number.isFinite(requested) && requested > 0 ? requested : DEFAULT_TIMEOUT_MS;

  pi.registerTool({
    name: "graph_query",
    label: "Graph query",
    description: "Bounded neighbourhood query of this call's assigned code graph. Read-only navigation hints; verify important findings against the cited files.",
    parameters: PARAMETERS,
    execute: async (_sessionId: any, args: any) => {
      const params = args || {};
      for (const key of Object.keys(params)) {
        if (!ALLOWED.has(key)) return invalid(`unsupported argument '${key}'; graph_query accepts only question, seeds, mode, depth and budget_tokens`);
      }
      const argv = ["--binding", binding];
      let asked = false;
      if (params.question !== undefined && params.question !== null) {
        if (typeof params.question !== "string" || !params.question.trim()) return invalid("question must be a non-empty string");
        argv.push("--question", params.question.slice(0, 2000));
        asked = true;
      }
      if (params.seeds !== undefined && params.seeds !== null) {
        if (!Array.isArray(params.seeds) || params.seeds.some((seed: unknown) => typeof seed !== "string" || !seed.trim())) {
          return invalid("seeds must be an array of non-empty strings");
        }
        const seeds = params.seeds.filter((seed: string) => seed.trim()).slice(0, 8);
        if (!seeds.length) return invalid("seeds must contain at least one non-empty string");
        for (const seed of seeds) argv.push("--seed", seed.slice(0, 512));
        asked = true;
      }
      if (!asked) return invalid("a query needs a question or at least one seed");
      if (params.mode !== undefined) {
        if (params.mode !== "bfs" && params.mode !== "dfs") return invalid("mode must be 'bfs' or 'dfs'");
        argv.push("--mode", params.mode);
      }
      if (params.depth !== undefined) {
        if (!Number.isInteger(params.depth) || params.depth < 1 || params.depth > 4) return invalid("depth must be an integer between 1 and 4");
        argv.push("--depth", String(params.depth));
      }
      if (params.budget_tokens !== undefined) {
        if (!Number.isInteger(params.budget_tokens) || params.budget_tokens < 1) return invalid("budget_tokens must be a positive integer");
        argv.push("--budget-tokens", String(params.budget_tokens));
      }
      if (workingRoot) argv.push("--working-root", workingRoot);
      const outcome = await new Promise<{ failed: boolean; text: string }>((resolve) => {
        execFile(python, [helper, ...argv], {
          timeout: timeoutMs,
          maxBuffer: 4 * 1024 * 1024,
          windowsHide: true,
          env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
        }, (error: any, stdout: string, stderr: string) => {
          if (!error) {
            resolve({ failed: false, text: stdout.trim() });
            return;
          }
          const timedOut = error.killed && error.signal === "SIGTERM";
          const detail = timedOut ? `graph_query helper timed out after ${timeoutMs} ms`
            : (stderr.trim() || String(error));
          resolve({ failed: true, text: JSON.stringify({ schema: "agent-manager-graph-query/1", status: "tool_error", message: detail.slice(0, 2000) }) });
        });
      });
      return { isError: outcome.failed, content: [{ type: "text", text: outcome.text }] };
    },
  });
}
