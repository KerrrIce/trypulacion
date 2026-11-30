"""OCR's metadata-only version probe and isolated child environment."""
import os
import subprocess

from .context import redact_text

VERSION_TIMEOUT_SECONDS = 30


def _child_env(home):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("OCR_LLM_") and key != "OCR_ENABLE_TELEMETRY"}
    env["HOME"] = str(home)
    env["OCR_NO_UPDATE"] = "1"
    return env


def _ocr_version(binary, home):
    try:
        proc = subprocess.run([str(binary), "--version"], env=_child_env(home),
                              capture_output=True, text=True,
                              timeout=VERSION_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ValueError(f"The OCR binary {binary} did not report a version: {exc}") from exc
    if proc.returncode != 0:
        raise ValueError("The OCR binary did not report a version: " + redact_text(proc.stderr or "")[-2000:])
    return proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
