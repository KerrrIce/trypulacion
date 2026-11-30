// Stage 5 Task 6a: qualify, offline and without any model call, what a Pi
// `tool_result` handler receives for the bash tool.
//
// The probe loads the installed Pi package (path from AGENT_MANAGER_PI_PACKAGE,
// the resolver's answer for this machine — there is no default: a missing
// value is a qualification failure, never a silent guess), creates one
// AgentSession in an ISOLATED temp agentDir (the user's ~/.pi extensions are
// never discovered), and drives the session with a scripted local
// streamSimple — no provider, no network (PI_OFFLINE=1), no credential. The
// scripted model answers the one prompt with real bash tool calls, so the
// tool_result event is the genuine event Pi dispatches for the real bash
// tool.
//
// Output: one JSON document on stdout:
//   {"pi_package": ..., "cases": [{"command", "is_error", "exit_code",
//     "content_bytes", "structured_output_bytes", "structured_truncated",
//     "full_output_path", "full_output_path_bytes", "content_is_complete",
//     "content_status_suffix", "complete_source"}]}
// Exit 0 always when the probe itself ran; a probe failure exits 1 with the
// error on stderr (a qualification failure, not a pass).
import { existsSync, mkdirSync, mkdtempSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";

const PACKAGE = process.env.AGENT_MANAGER_PI_PACKAGE;
if (!PACKAGE) {
  console.error("AGENT_MANAGER_PI_PACKAGE (the resolved Pi package directory) is required; "
    + "there is no default install path");
  process.exit(1);
}
process.env.PI_OFFLINE = "1";

// pi-ai sits wherever THIS install puts it — nested under the package (the
// old Homebrew layout) or hoisted beside it (the self-managed release) —
// and its exports map has no "require" condition, so its event-stream module
// is found by Node's own node_modules walk-up from the package and imported
// by absolute path, never a hard-coded install path.
function piAiModule(file) {
  let dir = PACKAGE;
  for (;;) {
    const candidate = join(dir, "node_modules", "@earendil-works", "pi-ai", file);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error(`no @earendil-works/pi-ai on this install's node_modules chain: ${file}`);
}

const { createAgentSession, DefaultResourceLoader, SessionManager } =
  await import(join(PACKAGE, "dist", "index.js"));
const { createAssistantMessageEventStream } =
  await import(piAiModule(join("dist", "utils", "event-stream.js")));

const work = mkdtempSync(join(tmpdir(), "rtk-probe-"));
const agentDir = join(work, "agent");
mkdirSync(agentDir, { recursive: true });

// The commands the scripted model runs; each writes its own marker so the
// probe can compare the event payload against the real complete output.
const CASES = [
  { command: `printf 'small-output-line\n'`, complete: "small-output-line\n" },
  // ~688 KB of numbered lines: far past Pi's 50 KB display snapshot.
  { command: `seq 1 100000`, complete: Array.from({ length: 100000 }, (_, i) => `${i + 1}`).join("\n") + "\n" },
  { command: `printf 'failing\n'; exit 7`, complete: "failing\n", exit: 7 },
  // The timeout path: the bash tool throws, so the result is an error result
  // whose only evidence is the (possibly truncated) content text.
  { command: `sleep 5`, timeout: 1, timed_out: true },
];

const seen = [];
function scriptedStream(model, context, options) {
  const index = (scriptedStream.n = (scriptedStream.n ?? -1) + 1);
  const stamp = { api: model.api, provider: model.provider, model: model.id,
                  content: [], usage: { input: 1, output: 1 }, stopReason: "stop",
                  timestamp: Date.now() };
  const stream = createAssistantMessageEventStream();
  if (index < CASES.length) {
    const call = { type: "toolCall", id: `probe_${index}`, name: "bash",
                   arguments: CASES[index].timeout
                     ? { command: CASES[index].command, timeout: CASES[index].timeout }
                     : { command: CASES[index].command } };
    stream.push({ type: "start", partial: { ...stamp, content: [] } });
    stream.push({ type: "toolcall_end", contentIndex: 0, toolCall: call,
                  partial: { ...stamp, content: [call] } });
    stream.push({ type: "done", reason: "toolUse",
                  message: { ...stamp, content: [call], stopReason: "toolUse" } });
  } else {
    stream.push({ type: "start", partial: { ...stamp, content: [] } });
    stream.push({ type: "text_end", contentIndex: 0, content: "probe done",
                  partial: { ...stamp, content: [{ type: "text", text: "probe done" }] } });
    stream.push({ type: "done", reason: "stop",
                  message: { ...stamp, content: [{ type: "text", text: "probe done" }] } });
  }
  return stream;
}

try {
  // A scripted model runtime: the session's auth gate sees a configured
  // provider, and every stream request is answered locally by scriptedStream.
  const model = { id: "probe-model", name: "probe model", api: "openai-completions",
    provider: "probe", baseUrl: "http://127.0.0.1:9/", input: ["text"],
    cost: { input: 0, output: 0 }, reasoning: false, contextWindow: 100000,
    maxTokens: 4096 };
  const modelRuntime = { streamSimple: scriptedStream, getModel: () => model,
    hasConfiguredAuth: () => true, checkAuth: async () => ({}),
    isUsingOAuth: () => false };
  const loader = new DefaultResourceLoader({ cwd: work, agentDir,
    additionalExtensionPaths: [],
    extensionFactories: [(pi) => {
      pi.on("tool_result", (event) => {
        if (event.toolName !== "bash") return;
        const texts = (event.content || []).filter((part) => part && part.type === "text")
          .map((part) => String(part.text ?? ""));
        const text = texts.join("\n");
        const structured = (event.structuredContent && typeof event.structuredContent === "object")
          ? event.structuredContent : {};
        let fullBytes = null;
        if (typeof event.details?.fullOutputPath === "string" && event.details.fullOutputPath) {
          try { fullBytes = statSync(event.details.fullOutputPath).size; } catch { fullBytes = "unreadable"; }
        }
        seen.push({ command: event.input?.command, is_error: event.isError === true,
          exit_code: typeof structured.exit_code === "number" ? structured.exit_code : null,
          timed_out: /Command timed out after \d+ seconds?/.test(text),
          content_bytes: Buffer.byteLength(text, "utf8"),
          structured_output_bytes: typeof structured.output === "string"
            ? Buffer.byteLength(structured.output, "utf8") : null,
          structured_truncated: structured.truncated === true,
          full_output_path: event.details?.fullOutputPath ?? null,
          full_output_path_bytes: fullBytes,
          content_status_suffix: /Command (exited with code -?\d+|timed out after \d+ seconds?)/.test(text)
            ? (text.match(/Command (exited with code -?\d+|timed out after \d+ seconds?)/) || [null])[0] : null });
      });
    }] });
  await loader.reload();
  const { session } = await createAgentSession({ cwd: work, agentDir, model,
    modelRuntime, thinkingLevel: "low", tools: ["bash"],
    sessionManager: SessionManager.inMemory(), resourceLoader: loader,
    settingsManager: undefined });
  const unsub = session.subscribe((event) => {
    if (process.env.RTK_PROBE_DEBUG && event.type !== "message_update")
      console.error("EV", event.type, event.isError ?? "");
  });
  try {
    await session.prompt("run the probe commands");
  } finally {
    unsub();
    session.dispose();
  }
  for (let i = 0; i < seen.length && i < CASES.length; i++) {
    const item = seen[i];
    if (CASES[i].timed_out) {
      // The timeout path drops every complete-output source; the event's own
      // markers are all the evidence there is.
      item.complete_source = "none";
      item.full_output_path_dropped = item.full_output_path === null;
      item.structured_present = item.structured_output_bytes !== null;
      continue;
    }
    const expected = Buffer.byteLength(CASES[i].complete, "utf8");
    item.content_is_complete = item.content_bytes >= expected;
    item.expected_bytes = expected;
    item.complete_source = item.full_output_path_bytes === expected ? "full_output_path"
      : item.structured_output_bytes === expected ? "structured_output"
      : item.content_bytes >= expected ? "content" : "none";
  }
  console.log(JSON.stringify({ pi_package: PACKAGE, cases: seen }, null, 2));
} catch (error) {
  console.error(String(error && error.stack || error));
  process.exitCode = 1;
} finally {
  rmSync(work, { recursive: true, force: true });
}
