"""Per-trial subprocess runner (``auto`` isolation's child process wrapper).

The parent writes the fully-resolved trial to disk, spawns
``python -m bench_core.faststart.cli --run-trial <file>`` and supervises it
with terminate -> grace -> kill. A hung child cannot poison the next trial:
the process (and its provider handle table) dies, and the parent reaps the
resources via scoped cleanup.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def run_child(
    cmd: list[str],
    log_path: Path,
    timeout_sec: float,
    grace_sec: float = 30,
    env: dict[str, str] | None = None,
) -> int:
    """Run ``cmd`` with stdout/stderr teed into ``log_path``; bounded by terminate/grace/kill.

    ``env`` replaces the inherited environment (the caller pins PYTHONPATH so
    the child imports THIS checkout, not a site-installed shadow). Returns the
    child's exit code (-1 when it had to be killed); never raises on child
    failure -- the caller reads the summary and decides.
    """
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=grace_sec)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        return proc.returncode if proc.returncode is not None else -1
