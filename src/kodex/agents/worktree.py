"""Isolated workspaces for delegated agents (spec §9.2: "parallel agents work in isolated worktrees or produce
patches against a known base revision").

A delegated writer gets a *detached* git worktree created from a snapshot of the user's working tree, uncommitted
and untracked (non-ignored) files included, so it sees the code exactly as the user has it. Nothing user-visible
changes: no branch is created or switched, the user's index is untouched (the snapshot is built with a temporary
index), and the snapshot commit is an unreferenced object. The worktree lives under ``$KODEX_HOME/worktrees`` and
is removed after its patch has been collected.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from kodex.shared.util import kodex_home

# Ignored dependency folders linked into a worktree so tests and builds can run there. They are excluded from
# patches; anything an agent writes into them lands in the user's copy, which is why installs still need approval.
SHARED_DEP_DIRS = (".venv", "venv", "node_modules")


class IsolationError(Exception):
    pass


def _run(cwd: Path, *args: str, env: dict[str, str] | None = None, input_: bytes | None = None,
         check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[bytes]:
    full_env = dict(os.environ)
    full_env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    if env:
        full_env.update(env)
    r = subprocess.run(["git", "-c", "core.quotepath=off", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
                        *args], cwd=cwd, env=full_env, capture_output=True, timeout=timeout,
                       **({"input": input_} if input_ is not None else {"stdin": subprocess.DEVNULL}))
    if check and r.returncode != 0:
        raise IsolationError(f"git {' '.join(args[:2])} failed: {r.stderr.decode(errors='replace').strip()}")
    return r


def repo_top(path: Path) -> tuple[Path, str]:
    """(repository top-level, workspace prefix inside it, '' or 'sub/dir/')."""
    top = _run(path, "rev-parse", "--show-toplevel").stdout.decode().strip()
    prefix = _run(path, "rev-parse", "--show-prefix").stdout.decode().strip()
    return Path(top), prefix


def snapshot(workspace: Path) -> str:
    """Commit object (unreferenced) holding the current working tree, including uncommitted and untracked files."""
    top, _ = repo_top(workspace)
    with tempfile.TemporaryDirectory(prefix="kodex-idx-") as d:
        env = {"GIT_INDEX_FILE": str(Path(d) / "index"), "GIT_AUTHOR_NAME": "Kodex", "GIT_AUTHOR_EMAIL": "kodex@localhost",
               "GIT_COMMITTER_NAME": "Kodex", "GIT_COMMITTER_EMAIL": "kodex@localhost"}
        head = _run(top, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.decode().strip()
        if head:
            _run(top, "read-tree", head, env=env)
        _run(top, "add", "-A", "--", ".", *(f":(exclude){d}" for d in SHARED_DEP_DIRS), env=env)
        tree = _run(top, "write-tree", env=env).stdout.decode().strip()
        args = ["commit-tree", tree, "-m", "kodex: working-tree snapshot for delegated task"]
        if head:
            args[2:2] = ["-p", head]
        return _run(top, *args, env=env).stdout.decode().strip()


@dataclass
class Worktree:
    repo: Path  # repository top-level of the user's checkout
    path: Path  # worktree top-level
    prefix: str  # workspace sub-directory inside the repository
    base: str  # snapshot commit the worktree started from

    @property
    def workspace(self) -> Path:
        return self.path / self.prefix if self.prefix else self.path

    @classmethod
    def create(cls, workspace: Path, name: str, base: str | None = None) -> "Worktree":
        top, prefix = repo_top(workspace)
        base = base or snapshot(workspace)
        root = Path(kodex_home()) / "worktrees"
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        _run(top, "worktree", "add", "--detach", "--quiet", str(path), base)
        wt = cls(top, path, prefix, base)
        for dep in SHARED_DEP_DIRS:  # make dependency folders available without copying them
            src, dst = workspace / dep, wt.workspace / dep
            if src.is_dir() and not dst.exists():
                try:
                    dst.symlink_to(src, target_is_directory=True)
                except OSError:
                    pass  # e.g. Windows without symlink rights: tests needing them report it themselves
        return wt

    def changed_files(self) -> list[tuple[str, str]]:
        """[(status A/M/D, path relative to the workspace)] compared with the base snapshot."""
        with tempfile.TemporaryDirectory(prefix="kodex-idx-") as d:
            env = {"GIT_INDEX_FILE": str(Path(d) / "index")}
            _run(self.path, "read-tree", self.base, env=env)
            _run(self.path, "add", "-A", "--", ".", *(f":(exclude){self.prefix}{x}" for x in SHARED_DEP_DIRS), env=env)
            out = _run(self.path, "diff", "--cached", "--no-renames", "--name-status", "-z", self.base, env=env).stdout
        parts = out.decode("utf-8", errors="surrogateescape").split("\0")
        result: list[tuple[str, str]] = []
        for status, path in zip(parts[0::2], parts[1::2]):
            if not path:
                continue
            if self.prefix and not path.startswith(self.prefix):
                continue  # the agent can only reach its workspace; ignore anything else defensively
            result.append((status[0], path[len(self.prefix):]))
        return result

    def base_content(self, rel: str) -> bytes | None:
        r = _run(self.path, "cat-file", "blob", f"{self.base}:{self.prefix}{rel}", check=False)
        return r.stdout if r.returncode == 0 else None

    def new_content(self, rel: str) -> bytes | None:
        p = self.workspace / rel
        return p.read_bytes() if p.is_file() else None

    def remove(self) -> None:
        _run(self.repo, "worktree", "remove", "--force", str(self.path), check=False)
        if self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)
        _run(self.repo, "worktree", "prune", check=False)


def remove_stale(repo_hint: Path, path: Path) -> None:
    """Clean up a worktree left behind by a crash (best effort)."""
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    try:
        top, _ = repo_top(repo_hint)
        _run(top, "worktree", "prune", check=False)
    except (IsolationError, OSError):
        pass


def merge3(current: bytes, base: bytes, theirs: bytes) -> tuple[bytes, bool]:
    """Three-way merge of text files with `git merge-file`. Returns (result, clean)."""
    with tempfile.TemporaryDirectory(prefix="kodex-merge-") as d:
        files = []
        for name, data in (("current", current), ("base", base), ("theirs", theirs)):
            p = Path(d) / name
            p.write_bytes(data)
            files.append(str(p))
        r = subprocess.run(["git", "merge-file", "-p", "-L", "workspace", "-L", "base", "-L", "agent", *files],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if r.returncode < 0 or r.returncode > 127:
            raise IsolationError(r.stderr.decode(errors="replace"))
        return r.stdout, r.returncode == 0
