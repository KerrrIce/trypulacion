# Security policy

## Reporting a vulnerability

Report privately through **GitHub security advisories**: use the
"Report a vulnerability" button on this repository's **Security** tab.
Please do not open a public issue for a vulnerability.

Include what you found, how you reproduced it, and which commit you tested
against. There are no supported versions beyond the current `main`.

## What this software is

This harness runs model-directed code on your Mac. It confines that work —
sandboxed processes may write only inside the job folder, their scratch
directory, the job's copies directory and paths you approved, with
`.git/hooks` and `.git/config` read-only — but the boundary is Apple's
Seatbelt as configured here, an accident boundary on a trusted workstation,
**not** protection from hostile code. Do not point it at untrusted input or
repositories you do not trust.

How the boundary is verified, and its known limits, are recorded in
[`docs/SANDBOX_NOTES.md`](docs/SANDBOX_NOTES.md).
