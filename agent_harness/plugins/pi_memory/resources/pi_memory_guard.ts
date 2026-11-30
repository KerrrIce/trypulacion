// The controller substitutes a pinned upstream module path; no global discovery.
export default async function (pi: any) {
  const fail = (error: unknown): never => {
    process.stderr.write("AGENT_MANAGER_SETUP_ERROR " + JSON.stringify({ error: String(error) }) + "\n");
    process.exit(78);
  };
  let memoryExtension: any;
  try {
    memoryExtension = (await import(__MEMORY_EXTENSION__)).default;
  } catch (error) {
    fail(error);
  }
  const definitions = new Map<string, any>();
  const registered = new Set<string>();
  let beforeStart: any;
  let ready = false;
  let memorySuffix = "";
  let commandsRegistered = false;

  function initialize() {
    const adapter = Object.create(pi);
    adapter.on = (event: string, handler: any) => {
      if (event !== "before_agent_start") {
        throw new Error(`Unsupported pi-memory lifecycle hook: ${event}; review the source update`);
      }
      beforeStart = handler;
    };
    adapter.registerTool = (definition: any) => {
      if (!["remember", "recall"].includes(definition.name)) {
        throw new Error(`Unadmitted pi-memory tool: ${definition.name}`);
      }
      definitions.set(definition.name, definition);
      if (registered.has(definition.name)) return;
      registered.add(definition.name);
      pi.registerTool({
        ...definition,
        execute: async (...args: any[]) => {
          if (!ready) throw new Error("Required memory is not ready");
          return definitions.get(definition.name).execute(...args);
        },
      });
    };
    adapter.registerCommand = (...args: any[]) => {
      if (!commandsRegistered) pi.registerCommand(...args);
    };
    memoryExtension(adapter);
    commandsRegistered = true;
    if (!beforeStart || !definitions.has("remember") || !definitions.has("recall")) {
      throw new Error("pi-memory does not provide the required hook and tools");
    }
  }

  try { initialize(); } catch (error) { fail(error); }
  const reset = () => {
    ready = false;
    memorySuffix = "";
    try { initialize(); } catch (error) { fail(error); }
  };
  pi.on("session_start", reset);
  pi.on("session_compact", reset);
  pi.on("before_agent_start", async (event: any, context: any) => {
    try {
      const result = await beforeStart(event, context);
      if (typeof result?.systemPrompt === "string" && result.systemPrompt.startsWith(event.systemPrompt)) {
        memorySuffix = result.systemPrompt.slice(event.systemPrompt.length);
      }
      if (!memorySuffix.trim()) throw new Error("Required memory render did not provide context");
      ready = true;
      process.stderr.write("AGENT_MANAGER_MEMORY_READY\n");
      return { ...result, systemPrompt: event.systemPrompt + memorySuffix };
    } catch (error) {
      // Pi catches hook exceptions and continues. Exit before the model request instead.
      fail(error);
    }
  });
  pi.on("tool_call", () => ready ? undefined : { block: true, reason: "Required memory is not ready" });
}
