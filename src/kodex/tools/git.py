"""Read-only Git helpers (the git CLI, never a shell)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def _git(root: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-c", "core.quotepath=off", "-c", "color.ui=never", *args], cwd=root, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          env=_git_env())


def _git_env() -> dict[str, str]:
    import os
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat", "LC_ALL": env.get("LC_ALL", "C.UTF-8")})
    return env


def is_git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    try:
        return _git(root, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def head_revision(root: Path) -> str | None:
    try:
        r = _git(root, "rev-parse", "HEAD")
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def current_branch(root: Path) -> str | None:
    try:
        r = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def dirty_paths(root: Path) -> set[str]:
    """Paths (relative to the repo top-level == workspace assumed) with uncommitted changes."""
    try:
        r = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    except (OSError, subprocess.SubprocessError):
        return set()
    if r.returncode != 0:
        return set()
    prefix = _git(root, "rev-parse", "--show-prefix").stdout.strip()
    out: set[str] = set()
    entries = r.stdout.split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        if len(e) > 3 and e[3:].startswith(prefix):
            out.add(e[3:][len(prefix):])
            if e[0] in "RC":  # rename: next entry is the source
                i += 1
        i += 1
    return out


def run_git(root: Path, args: list[str], timeout: float = 30) -> tuple[int, str]:
    try:
        r = _git(root, *args, timeout=timeout)
    except FileNotFoundError:
        return 127, "git is not installed"
    except subprocess.TimeoutExpired:
        return 124, "git command timed out"
    return r.returncode, (r.stdout + (("\n" + r.stderr) if r.stderr.strip() else "")).strip()
