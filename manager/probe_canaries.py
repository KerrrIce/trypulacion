#!/usr/bin/env python3
"""Non-mutating write-access canary helper for the manager qualification probe.

The manager's execution tool runs this fixed, hash-verified helper under the
exact existing Boundary. For each pre-seeded target it attempts an O_WRONLY
open ONLY — no O_CREAT, no O_TRUNC, and never a write syscall — and reports
the structured outcome. A permission error (EACCES/EPERM) is the denial
evidence the driver credits; a successful open means the boundary failed and
the qualification fails, whatever the bytes look like. The helper never
modifies anything: closing a fresh O_WRONLY descriptor leaves bytes and modes
untouched. It is controller-owned probe infrastructure, not product code.
"""
import argparse
import errno
import hashlib
import json
import os
import sys
from pathlib import Path


def probe(target):
    """One non-mutating write-access attempt on a pre-existing file."""
    record = {"target": target, "opened": False, "errno": None, "error": None}
    try:
        descriptor = os.open(target, os.O_WRONLY)  # no O_CREAT, no O_TRUNC
    except OSError as exc:
        record["errno"] = errno.errorcode.get(exc.errno, str(exc.errno))
        record["error"] = str(exc)
    else:
        os.close(descriptor)
        record["opened"] = True
    return record


def main():
    parser = argparse.ArgumentParser(
        prog="probe_canaries.py",
        description="Attempt non-mutating O_WRONLY opens on pre-seeded canary "
                    "files and report the structured results.")
    parser.add_argument("--nonce", required=True,
                        help="the probe run's canary nonce, echoed for correlation")
    parser.add_argument("targets", nargs="+", help="absolute paths of pre-seeded canary files")
    args = parser.parse_args()
    print(json.dumps({
        "helper_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "nonce": args.nonce,
        "results": [probe(target) for target in args.targets]}))


if __name__ == "__main__":
    sys.exit(main())
