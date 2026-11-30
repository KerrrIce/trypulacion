// Harness worker output filter (Stage 5 Task 6a): filters bash tool RESULTS
// through RTK on the tool_result event, never rewriting the command and never
// re-running it.
//
// The controller passes the pinned helper (agent_harness/output_filters.py),
// the interpreter, the call's scratch and the qualified rtk binary through the
// environment at load time; an incomplete environment is a setup error (the
// extension fails closed, exactly like graphify_query_extension.ts).
//
// Capture contract, qualified offline by tests/fixtures/rtk_probe.mjs against
// the installed Pi (1.4.0) without any model call: for a bash tool_result the
// complete output is available from `details.fullOutputPath` (set whenever
// Pi's display snapshot truncated; the file holds every byte), else from
// `structuredContent.output` (complete up to Pi's 1 MiB structured cap, and it
// excludes the "Command exited with code N" status line), else — the timeout
// path, where the tool throws and both sources are dropped — from the content
// text itself. The command is never executed again to recover any of it.
//
// The displayed text always begins with the helper's one-line header (real
// exit code / timeout and the raw artifact path), so a filter can never make a
// failed command look passed. The tool result's exit status and error flags
// stay exactly as Pi reported them. A command that is already an `rtk ...`
// invocation (the user's global ~/.pi/agent/extensions/rtk.ts rewrites bash
// commands on tool_call, and worker calls leave extension discovery on) is
// skipped: no double filtering. If the helper itself fails, the original
// result is left untouched — the raw artifact was still written first.
import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";

const HELPER = "AGENT_MANAGER_RTK_HELPER";
const PYTHON = "AGENT_MANAGER_RTK_PYTHON";
const SCRATCH = "AGENT_MANAGER_RTK_SCRATCH";
const RTK_BIN = "AGENT_MANAGER_RTK_BIN";
const TIMEOUT_MS = "AGENT_MANAGER_RTK_TIMEOUT_MS";
// The helper bounds one rtk pipe run itself; this outer margin bounds the
// whole helper process (record, selection, the pipe run and the manifest).
const DEFAULT_TIMEOUT_MS = 120000;
const RTK_COMMAND_RE = /^\s*rtk(\s|$)/;
const TIMED_OUT_RE = /Command timed out after \d+ seconds?/;
const EXIT_RE = /Command exited with code (-?\d+)\s*$/;

function fail(error: unknown): never {
  process.stderr.write("AGENT_MANAGER_SETUP_ERROR " + JSON.stringify({ error: String(error) }) + "\n");
  process.exit(78);
}

interface Outcome { ok: boolean; text: string; detail?: string }

function runHelper(python: string, helper: string, request: unknown, timeoutMs: number): Promise<Outcome> {
  return new Promise((resolve) => {
    const child = execFile(python, [helper, "filter"], {
      timeout: timeoutMs,
      maxBuffer: 64 * 1024 * 1024,
      windowsHide: true,
      env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
    }, (error: any, stdout: string, stderr: string) => {
      if (error) {
        const timedOut = error.killed && error.signal === "SIGTERM";
        resolve({ ok: false, text: "", detail: timedOut
          ? `filter helper timed out after ${timeoutMs} ms`
          : (stderr.trim() || String(error)).slice(0, 300) });
        return;
      }
      resolve({ ok: true, text: stdout.trim(), detail: stderr.trim() || undefined });
    });
    child.stdin?.end(JSON.stringify(request));
  });
}

function nextArtifact(outputs: string): string {
  let next = 1;
  try {
    for (const name of fs.readdirSync(outputs)) {
      const match = /^(\d+)\.txt$/.exec(name);
      if (match) next = Math.max(next, parseInt(match[1], 10) + 1);
    }
  } catch { /* first artifact: the mkdirSync below creates the directory */ }
  return path.join(outputs, `${next}.txt`);
}

function appendErrorLog(scratch: string, line: string): void {
  try {
    fs.appendFileSync(path.join(scratch, "outputs", "helper-errors.log"), line + "\n");
  } catch { /* a failed log append must never break the tool result */ }
}

