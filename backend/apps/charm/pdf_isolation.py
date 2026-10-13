"""Run untrusted PDF parsing outside the web/agent process with hard limits."""
import json
import os
import subprocess
import sys
from pathlib import Path

MAX_PDF_BYTES = 10 * 1024 * 1024
_WORKER = Path(__file__).with_name("pdf_worker.py")


def inspect_pdf(content, start_page=None):
    """Return bounded parser output or None; never expose parser diagnostics."""
    if not isinstance(content, bytes) or not content.startswith(b"%PDF-") or len(content) > MAX_PDF_BYTES:
        return None
    command = [sys.executable, "-I", str(_WORKER),
               "validate" if start_page is None else "extract"]
    if start_page is not None:
        command.append(str(start_page))
    try:
        result = subprocess.run(
            command, input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd="/", env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            close_fds=True, timeout=5, check=False,
        )
        if result.returncode != 0 or len(result.stdout) > 16000:
            return None
        value = json.loads(result.stdout)
        return value if isinstance(value, dict) and value.get("ok") is True else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
