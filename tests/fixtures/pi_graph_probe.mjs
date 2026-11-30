// Actual Pi resource discovery for a graph-selected manifest, plus one real
// graph_query execution against a tiny fixture binding. No session, provider
// or model request is ever made.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [runtime, manifestPath, cwd, agentDir] = process.argv.slice(2);
const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
const bindingPath = process.env.AGENT_MANAGER_GRAPH_BINDING;
assert.ok(bindingPath, 'AGENT_MANAGER_GRAPH_BINDING must name the fixture binding');
const binding = JSON.parse(readFileSync(bindingPath, 'utf8'));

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
// The manifest's -e leaves (memory, Ponytail, the graph leaf, plus the RTK
// output-filter leaf when the profile enables it) each load exactly once,
// beside the one discovered fixture adapter — the count derives from the
// manifest, the way production loads it.
assert.equal(loaded.extensions.length, manifest.native_extensions.length + 1,
  'every -e leaf exactly once plus the discovered MCP fixture, no duplicates: ' +
  JSON.stringify(loaded.extensions.map(e => e.resolvedPath ?? e.path)));
for (const path of manifest.native_extensions) {
  assert.equal(loaded.extensions.filter(e => e.path === path || e.resolvedPath === path).length, 1);
}
// The harness skill is the only added skill, and it is exactly graphify-query.
const skills = loader.getSkills().skills.map(s => s.name).sort();
assert.deepEqual(skills, ['graphify-query']);

const context = { cwd, ui: { notify() {}, setStatus() {} },
  sessionManager: { getSessionId: () => 'graph-probe', getSessionFile: () => undefined, getBranch: () => [] } };
async function emit(type, event) {
  for (const extension of loaded.extensions) {
    for (const handler of extension.handlers.get(type) ?? []) {
      const result = await handler({ type, ...event }, context);
      if (result?.systemPrompt) event.systemPrompt = result.systemPrompt;
    }
  }
}
// The memory lifecycle still initializes beside the graph leaf.
await emit('session_start', { reason: 'startup' });
const event = { systemPrompt: 'BASE', systemPromptOptions: { sections: {} } };
await emit('before_agent_start', event);
const prompt = event.systemPrompt + '\n' + Object.values(event.systemPromptOptions.sections).join('\n');
assert.match(prompt, /TEST GRAPH MEMORY CONTEXT/);
assert.match(prompt, /PONYTAIL MODE ACTIVE — level: full/);

const tools = new Map();
for (const extension of loaded.extensions) {
  for (const [name, tool] of extension.tools) {
    assert.ok(!tools.has(name), `duplicate tool ${name}`);
    tools.set(name, tool.definition ?? tool);
  }
}
// Exactly one new tool, graph_query, alongside the memory and MCP tools.
assert.deepEqual([...tools.keys()].sort(), ['graph_query', 'mcp', 'recall', 'remember']);
// Admission through the manifest's --tools list: reviewers keep graph_query
// but never bash or mcp.
assert.ok(manifest.tools.includes('graph_query'));
assert.equal(manifest.tools.filter(t => t === 'graph_query').length, 1);
if (['task_review', 'final_review'].includes(manifest.role)) {
  for (const denied of ['bash', 'write', 'edit', 'mcp']) {
    assert.ok(!manifest.tools.includes(denied), `reviewer must not have ${denied}`);
  }
}

async function run(params) {
  const result = await tools.get('graph_query').execute('graph-probe', params, undefined, undefined, context);
  const text = (result.content || []).filter(b => b.type === 'text').map(b => b.text).join('');
  return { result, outcome: JSON.parse(text.trim()) };
}
const graph = await run({ question: 'what does helper do' });
assert.ok(!graph.result.isError, JSON.stringify(graph.result));
assert.equal(graph.outcome.schema, 'agent-manager-graph-query/1');
assert.equal(graph.outcome.status, 'ok', JSON.stringify(graph.outcome));
assert.equal(graph.outcome.graph_id, binding.graph_id);
assert.equal(graph.outcome.binding.context, binding.context);
assert.ok(Array.isArray(graph.outcome.seeds) && graph.outcome.seeds.length >= 1);
const source = graph.outcome.sources.find(s => s.repository_relative === 'lib/core.py');
assert.ok(source, JSON.stringify(graph.outcome.sources));
assert.match(source.sha256, /^[0-9a-f]{64}$/);
assert.equal(graph.outcome.freshness.state,
  binding.context === 'immutable_export' ? 'matches_reviewed_snapshot' : 'matches_working_tree');
assert.ok(graph.outcome.note.includes('navigation hints'));

// No_match stays a normal result, and the model cannot smuggle graph paths,
// executables or build options through the tool.
const noMatch = await run({ question: 'frobnicate zebra widget' });
assert.ok(!noMatch.result.isError);
assert.equal(noMatch.outcome.status, 'no_match');
for (const extra of [{}, { question: 'q', graph: '/tmp/graph.json' },
                      { question: 'q', python: '/bin/sh' }, { question: 'q', build: true },
                      { question: 'q', prepare: 'now' }]) {
  const refused = await tools.get('graph_query').execute('graph-probe', extra, undefined, undefined, context);
  assert.ok(!refused.isError, JSON.stringify(refused));
  const outcome = JSON.parse(refused.content.filter(b => b.type === 'text').map(b => b.text).join(''));
  assert.equal(outcome.status, 'invalid_query', JSON.stringify(extra));
}
console.log(JSON.stringify({ native: true, graph: true, extensions: loaded.extensions.length,
  skills, tools: [...tools.keys()], status: graph.outcome.status,
  freshness: graph.outcome.freshness.state, role: manifest.role, modelCalls: 0 }));
