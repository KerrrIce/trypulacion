# Third-party notices

This repository distributes only its own code, under the Apache License
2.0 ([`LICENSE`](LICENSE), [`NOTICE`](NOTICE)). No third-party code is
bundled or vendored; the single exception is the adapted ECC
strategic-compact logic credited below (MIT), which is the only derived
code. Every tool listed below is installed separately by the user, runs on
the user's own accounts, and is only invoked by this harness. This file is
a summary, not legal advice.

Licences below were read from the local clones available to the project;
"not checked" means the tool is installed as a binary whose licence text
was not available locally, or it is distributed under commercial CLI
terms — check it yourself before redistributing anything.

| Tool | What this harness uses it for | Licence |
| --- | --- | --- |
| Pi | Optional CLI runtime | not checked — installed as a binary |
| jcode | Optional second worker runtime, pinned to the tested `0.99.1` | not checked — installed as a binary |
| Claude Code | Manager runtime (interactive skill, headless supervisor) | not checked — commercial CLI terms apply |
| Codex CLI | Manager runtime and optional worker/fallback runtime | not checked — commercial CLI terms apply |
| Open Code Review (OCR) | Optional independent review backend | not checked — installed as a binary |
| RTK | Worker-side output filtering | not checked — installed as a binary |
| Graphify | Optional local code-graph context | Apache-2.0 |
| claude-mem | Read-only memory search (loopback HTTP only) | Apache-2.0 |
| Context Mode | Manager-side output routing | Elastic License 2.0 (source-available, not open source — none of its code is merged here, and it must not be) |
| Superpowers | Workflow skills integrated into manager and worker calls | MIT |
| Ponytail | Governance baseline required on integrated calls | MIT |
| ECC | Expertise catalogue and selected task skills | MIT |
| pi-memory | Memory extension required on Pi tasks | MIT |

A licence covers the code, not the name: this project says it *works with*
these tools; it does not present them as its own.

## Adapted code credited in the source

`agent_harness/context_policy.py` — the compaction-pressure policy — is
adapted from ECC's `skills/strategic-compact/SKILL.md` (source checkout at
commit `d2ef2680`), which is MIT-licensed. The adaptation is a pure decision
plus two adapters; no ECC model-compaction or summary code runs, and the
credit stays in the module's docstring. ECC's copyright line and licence
text, under which that source was obtained:

> Copyright (c) 2026 Affaan Mustafa
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

Other attributions recorded in the source: claude-mem (thedotmack,
Apache License 2.0) is reached over loopback HTTP only and is never written
to by this harness; `docs/INTEGRATIONS.md` records versions, licence notes
and boundaries for the integrations where they were established (RTK,
Superpowers, Ponytail and pi-memory appear there without licence notes).
