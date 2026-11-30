## What this changes

<!-- One paragraph, using the vocabulary of docs/DEVELOPMENT.md. -->

## Tests

<!-- The failing-first tests this landed with, and how you watched them fail. -->

```sh
mkdir -p .test-tmp
env -u AGENT_MANAGER_JOB PATH="$(dirname "$(python3.14 -c 'import sys; print(sys.executable)')"):$PATH" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 python3.14 -m unittest discover -s tests -v
```

<!-- `python3.14` may be replaced with your qualified 3.12+ interpreter (see docs/DEVELOPMENT.md, Tests). -->

- [ ] The suite above is green on the outer host.
- [ ] No model calls, tokens or network are used by the new tests; they run in temporary folders only.

## Scope

- [ ] No third-party code was copied in (see `THIRD_PARTY_NOTICES.md`).
- [ ] No secrets, keys or absolute home paths are added.
