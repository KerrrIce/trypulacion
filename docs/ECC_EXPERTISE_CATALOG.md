# ECC expertise for trypulacion

Prepared 2026-10-25 from the local ECC 2.2.3 checkout at commit `90606c8315ee09cafc303515c5f33024db6b9882`; refined 2026-10-27 to match setup-dev-repo's role-specific availability. The source snapshot was clean and contained 311 top-level `skills/*/SKILL.md` files. The [complete inventory](ECC_SKILL_INVENTORY.json) records every name, description, source path, and SKILL.md hash; its source hashes remain a dated research snapshot, not a claim about future runtime bytes.

This is an applicability catalogue, not a claim of model behavior. The initial 13 main/eight worker candidates now have a scoped [admission review](ECC_ADMISSION_REVIEW.md); the remaining inventory entries stay pending. Only the admitted, role-eligible project subset appears in the runtime catalogue. Inventory provenance is ECC's local source; applicability recommendations are this plan's assessment.

The harness can use ECC skill text as expertise with ordinary read/edit/shell tools. A skill's frontmatter does not create a tool, authorize an installation, provision credentials, or convert a Claude agent into a Pi agent. Keep the full ECC extension, hooks, commands, memory system, and orchestration framework disabled by default. See the [integration plan](plans/SUPERPOWERS_INTEGRATION_PLAN.md).

## What setup already makes available

Setup provisions native skill links for the main agents and exports available worker directories through `.dev-repo.json`. The harness consumes those resources; it does not reinstall ECC, add global skill links, or populate the runtime catalogue from all 311 inventory entries.

The following eight skills are available to both the main agent and default Pi tasks after admission: `python-patterns`, `error-handling`, `content-hash-cache-pattern`, `regex-vs-llm-structured-text`, `security-review`, `agent-security-hardening`, `coding-standards`, and `change-impact`.

Five additional skills are available to the main agent only by default: `agent-harness-construction`, `contract-first`, `agent-introspection-debugging`, `module-regression`, and `ai-regression-testing`. These give the main agent 13 candidates in total. The last five are not automatically eligible for a Pi reviewer, verifier, or implementer merely because their expertise would be useful there.

The resolver admits this initial role-specific set with the documented constraints. At runtime, the main agent selects only the expertise needed by a task; the controller checks the intersection of project availability, admission, and role eligibility. Main-only or broader inventory expertise requires an explicit operator-approved profile/manifest and registry expansion before it can be delegated.

Superpowers task skills are separate harness workflow resources. Ponytail and pi-memory are required Pi baselines, not optional ECC selections. An empty ECC selection never turns those baselines off. Ordinary interactive Pi retains the packages/skills configured by setup; its package availability does not itself activate memory inside the restricted harness worker.

## Recommended starting candidates for this harness itself

These are the initial admitted candidates, not 13 instructions to inject into every call. The main agent normally chooses only the few that match a stage.

| Expertise / exact skill | Good use here | Suggested role | Conditions |
| --- | --- | --- | --- |
| `agent-harness-construction` | Improve tool definitions, action spaces, and observation formats. | Main | Main-only in the initial setup; preserve the harness's fixed worker and permission model. |
| `agent-introspection-debugging` | Diagnose looping runs, repeated failures, and ineffective retries from trace evidence. | Main | Main-only in the initial setup; no autonomous provider changes or extra model calls. |
| `agent-security-hardening` | Review tool boundaries, identifiers, memory input, credentials, and worker actions. | Main, implementer, reviewer | Use defensive guidance; validate controls with real boundary tests. |
| `change-impact` | Trace callers, schemas, configuration, persistence, and affected tests before changing shared code. | Main, investigator, reviewer | Existing authorized reads/tests suffice; no new network or external-write authority. |
| `python-patterns` | Review Python implementation and idioms. | Implementer, reviewer | Follow current project conventions; examples mentioning optional linters do not authorize installation. |
| `error-handling` | Design failure classification, retries, timeouts, and actionable setup errors. | Implementer, reviewer | Avoid introducing circuit breakers or abstractions absent an actual need. |
| `coding-standards` | Focused naming/readability/code-quality review. | Implementer, reviewer | Repository conventions and Ponytail take precedence over broad style churn. |
| `contract-first` | Keep plan/review JSON schemas, consumers, and CLI data aligned. | Main | Main-only in the initial setup. Hand the agreed contract to workers as task context; do not start another orchestration process. |
| `content-hash-cache-pattern` | Hash and cache reproducible skill/prompt/source bundles. | Implementer, reviewer | Apply only where source reproducibility needs it. |
| `regex-vs-llm-structured-text` | Choose deterministic parsing for CLI JSON, logs, and small structured formats. | Investigator, implementer | Do not replace existing robust parsers merely to apply the skill. |
| `module-regression` | Select affected downstream regression checks for shared modules. | Main | Main-only in the initial setup. Pass selected acceptance checks to Pi; create a ledger only if agreed. |
| `ai-regression-testing` | Plan tests for failure modes an implementer and same-model reviewer might both miss. | Main | Main-only in the initial setup. Turn applicable ideas into task requirements; API/mock guidance is project-dependent. |
| `security-review` | Review untrusted input, path handling, subprocess construction, and secrets. | Implementer, reviewer | Many examples assume web frameworks. Apply the relevant checks, not an unrelated web stack. |

