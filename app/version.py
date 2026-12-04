"""Identify the code a running server was started from."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", f"--git-dir={REPO_DIR / '.git'}", f"--work-tree={REPO_DIR}", *args],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def read_build_info() -> dict:
    """Commit and start time, read once when the server starts.

    Read at startup on purpose: after a `git pull` without a restart, the
    files on disk change but the running code does not.
    """
    commit = _git("rev-parse", "HEAD") or None
    status = _git("status", "--porcelain", "--untracked-files=no") if commit else None
    return {
        "commit": commit,
        "commit_short": commit[:7] if commit else None,
        "dirty": bool(status) if status is not None else None,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
