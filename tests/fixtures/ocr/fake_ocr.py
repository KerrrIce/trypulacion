#!/usr/bin/env python3
"""A fake Open Code Review binary for tests/test_ocr_reviewer.py.

Copied next to per-test `mode`, `preview.json` and `result.json` files that
the test fully controls, it records every invocation (argv + environment) to
`seen.jsonl` and answers without any model call:

* `--version`            -> one version line, exit 0
* `review --preview ...` -> the recorded preview document, exit 0 (with
                            `--rule`: `preview_rule.json` when the test
                            wrote one, else the same `preview.json`)
* mode `sleep`           -> the review run sleeps past any deadline
* `review ...`           -> the recorded result document is copied to the
                            `--output` path, exit 0

The documents it serves are the sanitized synthetic fixtures in this
directory; see QUALIFICATION.md for the shapes and where each was qualified.
"""
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))


def read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as handle:
        return handle.read()


def option(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def main():
    mode = read("mode").strip()
    with open(os.path.join(HERE, "seen.jsonl"), "a", encoding="utf-8") as seen:
        seen.write(json.dumps({"argv": sys.argv, "env": dict(os.environ)}) + "\n")
    if "--version" in sys.argv:
        print("open-code-review v1.13.6 (891df1b6) darwin/arm64 (fixture fake)")
        return 0
    if "--preview" in sys.argv:
        # With --rule (the harness always passes its merged include-all rule)
        # serve preview_rule.json when the test wrote one: how a test shows a
        # file excluded without the rule but reviewable with it.
        name = "preview.json"
        if "--rule" in sys.argv and os.path.exists(os.path.join(HERE, "preview_rule.json")):
            name = "preview_rule.json"
        sys.stdout.write(read(name))
        return 0
    if mode == "sleep":
        time.sleep(30)
        return 0
    output = option("--output")
    if output:
        shutil.copyfile(os.path.join(HERE, "result.json"), output)
    print("[ocr] (fixture fake) review complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
