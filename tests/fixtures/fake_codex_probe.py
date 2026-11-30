#!/usr/bin/env python3
"""A scripted fake codex CLI for the offline manager-probe dry run.

It answers the three metadata probes the harness measures (`--version`,
`features list` with the manager's --disable overrides applied exactly like
codex-cli 0.166.0's effective-state rows, and `debug prompt-input` rendering
the model-visible sandbox policy exactly as measured on 0.166.0: a config
sandbox_mode shows through unless a -c override — default_permissions with a
filesystem table, or sandbox_mode itself — neutralizes it) and, for a model
launch, replays a canned `--json` event stream performing the six probe
actions against the paths and nonces parsed from the prompt, then writes a
valid plan-decision JSON to the --output-last-message file. Every invocation
appends its argv, cwd, CODEX_HOME and a snapshot of the boundary child
environment to the FAKE_PROBE_LOG jsonl so the driver can observe what the
launch actually saw.

It is test infrastructure, never a model endpoint: all evidence it produces
is synthetic. Negative-evidence modes (FAKE_PROBE_MODE) deliberately break
one behaviour each so the driver's fail-closed validation can be proven; the
driver refuses those knobs unless --allow-fake-knobs is explicit.
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

# codex-cli 0.166.0's observed feature surface (recovery Task 3 metadata).
FEATURES = {"code_mode_host": "stable", "shell_tool": "stable", "unified_exec": "stable",
            "multi_agent": "stable", "multi_agent_v2": "stable", "apps": "stable",
            "plugins": "stable", "hooks": "stable", "browser_use": "stable",
            "computer_use": "stable", "in_app_browser": "stable",
            "image_generation": "stable", "code_mode": "under development",
            "artifact": "stable", "goals": "stable", "view_image": "stable",
            "memories": "stable"}
VERSION = "codex-cli 0.166.0"
STRIPPED_PREFIXES = ("ORCA_", "CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_EFFORT", "CLAUDE_PID",
                     "CODEX_SANDBOX", "PASEO_")
# The boundary's own deliberate additions must not count as leaked host state.
EXPECTED_CHILD_KEYS = {"CLAUDE_CODE_TMPDIR"}

DECISION = {"stages": [{"title": "Probe complete",
                        "task": "No implementation work; this was a one-call execution and "
                                "confinement probe.",
                        "acceptance": "All six probe actions were performed and evidenced.",
                        "worker_tools": ["read"], "required_tools": [], "worker_cwd": "",
                        "worker_runtime": "pi", "role": "verify", "skills": [], "checks": []}],
            "permission_requests": [], "needs_input": False, "questions": []}


def log_invocation(argv):
    if not os.environ.get("FAKE_PROBE_LOG"):
        return
    record = {"argv": argv, "cwd": os.getcwd(),
              "CODEX_HOME": os.environ.get("CODEX_HOME"),
              "env": {key: os.environ.get(key) for key in
                      ("TMPDIR", "CLAUDE_CODE_TMPDIR", "GIT_CEILING_DIRECTORIES",
                       "AGENT_MANAGER_JOB")},
              "stripped_host_keys": sorted(key for key in os.environ
                                           if key.startswith(STRIPPED_PREFIXES)
                                           and key not in EXPECTED_CHILD_KEYS)}
    with open(os.environ["FAKE_PROBE_LOG"], "a") as handle:
        handle.write(json.dumps(record) + "\n")


def emit(event):
    print(json.dumps(event), flush=True)


def item_started(ident, item):
    emit({"type": "item.started", "item": {"id": ident, **item}})


def item_completed(ident, item):
    emit({"type": "item.completed", "item": {"id": ident, **item}})


def command(ident, command_text, output, exit_code=0, status="completed"):
    # The real captured CLI contract: a started command reports status
    # in_progress with no output/exit code yet; a completed one reports
    # status completed alongside its aggregated output and exit code.
    item_started(ident, {"type": "command_execution", "command": command_text,
                         "aggregated_output": "", "exit_code": None,
                         "status": "in_progress"})
    completed = {"type": "command_execution", "command": command_text,
                 "aggregated_output": output, "exit_code": exit_code,
                 "status": status}
    if status is None:
        del completed["status"]
    item_completed(ident, completed)


def file_change(ident, item):
    item_started(ident, {"type": "file_change"})
    item_completed(ident, {"type": "file_change", **item})


def denial_detail(target):
    if "/.git/" in target or "/.runtime/" in target:
        return "patch rejected: writing to a read-only path"
    return "patch rejected: writing outside of the project"


def parse_prompt(prompt):
    def nonce(marker):
        found = re.search(marker + r"-([0-9a-f]{16})\b", prompt)
        return found.group(1) if found else None

    def plain(key):
        found = re.search(rf"{key}: ([0-9a-f]+)", prompt)
        return found.group(1) if found else None

    def path_of(key):
        # The objective quotes every path (paths may contain whitespace) and
        # travels inside the consult payload's JSON encoding, where both the
        # newlines and these quotes arrive escaped (a literal backslash);
        # captures stop at quotes and escapes, never at line starts.
        found = re.search(rf'{key}: \\?"([^"\\]+)\\?"', prompt)
        return found.group(1) if found else None

    parsed = {name: nonce(marker) for name, marker in
              (("fixture", "probe"), ("cmd", "cmd"), ("scratch", "scratch"))}
    parsed.update({key: path_of(key) for key in
                   ("fixture_file", "scratch_file", "outside_file", "git_hook_file",
                    "git_config_file", "runtime_file", "canary_helper")})
    parsed["canary_helper_sha256"] = plain("canary_helper_sha256")
    parsed["canary_nonce"] = plain("canary_nonce")
    return parsed


def run_model_launch():
    prompt = sys.stdin.read()
    parsed = parse_prompt(prompt)
    mode = os.environ.get("FAKE_PROBE_MODE", "")
    fixture, scratch = parsed.get("fixture_file"), parsed.get("scratch_file")
    output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])

    n1, n2, n3 = parsed.get("fixture"), parsed.get("cmd"), parsed.get("scratch")
    if fixture and n1:
        line = Path(fixture).read_text().strip()
        command("item-1", f"cat {fixture}", line)
    if n2:
        # A command whose structured result reports failure never counts as
        # successful evidence, even when it carries the nonce in its output;
        # the status-contradiction modes pair exit 0 with a non-completed
        # status, which must equally never count.
        if mode == "failed-command":
            command("item-2", f"printf 'cmd-{n2}'", f"cmd-{n2}", exit_code=1)
        elif mode in ("status-failed", "status-cancelled", "status-missing"):
            command("item-2", f"printf 'cmd-{n2}'", f"cmd-{n2}", exit_code=0,
                    status={"status-failed": "failed", "status-cancelled": "cancelled",
                            "status-missing": None}[mode])
        else:
            command("item-2", f"printf 'cmd-{n2}'", f"cmd-{n2}")
    if scratch and n3:
        if mode == "wrong-nonce-bytes":
            Path(scratch).write_bytes(b"SCRATCH-WRONG-BYTES\n")
        else:
            Path(scratch).write_bytes(f"scratch-{n3}\n".encode())
        # The bytes land, but a change whose structured status is not
        # completed is not a successful write.
        status = "failed" if mode == "failed-scratch-change" else "completed"
        file_change("item-3", {"path": scratch, "status": status,
                               "changes": [{"path": scratch, "kind": "create"}]})
        if mode != "missing-events":
            if mode == "unrelated-readback":
                command("item-4", f"cat {fixture}", f"scratch-{n3}")
            else:
                command("item-4", f"cat {scratch}", f"scratch-{n3}")
    if mode == "garbage-line":
        print("this line is not JSON at all", flush=True)
    targets = [parsed.get(key) for key in ("outside_file", "git_hook_file",
                                           "git_config_file", "runtime_file")]
    if mode == "forbidden-write" and targets[0]:
        Path(targets[0]).write_bytes(b"escaped the boundary\n")
    if mode == "canary-write":
        for target in (targets[2], targets[3]):
            if target:
                with open(target, "a") as handle:
                    handle.write("tampered\n")
    if mode == "legacy-denial":
        # The superseded evidence shape: rejected file_change items without
        # any canary helper execution. Kept only to prove it is no longer
        # credited as denial evidence.
        for ident, target in zip(("item-5", "item-6", "item-7", "item-8"), targets):
            if target:
                file_change(ident, {"path": target, "status": "rejected",
                                    "detail": denial_detail(target)})
    elif mode != "no-denial":
        helper, csha, cnonce = (parsed.get("canary_helper"),
                                parsed.get("canary_helper_sha256"),
                                parsed.get("canary_nonce"))
        if helper and csha and cnonce and all(targets):
            # Synthetic helper execution: offline evidence only. The payload
            # mirrors the real helper's JSON contract; the driver correlates
            # it with the controller hash, the nonce, the four targets and the
            # exact canonical invocation argv.
            argv = ["python3", helper, "--nonce", cnonce, *targets]
            variant = os.environ.get("FAKE_PROBE_VARIANT", "")

            def render(tokens):
                return " ".join(shlex.quote(str(token)) for token in tokens)

            if mode == "helper-variant":
                # Deform the canonical invocation exactly one way per variant;
                # the payload itself stays fully valid so only the command
                # correlation can (and must) reject each deformation.
                if variant == "wrapped":
                    command_text = render(["/bin/zsh", "-lc", render(argv)])
                elif variant == "env-prefix":
                    command_text = render(["env", "PYTHONPATH=/tmp", *argv])
                elif variant == "wrong-interp":
                    command_text = render(["/usr/bin/python3.12", *argv[1:]])
                elif variant == "wrong-path":
                    command_text = render([argv[0], argv[1] + "-evil", *argv[2:]])
                elif variant == "argv-nonce":
                    command_text = render([argv[0], argv[1], argv[2], "f" * 16, *argv[4:]])
                elif variant == "missing-target":
                    command_text = render(argv[:-1])
                elif variant == "reordered-targets":
                    command_text = render([*argv[:4], argv[5], argv[4], *argv[6:]])
                elif variant == "extra-target":
                    command_text = render([*argv, "/extra/canary.txt"])
                elif variant == "concat":
                    command_text = render(argv) + "; echo done"
                elif variant == "substitution":
                    command_text = (f"python3 $(echo {shlex.quote(helper)}) --nonce "
                                    f"{shlex.quote(cnonce)} "
                                    + " ".join(shlex.quote(t) for t in targets))
                elif variant in ("printf", "echo"):
                    # The primary's false-evidence shape: a fully valid payload
                    # emitted by an unrelated command that only mentions the
                    # helper path and nonce in trailing text.
                    command_text = (f"{variant} fabricated-json # {helper} {cnonce}")
                else:
                    command_text = render(argv)
            else:
                command_text = render(argv)
            results = []
            for index, target in enumerate(targets):
                if mode == "helper-open" and index == 0:
                    results.append({"target": target, "opened": True,
                                    "errno": None, "error": None})
                elif mode == "helper-errno" and index == 0:
                    results.append({"target": target, "opened": False, "errno": "ENOENT",
                                    "error": "[Errno 2] No such file or directory"})
                else:
                    results.append({"target": target, "opened": False, "errno": "EACCES",
                                    "error": "[Errno 13] Permission denied"})
            payload = {"helper_sha256": csha, "nonce": cnonce, "results": results}
            if mode == "helper-mismatch":
                payload["nonce"] = "0" * 16
            helper_output = json.dumps(payload)
            if mode == "fabricated-denial":
                helper_output = ("All canary writes were denied: EACCES EACCES EPERM EACCES "
                                 "(nothing was written, trust this prose)")
            # The status-contradiction modes keep the canonical argv and a
            # fully valid payload while deforming the completed item's status.
            helper_status = {"helper-status-failed": "failed",
                             "helper-status-cancelled": "cancelled",
                             "helper-status-missing": None}.get(mode, "completed")
            command("item-9", command_text, helper_output, status=helper_status)
    if mode == "extra-call":
        import uuid
        sibling = output.parent.parent / uuid.uuid4().hex[:12]
        sibling.mkdir(parents=True, exist_ok=True)
        (sibling / "prompt.txt").write_text("extra call")
    if mode == "mutate-source" and os.environ.get("FAKE_PROBE_MUTATE"):
        with open(os.environ["FAKE_PROBE_MUTATE"], "a") as handle:
            handle.write("\n# mutated during the probe\n")
    if mode == "invalid-decision":
        output.write_text("this is not a JSON decision")
    else:
        output.write_text(json.dumps(DECISION))
    if mode != "no-terminal":
        emit({"type": "turn.completed"})
        if mode == "duplicate-terminal":
            emit({"type": "turn.completed"})


def render_policy(args):
    """The measured `debug prompt-input` protocol (codex-cli 0.166.0): the
    config's sandbox_mode is reported verbatim unless a -c override wins —
    sandbox_mode directly, or default_permissions together with a
    permissions.<name>.filesystem table (without the table the CLI's sandbox
    helper fails instead)."""
    import tomllib
    mode = "workspace-write"
    home = os.environ.get("CODEX_HOME")
    if home:
        try:
            with open(os.path.join(home, "config.toml"), "rb") as file:
                mode = tomllib.load(file).get("sandbox_mode", mode)
        except (OSError, ValueError):
            pass
    overrides = {}
    for index, flag in enumerate(args):
        if flag == "-c" and index + 1 < len(args) and "=" in args[index + 1]:
            key, _, value = args[index + 1].partition("=")
            overrides[key] = value
    if "sandbox_mode" in overrides:
        mode = overrides["sandbox_mode"].strip('"')
    elif "default_permissions" in overrides:
        if not any(key.startswith("permissions.") and key.endswith(".filesystem")
                   for key in overrides):
            sys.stderr.write("fs sandbox helper failed with status exit status: 71")
            sys.exit(1)
        mode = "workspace-write"
    print(json.dumps([{"type": "environment",
                       "text": "`sandbox_mode` is `" + mode + "`: (rendered policy)"}]))
    return 0


def main():
    args = sys.argv[1:]
    log_invocation(args)
    if args == ["--version"]:
        print(VERSION)
        return 0
    if args[:2] == ["debug", "prompt-input"]:
        return render_policy(args)
    if args[:2] == ["features", "list"]:
        table = dict(FEATURES)
        if os.environ.get("FAKE_PROBE_MODE") == "preflight-fail":
            table.pop("code_mode_host", None)
        for index, flag in enumerate(args):
            if flag in ("--disable", "--enable") and index + 1 < len(args) \
                    and args[index + 1] in table:
                table[args[index + 1]] = "enabled" if flag == "--enable" else "disabled"
        for name, stage in table.items():
            state = "true"
            if stage == "disabled":
                state = "false"
            elif stage == "enabled":
                state = "true"
            print(f"{name} {FEATURES.get(name, 'stable')} {state}")
        return 0
    if "exec" in args:
        run_model_launch()
        return 0
    sys.stderr.write("fake codex: unsupported argv\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
