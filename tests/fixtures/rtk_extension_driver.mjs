// Stage 5 Task 6a test driver: load the real rtk_extension.ts with node's
// native type stripping, hand it a minimal ExtensionAPI, and dispatch one
// tool_result event from a JSON file (or verify the load-time fail-closed
// exit when the environment is incomplete).
//
// Usage: node rtk_extension_driver.mjs <extension.ts> <event.json>
// On success prints one JSON document: whether the handler replaced the
// result, what it returned, and the filter manifest it wrote under
// AGENT_MANAGER_RTK_SCRATCH (the raw-output source it chose).
import { readFileSync } from "node:fs";

const [, , extensionPath, eventPath] = process.argv;
const event = eventPath ? JSON.parse(readFileSync(eventPath, "utf8")) : null;

const handlers = {};
const pi = { on(type, handler) { (handlers[type] ||= []).push(handler); } };

const module = await import(extensionPath);
await module.default(pi);

const handler = (handlers.tool_result || [])[0];
let replaced = false;
let result = null;
if (handler && event) {
  result = (await handler(event, { signal: undefined })) ?? null;
  replaced = result != null;
}
let manifest = null;
try {
  manifest = readFileSync(`${process.env.AGENT_MANAGER_RTK_SCRATCH}/outputs/manifest.jsonl`, "utf8")
    .trim().split("\n").filter(Boolean).map((line) => JSON.parse(line));
} catch { /* no manifest: the handler skipped or the helper failed */ }
console.log(JSON.stringify({ replaced, result, manifest }, null, 2));
