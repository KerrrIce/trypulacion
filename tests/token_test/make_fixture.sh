#!/bin/sh
# Build the token-benchmark fixture project at DEST (Task 6).
#
# DEST becomes a fresh git repository with exactly one commit: duration
# helper stubs, a smoke test that imports them, the approved specification
# and a .gitignore. Standard library only; no network; no global git config
# is read or written (the identity is per command); an existing non-empty
# destination is refused, never clobbered.
set -eu

[ "$#" -eq 1 ] || { echo "usage: $0 DEST" >&2; exit 2; }
DEST=$1
case "$DEST" in
  /*) ;;
  *) DEST=$PWD/$DEST ;;
esac

if [ -e "$DEST" ]; then
  if [ -d "$DEST" ] && [ -z "$(ls -A "$DEST")" ]; then
    :
  else
    echo "make_fixture: refusing to clobber existing data at $DEST" >&2
    exit 1
  fi
fi

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
[ -f "$SRC/spec.md" ] || { echo "make_fixture: missing $SRC/spec.md" >&2; exit 1; }

mkdir -p "$DEST/tests" "$DEST/docs"

cat > "$DEST/durations.py" <<'PY'
"""Duration parsing and formatting.

The approved specification lives in docs/spec.md. Both functions are
deliberately unimplemented: the work is delivered in two worker stages
(parse_duration first, then format_duration), each with its own tests.
"""


def parse_duration(text):
    """Return the duration in seconds (docs/spec.md). Not delivered yet."""
    raise NotImplementedError("parse_duration is not implemented yet")


def format_duration(seconds):
    """Format seconds as h/m/s (docs/spec.md). Not delivered yet."""
    raise NotImplementedError("format_duration is not implemented yet")
PY

cat > "$DEST/tests/test_smoke.py" <<'PY'
"""Smoke test: the durations module exists and imports."""
import unittest

import durations


class SmokeTests(unittest.TestCase):
    def test_module_exposes_both_functions(self):
        self.assertTrue(callable(durations.parse_duration))
        self.assertTrue(callable(durations.format_duration))


if __name__ == "__main__":
    unittest.main()
PY

cp "$SRC/spec.md" "$DEST/docs/spec.md"
printf '__pycache__/\n' > "$DEST/.gitignore"

# Hermetic git: neither the user's global nor the system config is read, and
# the fixture commit carries its own identity, so nothing outside DEST is
# written or even consulted.
GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null \
  git -C "$DEST" init -q
GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null \
  git -C "$DEST" add -A
GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null \
  git -C "$DEST" -c user.name="agent-manager fixture" \
  -c user.email="fixture@agent-manager.invalid" \
  commit -q -m "Duration helper fixture: stubs, smoke test, approved spec"

echo "fixture ready at $DEST"
