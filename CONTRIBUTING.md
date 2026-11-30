# Contributing

Thank you. Before you start: this is a macOS-only project, [`CHANGELOG.md`](CHANGELOG.md)
says what each public release does, and the developer guide is
[`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md).

## Tests first

Every feature or bugfix lands test-first: write the failing test, watch it
fail for the right reason, then write the code. The suite is the contract —
"it works on my machine" is not evidence here.

## The suite

One command, run on the outer host (never inside a worker or supervisor
sandbox, where nested Seatbelt is denied and worker-boundary skips are
expected):

```sh
mkdir -p .test-tmp
env -u AGENT_MANAGER_JOB PATH="$(dirname "$(python3.14 -c 'import sys; print(sys.executable)')"):$PATH" GIT_CEILING_DIRECTORIES="$PWD/.test-tmp" PYTHONDONTWRITEBYTECODE=1 python3.14 -m unittest discover -s tests -v
```

The command names Python 3.14, CI's interpreter; the project needs any
qualified Python 3.12+ — replace `python3.14` with yours in both places if
it differs (see `docs/DEVELOPMENT.md`, Tests).

- **No model calls.** The suite uses temporary Git repositories, fake model
  CLIs and real Seatbelt — no tokens, no network, no subscriptions.
- **No real home, no network.** Tests run in temporary folders only; never
  point a test at your actual home directory.
- CI (`.github/workflows/test.yml`) runs the same command on `macos-latest`
  with Python 3.14 for every pull request and push to `main`.

## Pull requests

Small, described in the vocabulary of `docs/DEVELOPMENT.md`, with the
new tests visible in the diff. A pull request that leaves the suite red
cannot be merged. Reports of lived behaviour (what a call printed, what a
sandbox refused) are welcome as evidence in the description.