## Expertise available for projects managed by this harness

The target repository determines relevance. A Python controller does not prevent a Pi worker from using React, Go, Java, or database expertise in a different project. The entries below are expansion candidates, not additions to the default eight-skill worker catalogue. First obtain an operator-approved profile/manifest and registry expansion, then select only guidance compatible with the project's dependencies and tools.

| Area | Candidate skill directories | Admission / operating conditions |
| --- | --- | --- |
| Python applications | `python-patterns`, `python-testing`, `fastapi-patterns`, `django-patterns`, `django-celery`, `django-security`, `django-tdd`, `django-verification` | `python-testing` assumes pytest and coverage targets. This harness uses unittest: do not attach it by default or migrate the test stack. Framework skills require a matching project. |
| JavaScript/TypeScript backends | `backend-patterns`, `nestjs-patterns`, `bun-runtime`, `tinystruct-patterns`, `error-handling` | Backend patterns primarily target Node/Express/Next.js. Runtime/dependency availability must be checked. |
| Go | `golang-patterns`, `golang-testing` | Use the repository's Go version, tooling, and conventions. |
| Rust | `rust-patterns`, `rust-testing` | Requires the project's Rust toolchain; no automatic dependency updates. |
| C/C++ | `cpp-coding-standards`, `cpp-testing` | Check compiler, build system, and existing test framework. |
| .NET/F# | `dotnet-patterns`, `csharp-testing`, `fsharp-testing` | Requires the target SDK and test tooling. |
| JVM backend services | `java-coding-standards`, `springboot-patterns`, `springboot-security`, `springboot-tdd`, `springboot-verification`, `quarkus-patterns`, `quarkus-security`, `quarkus-tdd`, `quarkus-verification`, `jpa-patterns`, `mybatis-patterns` | Match the actual framework, persistence model, and build tools. TDD/verification content supplements the chosen Superpowers workflow. |
| Kotlin | `kotlin-patterns`, `kotlin-testing`, `kotlin-coroutines-flows`, `kotlin-exposed-patterns`, `kotlin-ktor-patterns` | Match JVM/Android/Compose/Exposed/Ktor context. |
| PHP/Ruby/Perl | `laravel-patterns`, `laravel-plugin-discovery`, `laravel-security`, `laravel-tdd`, `laravel-verification`, `rails-patterns`, `perl-patterns`, `perl-security`, `perl-testing` | Match project tools; broad framework setup is not implied by skill selection. |
| React and web UI | `frontend-patterns`, `react-patterns`, `react-performance`, `react-testing`, `nextjs-turbopack`, `vite-patterns`, `angular-developer`, `vue-patterns`, `nuxt4-patterns`, `ui-to-vue` | Select the actual framework. Build/test commands remain project-specific. |
| UI design and accessibility | `accessibility`, `frontend-a11y`, `design-system`, `frontend-design-direction`, `make-interfaces-feel-better`, `liquid-glass-design`, `motion-foundations`, `motion-patterns`, `motion-advanced` | Good as task guidance; browser/image/design-service capabilities are separate dependencies. No implementation should sacrifice accessibility to reduce diff size. |
| Mobile | `android-clean-architecture`, `compose-multiplatform-patterns`, `react-native-patterns`, `dart-flutter-patterns`, `flutter-dart-code-review`, `swiftui-patterns`, `swift-concurrency-6-2`, `swift-actor-persistence`, `swift-protocol-di-testing`, `foundation-models-on-device` | Require matching platform SDKs, simulators/devices where tests need them, and an appropriate host OS. |
| API and architecture | `api-design`, `api-connector-builder`, `contract-first`, `hexagonal-architecture`, `architecture-decision-records`, `latency-critical-systems`, `data-throughput-accelerator` | Main agent owns architecture decisions and contract scope; workers implement assigned decisions. External API work needs configured access. |
| Data and persistence | `database-migrations`, `postgres-patterns`, `mysql-patterns`, `redis-patterns`, `clickhouse-io`, `prisma-patterns` | Inspect actual database versions and schemas. Credentials, real data mutations, migrations, and rollback approval are separate from loading guidance. |
| Testing and regression | `ai-regression-testing`, `module-regression`, `test-collaboration`, language-specific testing skills, `e2e-testing` | Keep one TDD/process owner. E2E execution needs a test environment and browser/runtime support. |
| Deployment and infrastructure | `docker-patterns`, `kubernetes-patterns`, `deployment-patterns`, `uncloud`, `generating-python-installer`, `flox-environments`, `config-gc` | Local configuration/build analysis can be delegated; actual deploy, cleanup, package installation, or remote writes require their own authorization. |
| Project understanding and style | `code-tour`, `codebase-onboarding`, `change-impact`, `inherit-legacy-style`, `brownfield-retrospective`, `i18n-sync`, `docs-governance`, `living-docs-governance` | Some generate documents or ask the user questions. Main agent approves scope; do not create new CLAUDE.md/style/ledger files merely because a skill suggests them. |
| Agent engineering and evaluation | `agent-harness-construction`, `agent-introspection-debugging`, `agent-security-hardening`, `agent-architecture-audit`, `eval-harness`, `agent-eval`, `agent-self-evaluation`, `benchmark`, `benchmark-methodology`, `benchmark-optimization-loop`, `cost-aware-llm-pipeline`, `prompt-caching-strategy` | Definition/design and local deterministic evals are useful. Skills that call models, compare providers, or run benchmarks require a separately authorized evaluation task and usage budget. They cannot change the fixed worker model. |
| Skill maintenance | `skill-host-compat`, `skill-stocktake`, `skill-comply`, `rules-distill` | Main-led maintenance; compatibility lint for one host is not proof of Pi behavior. No automatic skill installation or global-rule edits. |

