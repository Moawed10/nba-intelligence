import os
import subprocess
from functools import cache
from pathlib import Path


@cache
def running_commit() -> str | None:
    """The commit this process started from, read once so a later `git pull` doesn't change it:
    a server still running old code then shows it. Images get it as NBA_GIT_SHA at build time."""
    sha = os.environ.get("NBA_GIT_SHA", "").strip()
    if not sha:
        try:
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent,
                capture_output=True, text=True, check=True, timeout=5,
            ).stdout.strip()  # fmt: skip
        except (OSError, subprocess.SubprocessError):
            return None
    return sha[:12] or None
