"""Workspace boundary enforcement (symlink- and traversal-safe)."""

from __future__ import annotations

import os
from pathlib import Path

from kodex.shared.errors import WorkspaceError

# Never writable by tools, even inside the workspace.
PROTECTED_PARTS = {".git"}


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise WorkspaceError(f"Workspace is not a directory: {self.root}")

    def resolve(self, user_path: str | os.PathLike, *, for_write: bool = False) -> Path:
        """Resolve a model-supplied path to an absolute path inside the workspace.

        Symlinks are resolved first, so a link pointing outside is rejected.
        """
        raw = str(user_path).strip() or "."
        p = Path(raw)
        if not p.is_absolute():
            p = self.root / p
        resolved = p.resolve(strict=False)
        if not _is_within(resolved, self.root):
            raise WorkspaceError(f"Path '{user_path}' is outside the workspace ({self.root})")
        if for_write:
            rel = resolved.relative_to(self.root)
            if any(part in PROTECTED_PARTS for part in rel.parts):
                raise WorkspaceError(f"Path '{user_path}' is protected and cannot be modified by tools")
            if resolved == self.root:
                raise WorkspaceError("Cannot write to the workspace root itself")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix() or "."
        except ValueError:
            return str(path)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