## Expertise requiring an integration beyond the current worker

These may be useful, but their names must not appear as "ready" merely because their Markdown exists.

| Dependency | Examples | Why conditional |
| --- | --- | --- |
| Browser automation / screenshots | `browser-qa`, `click-path-audit`, `ui-demo`, `windows-desktop-e2e`, `workspace-surface-audit` | Current workers have no browser/computer-use tool. A shell-driven browser test is possible only if the target project already has suitable tools and authorization; Windows checks need the correct OS. |
| Web/search services | `documentation-lookup`, `deep-research`, `exa-search`, `research-ops`, `osint-investigation`, `market-research` | Network being open does not supply a search/MCP tool or paid credentials. The main agent may research and hand off bounded evidence. |
| External code quality/security tools | `codehealth-mcp`, `plankton-code-quality`, `mcp-dependency-review`, `security-scan`, `security-bounty-hunter` | `security-scan` specifically targets Claude configuration through AgentShield. Verify installed binaries/services, correct scope, and authorization; do not install on skill activation. |
| MCP/server engineering | `mcp-server-patterns`, `agent-runtime-gateway-smoke-test` | Writing/testing an MCP server locally is a possible task. Using an MCP server inside Pi requires an explicitly supported integration; no blanket MCP enablement. |
| Git/issue/service integrations | `github-ops`, `jira-integration`, `git-workflow`, `conventional-commit-review`, `google-workspace-ops`, `email-ops`, `messages-ops`, `x-api`, `social-publisher`, `unified-notifications-ops` | Require tools/accounts and sometimes sending/publishing authority. Read-only analysis and drafting are distinct from external actions. |
| Media and document tooling | `frontend-slides`, `remotion-video-creation`, `video-editing`, `videodb`, `manim-video`, `blender-motion-state-inspection`, `fal-ai-media`, `tasteforge-video`, `nutrient-document-processing`, `esign-field-placement`, `visa-doc-translate` | Require relevant runtimes, assets, APIs, document tools, or services. Expertise text alone does not implement those integrations. |
| ML/scientific workflows | `pytorch-patterns`, `mle-workflow`, `ml-adoption-playbook`, `bengali-nlp`, `recsys-pipeline-architect`, `social-graph-ranker`, `scientific-db-pubmed-database`, `scientific-db-uspto-database`, `scientific-pkg-gget`, `scientific-thinking-literature-review`, `scientific-thinking-scholar-evaluation` | Require datasets, libraries, compute, or database access. Long runs and model/API usage must be part of the stage acceptance and limits. |
| Network/real infrastructure operations | `cisco-ios-patterns`, `netmiko-ssh-automation`, `network-bgp-diagnostics`, `network-config-validation`, `network-interface-health`, `homelab-network-readiness`, `homelab-network-setup`, `homelab-pihole-dns`, `homelab-vlan-segmentation`, `homelab-wireguard-vpn` | Need explicit target devices/accounts and operational permissions. Do not treat open network access as permission to configure devices. |
| Business/domain work | `product-capability`, `product-lens`, `brand-discovery`, `brand-voice`, `seo`, `competitive-platform-analysis`, `competitive-report-structure`, `article-writing`, `content-engine`, `investor-materials`, `inventory-demand-planning`, `production-scheduling`, `quality-nonconformance`, `customer-billing-ops`, `customs-trade-compliance`, `finance-billing-ops`, `healthcare-phi-compliance`, `hipaa-compliance`, `healthcare-cdss-patterns`, `healthcare-emr-patterns`, `healthcare-eval-harness`, `defi-amm-security`, `evm-token-decimals`, `nodejs-keccak256` | Can supply project-specific reasoning if the objective needs it. Validate sensitive domain requirements and external sources; these are not baseline coding instructions. |

