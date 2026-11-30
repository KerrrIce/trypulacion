"""Role compatibility from recorded live canaries and the jcode pin."""

import re
import shutil
import tempfile

COMPATIBILITY = {
    ("pi", "manager"): ("tested", ("1.5.0",)),
    ("pi", "worker"): ("tested", ("1.5.0",)),
    ("pi", "reviewer"): ("experimental", ()),
    ("codex", "manager"): ("tested", ("0.166.0",)),
    ("codex", "worker"): ("tested", ("0.171.0",)),
    ("codex", "reviewer"): ("tested", ("0.171.0",)),
    ("claude", "manager"): ("tested", ("2.1.331",)),
    ("claude", "worker"): ("tested", ("2.1.319",)),
    ("claude", "reviewer"): ("tested", ("2.1.319",)),
    ("jcode", "manager"): ("tested", ("0.99.1",)),
    ("jcode", "worker"): ("tested", ("0.99.1",)),
    ("jcode", "reviewer"): ("experimental", ()),
    ("ocr", "reviewer"): ("tested", ("1.13.5",)),
}


def installed_version(cfg, runtime):
    if runtime == "pi":
        from .runtimes.pi import pi_version
        return pi_version(cfg.pi_bin)
    if runtime == "jcode":
        from .jcode import jcode_version, parse_jcode, resolve_jcode_bin
        binary = resolve_jcode_bin(parse_jcode(cfg.jcode))
        try:
            return jcode_version(binary) if binary else None
        except ValueError:
            return None
    binary = shutil.which(getattr(cfg, runtime + "_bin"))
    if not binary:
        return None
    if runtime == "ocr":
        from .ocr_version import _ocr_version
        try:
            with tempfile.TemporaryDirectory() as scratch:
                line = _ocr_version(binary, scratch)
        except ValueError:
            return None
        found = re.search(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", line)
        return found.group() if found else None
    if runtime == "codex":
        from .runtimes.codex import codex_version
        return codex_version(binary)[0]
    from .runtimes.claude import claude_version
    return claude_version(binary)[0]


def compatibility_report(cfg, roles):
    versions = {}

    def entry(role, identity):
        runtime = identity["runtime"]
        if runtime not in versions:
            versions[runtime] = installed_version(cfg, runtime)
        version = versions[runtime]
        tier, tested = COMPATIBILITY[(runtime, role)]
        result = {"runtime": runtime, "version": version, "tier": tier,
                  "version_tested": version is not None and version in tested,
                  "tested_versions": list(tested)}
        if version and tier == "tested" and not result["version_tested"]:
            result["warning"] = f"{runtime} {version} is untested for {role}; tested: {', '.join(tested)}"
        return result

    report = {}
    for role in ("manager", "worker", "reviewer"):
        identity = roles[role]
        report[role] = entry(role, identity)
        fallback = identity.get("fallback")
        report[role]["fallback"] = entry(role, fallback) if fallback else None
    return report
