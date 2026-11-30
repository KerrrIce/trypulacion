// Actual Pi resource discovery and native hooks; no session/provider/model request.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [runtime, manifestPath, cwd, agentDir] = process.argv.slice(2);
const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
const { DefaultResourceLoader } = await import(pathToFileURL(`${runtime}/dist/core/resource-loader.js`));
const { SettingsManager } = await import(pathToFileURL(`${runtime}/dist/core/settings-manager.js`));
const loader = new DefaultResourceLoader({ cwd, agentDir,
  settingsManager: SettingsManager.create(cwd, agentDir, { projectTrusted: true }),
  noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
  additionalExtensionPaths: manifest.native_extensions, additionalSkillPaths: manifest.skill_paths,
});
await loader.reload();
const loaded = loader.getExtensions();
assert.deepEqual(loaded.errors, []);
// The manifest's -e leaves (memory, Ponytail, plus the RTK output-filter
// leaf when the profile enables it) each load exactly once, beside the one
// discovered fixture adapter — the count derives from the manifest, the way
// production loads it.
assert.equal(loaded.extensions.length, manifest.native_extensions.length + 1,
  'every -e leaf exactly once plus the discovered MCP fixture, no duplicates: ' +
  JSON.stringify(loaded.extensions.map(e => e.resolvedPath ?? e.path)));
for (const path of manifest.native_extensions) {
  assert.equal(loaded.extensions.filter(e => e.path === path || e.resolvedPath === path).length, 1);
}
assert.deepEqual(loader.getSkills().skills.map(s => s.name).sort(),
  ['error-handling', 'ponytail-review', 'verification-before-completion']);

const context = { cwd, ui: { notify() {}, setStatus() {} },
  sessionManager: { getSessionId: () => 'native-probe', getSessionFile: () => undefined, getBranch: () => [] } };
async function emit(type, event) {
  for (const extension of loaded.extensions) {
    for (const handler of extension.handlers.get(type) ?? []) {
      const result = await handler({ type, ...event }, context);
      if (result?.systemPrompt) event.systemPrompt = result.systemPrompt;
    }
  }
}
await emit('session_start', { reason: 'startup' });
const event = { systemPrompt: 'BASE', systemPromptOptions: { sections: {} } };
await emit('before_agent_start', event);
const prompt = event.systemPrompt + '\n' + Object.values(event.systemPromptOptions.sections).join('\n');
assert.match(prompt, /TEST MEMORY CONTEXT/);
assert.match(prompt, /PONYTAIL MODE ACTIVE — level: full/);
assert.equal(prompt.match(/PONYTAIL MODE ACTIVE/g).length, 1);
assert.equal(prompt.match(/TEST MEMORY CONTEXT/g).length, 1);
assert.ok(!prompt.includes('superpowers:using-superpowers bootstrap for pi'));

const tools = new Map();
for (const extension of loaded.extensions) {
  for (const [name, tool] of extension.tools) {
    assert.ok(!tools.has(name), `duplicate tool ${name}`);
    tools.set(name, tool.definition ?? tool);
  }
}
assert.deepEqual([...tools.keys()].sort(), ['mcp', 'recall', 'remember']);
for (const [name, params] of [['remember', { thought: 'fixture native observation' }],
                            ['recall', { memory_id: 'm01' }], ['mcp', {}]]) {
  const result = await tools.get(name).execute('native-probe', params, undefined, undefined, context);
  assert.ok(!result.isError, name);
}
console.log(JSON.stringify({ native: true, extensions: loaded.extensions.length,
  skills: loader.getSkills().skills.map(s => s.name), tools: [...tools.keys()], modelCalls: 0 }));