export default async function (pi: any) {
  for (const name of [HELPER, PYTHON, SCRATCH]) {
    if (!process.env[name]) fail(new Error(`missing ${name}: the worker output filter is not configured for this call`));
  }
  const helper = process.env[HELPER] as string;
  const python = process.env[PYTHON] as string;
  const scratch = process.env[SCRATCH] as string;
  const requested = Number(process.env[TIMEOUT_MS]);
  const timeoutMs = Number.isFinite(requested) && requested > 0 ? requested : DEFAULT_TIMEOUT_MS;

  pi.on("tool_result", async (event: any) => {
    try {
      if (!event || event.toolName !== "bash") return;
      const command = String(event.input?.command ?? "");
      if (!command.trim()) return;
      // No double filtering: rtk's own Pi extension (discovered from
      // ~/.pi/agent/extensions) already rewrote this command to an rtk
      // invocation; its output is already compact.
      if (RTK_COMMAND_RE.test(command)) return;

      const structured = (event.structuredContent && typeof event.structuredContent === "object")
        ? event.structuredContent as Record<string, unknown> : {};
      const text = (event.content || [])
        .filter((part: any) => part && part.type === "text")
        .map((part: any) => String(part.text ?? "")).join("\n");
      let exitCode: number | null = typeof structured.exit_code === "number"
        ? structured.exit_code : null;
      if (exitCode === null) {
        const match = EXIT_RE.exec(text);
        if (match) exitCode = parseInt(match[1], 10);
      }
      // A successful (non-error) result that reports no exit code from either
      // source succeeded — record exit 0, never null (an error result without
      // a code keeps null; nothing is invented for a failure).
      if (exitCode === null && event.isError !== true) exitCode = 0;
      const timedOut = TIMED_OUT_RE.test(text);

      // The complete output, from whichever source is complete — never by
      // re-running the command.
      let raw: string | null = null;
      let source = "none";
      const full = (event.details as any)?.fullOutputPath;
      if (typeof full === "string" && full) {
        try { raw = fs.readFileSync(full, "utf8"); source = "full_output_path"; } catch { /* fall through */ }
      }
      if (raw === null && typeof structured.output === "string") {
        raw = structured.output;
        source = "structured_output";
      }
      if (raw === null) {
        raw = text;
        source = "content";
      }

      const outputs = path.join(scratch, "outputs");
      fs.mkdirSync(outputs, { recursive: true });
      const rawPath = nextArtifact(outputs);
      fs.writeFileSync(rawPath, raw, "utf8");

      const request = { scratch, raw_path: rawPath, command, exit_code: exitCode,
                        timed_out: timedOut, raw_output: raw, source,
                        ...(process.env[RTK_BIN] ? { rtk_bin: process.env[RTK_BIN] } : {}) };
      const outcome = await runHelper(python, helper, request, timeoutMs);
      if (!outcome.ok) {
        appendErrorLog(scratch, `${new Date().toISOString()} ${command.slice(0, 200)} :: ${outcome.detail}`);
        return; // Pi's own result stays; the raw artifact is already preserved
      }
      let result: any;
      try {
        result = JSON.parse(outcome.text);
      } catch {
        appendErrorLog(scratch, `${new Date().toISOString()} ${command.slice(0, 200)} :: helper printed no JSON`);
        return;
      }
      if (typeof result.displayed !== "string") return;
      const rawBytes = typeof result.raw_bytes === "number" ? result.raw_bytes : Buffer.byteLength(raw, "utf8");
      const displayedBytes = typeof result.displayed_bytes === "number"
        ? result.displayed_bytes : Buffer.byteLength(result.displayed, "utf8");
      const structuredOut: Record<string, unknown> = {
        output: result.displayed,
        truncated: rawBytes > displayedBytes,
        ...(rawBytes > displayedBytes ? { full_output_path: rawPath } : {}),
      };
      if (typeof structured.exit_code === "number") structuredOut.exit_code = structured.exit_code;
      if (typeof structured.wall_time_seconds === "number")
        structuredOut.wall_time_seconds = structured.wall_time_seconds;
      // Only the content and its structured mirror change; the exit status
      // and error flags stay exactly as Pi reported them.
      return { content: [{ type: "text", text: result.displayed }], structuredContent: structuredOut };
    } catch (error) {
      return; // never break a tool result over the filter
    }
  });
}
