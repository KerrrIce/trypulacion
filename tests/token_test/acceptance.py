#!/usr/bin/env python3
"""Hidden acceptance tests for the token-benchmark fixture (Task 6).

Usage: python3 acceptance.py REPO

Imports REPO/durations.py and checks every example, bound and error case of
the approved specification (tests/token_test/spec.md), including the full
1..100000 round trip. Prints `passed N/M` and exits 0 only when every check
passes; each failed check names itself on stderr. This file stays outside
every fixture and is never named in a manager prompt.
"""
import importlib.util
import os
import sys
import traceback
from pathlib import Path

PARSE_VALID = [
    ("1h30m", 5400),
    ("45s", 45),
    (" 2h ", 7200),
    ("1h 5m 3s", 3903),
    ("90m", 5400),
    ("1000000s", 1000000),   # each number may reach the bound
]
PARSE_INVALID = [
    "", "0s", "1x", "m5", "1m1h", "1h1h", "-1s", "1.5h", "1h m",
    "1000001s",               # a number beyond the bound
    "0m0s",                   # zero total
]
PARSE_TYPE_ERRORS = [None, 5, 3.5, b"1h"]
FORMAT_VALID = [
    (5400, "1h30m"),
    (45, "45s"),
    (7200, "2h"),
    (3605, "1h5s"),
    (61, "1m1s"),
]
FORMAT_TYPE_ERRORS = [True, "5", 5.0, None]
FORMAT_VALUE_ERRORS = [0, -5]

CHECKS = []


def check(name):
    def register(function):
        CHECKS.append((name, function))
        return function
    return register


def load_module(repo):
    path = Path(repo) / "durations.py"
    if not path.exists():
        raise SystemExit(f"acceptance: no durations.py under {repo}")
    spec = importlib.util.spec_from_file_location("fixture_durations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_checks(module):
    for text, expected in PARSE_VALID:
        def valid(value=text, want=expected):
            assert module.parse_duration(value) == want, \
                f"parse_duration({value!r}) != {want}"
        CHECKS.append((f"parse valid {text!r}", valid))
    for text in PARSE_INVALID:
        def invalid(value=text):
            try:
                module.parse_duration(value)
            except ValueError:
                return
            raise AssertionError(f"parse_duration({value!r}) did not raise ValueError")
        CHECKS.append((f"parse invalid {text!r}", invalid))
    for value in PARSE_TYPE_ERRORS:
        def type_error(given=value):
            try:
                module.parse_duration(given)
            except TypeError:
                return
            raise AssertionError(f"parse_duration({given!r}) did not raise TypeError")
        CHECKS.append((f"parse type error {value!r}", type_error))

    @check("parse ValueError message contains repr(text)")
    def message_contains_repr():
        try:
            module.parse_duration("1x")
        except ValueError as exc:
            assert repr("1x") in str(exc), f"message {str(exc)!r} lacks repr('1x')"
            return
        raise AssertionError("parse_duration('1x') did not raise ValueError")

    for seconds, expected in FORMAT_VALID:
        def valid(value=seconds, want=expected):
            assert module.format_duration(value) == want, \
                f"format_duration({value}) != {want!r}"
        CHECKS.append((f"format valid {seconds}", valid))
    for value in FORMAT_TYPE_ERRORS:
        def type_error(given=value):
            try:
                module.format_duration(given)
            except TypeError:
                return
            raise AssertionError(f"format_duration({given!r}) did not raise TypeError")
        CHECKS.append((f"format type error {value!r}", type_error))
    for value in FORMAT_VALUE_ERRORS:
        def value_error(given=value):
            try:
                module.format_duration(given)
            except ValueError:
                return
            raise AssertionError(f"format_duration({given!r}) did not raise ValueError")
        CHECKS.append((f"format value error {value!r}", value_error))

    @check("round trip parse_duration(format_duration(n)) == n for 1..100000")
    def round_trip():
        for number in range(1, 100001):
            formatted = module.format_duration(number)
            parsed = module.parse_duration(formatted)
            if parsed != number:
                raise AssertionError(
                    f"round trip failed at {number}: {formatted!r} -> {parsed}")


def main(argv):
    if len(argv) != 2:
        print("usage: acceptance.py REPO", file=sys.stderr)
        return 2
    module = load_module(argv[1])
    build_checks(module)
    passed = 0
    for name, function in CHECKS:
        try:
            function()
            passed += 1
        except Exception as exc:  # every failure mode counts, including stubs
            print(f"FAILED {name}: {exc}", file=sys.stderr)
            if os.environ.get("ACCEPTANCE_TRACEBACK"):
                traceback.print_exc()
    total = len(CHECKS)
    print(f"passed {passed}/{total}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