Additional domain/tool skills are recorded in the full 311-entry inventory. Unlisted entries have not been rejected; their applicability is unassessed until a concrete task warrants review.

## Main-agent guidance and deliberate exclusions

| Skill or family | Default treatment |
| --- | --- |
| `search-first` | Main-agent candidate after dispatch adaptation. Its current description launches a researcher agent; route that through the harness or use existing authorized research tools. Do not load as an unadapted worker instruction. |
| `context-budget`, `token-budget-advisor`, `token-card`, `cost-tracking`, `ecc-tools-cost-audit`, `strategic-compact` | Main/maintenance candidates only after verifying each host's actual telemetry and persistence behavior. Do not invent usage meters for Pi or overwrite harness handoffs. |
| `intent-driven-development`, `blueprint`, `context-and-decisions`, `recursive-decision-ledger`, `story-lifecycle`, `delivery-gate`, `project-flow-ops`, `production-audit` | Optional main-agent references. Preserve Superpowers and the harness store as the active workflow/progress authority; document any intentionally adopted artifact. |
| `tdd-workflow`, `verification-loop` | Do not enable alongside the selected Superpowers process by default. Review as an explicit alternative or use bounded language-specific details; do not stack contradictory coverage/tool requirements. |
| `continuous-learning` | Deprecated upstream; exclude. |
| `continuous-learning-v2`, `unified-memory`, `knowledge-ops`, `growth-log` | Do not enable as automatic learning/memory systems. pi-memory is the chosen persistent-memory integration. A separate maintenance task may inspect these designs. |
| `dev-team`, `team-builder`, `team-agent-orchestration`, `council`, `council-multi-model`, `claude-devfleet`, `dmux-workflows`, `plan-orchestrate`, `plan-canvas`, `orch-pipeline`, `orch-add-feature`, `orch-build-mvp`, `orch-change-feature`, `orch-fix-defect`, `orch-refine-code`, `ralphinho-rfc-pipeline`, `parallel-execution-optimizer` | Exclude automatic execution. They introduce additional coordinators, provider/model choices, parallelism, or lifecycle systems. Extract domain advice only through a reviewed adapter if a task warrants it. |
| `agentic-os`, `autonomous-agent-harness`, `autonomous-loops`, `continuous-agent-loop`, `dynamic-workflow-mode`, `santa-method`, `gan-style-harness` | Exclude as competing autonomous workflow layers. The main agent already has Superpowers and trypulacion. |
| `configure-ecc`, `ecc-guide`, `ecc-recipes`, `skill-scout`, `hookify-rules`, `repo-scan`, `deepseek-harness-setup`, `hermes-imports`, `openclaw-persona-forge`, `nanoclaw-repl`, `nasiko-control-plane`, `ito-compute`, `ito-training`, `ito-inference`, `ito-baskets` | Setup/control-plane/pointer workflows, not portable task expertise. `repo-scan` is an installer pointer, not the audit itself. Keep off unless separately requested and dependencies/side effects are reviewed. |
| `operator-approval-loop`, `safety-guard`, `gateguard` | Do not install replacement approval/safety hooks. Review their ideas in a dedicated task if useful; existing user-controlled approvals and OS boundaries remain authoritative. |
| ECC `agents/*.md` | Reference material for future role adapters. The Claude `model`/`tools` frontmatter is not executable Pi configuration. Current reviewer calls use the Superpowers reviewer role, with explicitly selected ECC expertise. |

