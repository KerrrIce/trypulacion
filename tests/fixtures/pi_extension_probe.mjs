// Real Pi loader/callback exercise, with no session, provider, or model request.
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { readFileSync } from 'node:fs';

const [runtimeRoot, extensionPath, cwd, manifestPath] = process.argv.slice(2);
let loaded;
if (manifestPath) {
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
  const { DefaultResourceLoader } = await import(pathToFileURL(`${runtimeRoot}/dist/core/resource-loader.js`));
  const { SettingsManager } = await import(pathToFileURL(`${runtimeRoot}/dist/core/settings-manager.js`));
  const loader = new DefaultResourceLoader({ cwd, agentDir: `${cwd}/pi`, settingsManager: SettingsManager.inMemory(),
    noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
    additionalExtensionPaths: [extensionPath], additionalSkillPaths: manifest.skill_paths,
    appendSystemPrompt: [manifest.pony_prompt] });
  await loader.reload();
  loaded = loader.getExtensions();
  assert.equal(loader.getSkills().skills.length, manifest.skills.length);
  assert.equal(loader.getAgentsFiles().agentsFiles.length, 0);
  assert.equal(loader.getPrompts().prompts.length, 0);
  assert.match(JSON.stringify(loader.getAppendSystemPrompt()), /PONYTAIL MODE ACTIVE/);
} else {
  const { loadExtensions } = await import(pathToFileURL(`${runtimeRoot}/dist/core/extensions/loader.js`));
  loaded = await loadExtensions([extensionPath], cwd);
}
assert.deepEqual(loaded.errors, []);
assert.equal(loaded.extensions.length, 1);
const extension = loaded.extensions[0];
const context = {
  cwd,
  ui: { notify() {}, setStatus() {} },
  sessionManager: { getSessionId: () => 'probe-session', getSessionFile: () => undefined },
};
async function emit(type, event = {}) {
  let result;
  for (const handler of extension.handlers.get(type) ?? []) {
    result = await handler({ type, ...event }, context) ?? result;
  }
  return result;
}
for (const reason of ['startup', 'resume', 'fork', 'new']) {
  await emit('session_start', { reason });
  for (let turn = 0; turn < 2; turn++) {
    const result = await emit('before_agent_start', { systemPrompt: 'PONYTAIL BASE' });
    assert.match(result.systemPrompt, /PONYTAIL BASE/);
    assert.match(result.systemPrompt, /TEST MEMORY CONTEXT/);
  }
}
await emit('session_compact');
assert.match((await emit('before_agent_start', { systemPrompt: 'PONYTAIL BASE' })).systemPrompt,
  /TEST MEMORY CONTEXT/);
for (const name of ['remember', 'recall']) {
  const registered = extension.tools.get(name);
  assert.ok(registered, name);
  const tool = registered.definition ?? registered;
  const result = await tool.execute('probe', name === 'remember' ? { thought: 'test' } : { memory_id: 'm01' },
    undefined, undefined, context);
  assert.ok(!result.isError, name);
}
console.log(JSON.stringify({ ready: true, tools: [...extension.tools.keys()], lifecycle: 'passed' }));