## How the main agent selects expertise

1. Identify the stage's actual language/framework, risk, deliverable, and existing tools.
2. Query the role-eligible admitted catalogue within the current project's availability and inspect relevant skill bodies. Reuse setup's main-agent links. Prefer a few complementary entries over loading a broad suite; do not expand Pi's eight defaults from the research inventory.
3. Resolve support files/dependencies and check conflicts with Superpowers, Ponytail, repository conventions, memory, and the stage's tools.
4. Select namespaced IDs in the stage. The controller validates them against the project's worker projection and records the setup root, available and selected sets, effective tools, and source hashes before launch. Main-agent activation is tracked separately from Pi assignment.
5. On revision, change expertise only through the same validation. Retrying/resuming a call keeps its pinned baseline; intentional source/selection changes are recorded as a new attempt.

Suggested examples after admission:

- Worker parser/retry change: `ecc:python-patterns` + `ecc:error-handling` + the assigned Superpowers TDD/verification skills.
- Plugin boundary change: `ecc:agent-security-hardening` + `ecc:change-impact`.
- Plan/review schema change: the main agent uses `ecc:contract-first` and passes the agreed schema to a worker using `ecc:python-patterns` and, where relevant, `ecc:error-handling`.
- Agent getting stuck: the main agent uses `ecc:agent-introspection-debugging`; it can assign Superpowers systematic debugging with `ecc:error-handling` or `ecc:change-impact` to a Pi investigator.
- React project task: after an explicit profile/registry expansion, select the matching React skill and applicable accessibility expertise. Do not infer permission to add it from the 311-entry inventory, or attach Python controller skills merely because the controller is Python.

No candidate is automatically required for every stage. The operator controls catalogue admission and allowed integrations; the main agent controls activation and delegation within that policy.

## Adapted expertise: strategic-compact (Stage 5 Task 5)

The compaction-pressure policy (`agent_harness/context_policy.py` plus the
usage adapters in `agent_harness/host_context.py`) is an adapter of one ECC
skill, not an enablement of it.

- **Exact source**: `~/Harness/GhClonedTools/ECC/skills/strategic-compact/SKILL.md`
  (the configured `integration_sources.ecc` checkout) at commit
  `d2ef2680594f9a17526a6e1a2e18b3d242c5d17b`, MIT License (Copyright (c) 2026
  Affaan Mustafa). Read locally; never fetched from the network.
- **What was adapted**: compact at phase boundaries rather than arbitrary
  auto-compaction points; measure context pressure from real host telemetry
  (input + cache tokens of the latest turn) instead of tool-call counts; an
  explicit budget lowers the effective threshold. What was deliberately not
  taken: any LLM summarization, any second summary, any hard-coded model
  window, any edit-count trigger.
- **Adapter qualification**: offline fixtures pass (synthetic Codex rollout
  `token_count` events with `model_context_window`, synthetic Claude
  assistant `usage`; no real transcript under `~/.codex` or `~/.claude` is
  ever read). **not runtime-verified** — that flag is set only when both
  host cases pass on a real session (Task 9). Claude capacity is unknown:
  the installed Claude Code (2.1.318, verified offline from its bundled
  docs and payload schemas) exposes a context window only in the statusline
  payload, not in the transcript or any hook payload the harness consumes,
  so Claude pressure is never a percentage.
- **No duplicate summarizer**: no ECC compaction or summary hook is enabled
  by the harness's setup. The harness installs only its own marked
  `trypulacion-hook`; ECC's `suggest-compact.js` (a PreToolUse hook) and
  every ECC LLM-summary path stay unregistered, and the harness's own
  configuration enables none. If a future harness configuration ever
  enabled one, it would be disabled only through scoped harness
  configuration — never by editing the user's global host settings.

## Sources

- Local ECC source: `~/Harness/GhClonedTools/ECC/skills/`, version and commit above.
- [ECC skills directory](https://github.com/affaan-m/ECC/tree/main/skills)
- [ECC Pi integration and its limits](https://github.com/affaan-m/ECC/blob/main/.pi/README.md)
- [Agent Skills loading in Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md)
- [Dev-repo setup plan](../../dev-repo-setup-plan.md)

The inventory includes upstream descriptions as source metadata. It is a planning index, not runtime configuration; do not feed all 311 entries into every model prompt.
