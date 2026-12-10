"""Tracks every file Kodex changes so changes are reviewable, attributable and reversible.

Guarantees (spec §7.6):
- Original content (including pre-existing *uncommitted user edits*) is snapshotted
  before Kodex first touches a file; diffs show only Kodex's changes.
- Kodex refuses to edit a file that changed since the agent last read/wrote it
  (external modification detection).
- Rollback restores originals, but never clobbers a file the user edited after Kodex.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from kodex.sessions.store import SessionStore, Snapshot
from kodex.shared.util import sha256_bytes


class ConflictError(Exception):
    pass


@dataclass
class FileChange:
    path: str
    status: str  # added | modified | deleted
    diff: str
    additions: int
    deletions: int
    pre_dirty: bool
    externally_modified: bool


def _read(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return None


class ChangeTracker:
    def __init__(self, root: Path, store: SessionStore, session_id: str, dirty_paths: set[str] | None = None):
        self.root = root
        self.store = store
        self.session_id = session_id
        self.dirty = dirty_paths or set()
        self.known: dict[str, str | None] = {}  # rel -> content hash the agent last observed (None = absent)

    # -- observation -----------------------------------------------------------
    def observe(self, rel: str, data: bytes | None) -> None:
        self.known[rel] = sha256_bytes(data) if data is not None else None

    def check_can_modify(self, rel: str) -> None:
        """Raise ConflictError unless the agent has a fresh view of the file."""
        current = _read(self.root / rel)
        if current is None:
            if rel in self.known and self.known[rel] is not None:
                raise ConflictError(f"{rel} was deleted outside Kodex since it was last read. Re-check before editing.")
            return  # creating a new file is fine
        if rel not in self.known:
            raise ConflictError(f"{rel} exists but has not been read in this session. Read it before modifying it.")
        if self.known[rel] != sha256_bytes(current):
            raise ConflictError(f"{rel} was modified outside Kodex since it was last read. Read it again before editing.")

    # -- mutation hooks --------------------------------------------------------
    def before_write(self, rel: str) -> None:
        snap = self.store.get_snapshot(self.session_id, rel)
        current = _read(self.root / rel)
        if snap is None:
            self.store.save_snapshot(self.session_id, Snapshot(
                path=rel, existed=current is not None, original=current,
                original_hash=sha256_bytes(current) if current is not None else None,
                last_hash=sha256_bytes(current) if current is not None else None,
                pre_dirty=rel in self.dirty))

    def after_write(self, rel: str) -> None:
        data = _read(self.root / rel)
        h = sha256_bytes(data) if data is not None else None
        self.store.set_snapshot_hash(self.session_id, rel, h)
        self.known[rel] = h

    # -- reporting -------------------------------------------------------------
    def changes(self, paths: list[str] | None = None) -> list[FileChange]:
        out: list[FileChange] = []
        for snap in self.store.list_snapshots(self.session_id):
            if paths and snap.path not in paths:
                continue
            current = _read(self.root / snap.path)
            if current == snap.original:
                continue
            status = "added" if not snap.existed else ("deleted" if current is None else "modified")
            a = _text(snap.original)
            b = _text(current)
            diff_lines = list(difflib.unified_diff(
                a.splitlines(keepends=True), b.splitlines(keepends=True),
                fromfile=f"a/{snap.path}" if snap.existed else "/dev/null",
                tofile=f"b/{snap.path}" if current is not None else "/dev/null", n=3))
            diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff_lines)
            if a is _BINARY or b is _BINARY:
                diff = f"Binary file {snap.path} {status}\n"
            adds = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
            dels = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
            ext = (sha256_bytes(current) if current is not None else None) != snap.last_hash
            out.append(FileChange(snap.path, status, diff, adds, dels, snap.pre_dirty, ext))
        return out

    # -- hunk-level review -------------------------------------------------------
    def _lines(self, rel: str) -> tuple["Snapshot", list[str], list[str], bytes | None]:
        snap = self.store.get_snapshot(self.session_id, rel)
        if snap is None:
            raise ConflictError(f"{rel} has no changes from this session")
        current = _read(self.root / rel)
        a, b = _text(snap.original), _text(current)
        if a is _BINARY or b is _BINARY:
            raise ConflictError(f"{rel} is binary; hunk review is not available")
        return snap, a.splitlines(keepends=True), b.splitlines(keepends=True), current

    def hunks(self, rel: str, context: int = 3) -> list[dict]:
        """Structured hunks (original -> current) for review UIs."""
        _, a, b, _ = self._lines(rel)
        out = []
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        for idx, group in enumerate(sm.get_grouped_opcodes(context)):
            i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
            lines = []
            for tag, a1, a2, b1, b2 in group:
                if tag == "equal":
                    lines += [{"type": "context", "text": l.rstrip("\r\n"), "old": a1 + k + 1, "new": b1 + k + 1}
                              for k, l in enumerate(a[a1:a2])]
                    continue
                lines += [{"type": "del", "text": l.rstrip("\r\n"), "old": a1 + k + 1} for k, l in enumerate(a[a1:a2])]
                lines += [{"type": "add", "text": l.rstrip("\r\n"), "new": b1 + k + 1} for k, l in enumerate(b[b1:b2])]
            out.append({"index": idx, "header": f"@@ -{i1 + 1},{i2 - i1} +{j1 + 1},{j2 - j1} @@", "lines": lines})
        return out

    def revert_hunk(self, rel: str, index: int, *, force: bool = False) -> None:
        """Undo one hunk of Kodex's change, keeping the rest."""
        snap, a, b, current = self._lines(rel)
        cur_hash = sha256_bytes(current) if current is not None else None
        if cur_hash != snap.last_hash and not force:
            raise ConflictError(f"{rel} was modified outside Kodex after its last edit; refusing to revert a hunk")
        groups = list(difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(3))
        if not 0 <= index < len(groups):
            raise ConflictError(f"{rel} has no hunk {index}")
        new = list(b)
        for tag, a1, a2, b1, b2 in reversed(groups[index]):
            if tag != "equal":
                new[b1:b2] = a[a1:a2]
        data = "".join(new).encode("utf-8")
        path = self.root / rel
        if not snap.existed and not data:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.after_write(rel)

    def unified_diff(self, paths: list[str] | None = None) -> str:
        return "".join(c.diff for c in self.changes(paths))

    # -- rollback ----------------------------------------------------------------
    def rollback(self, paths: list[str] | None = None, *, force: bool = False) -> tuple[list[str], list[str]]:
        restored, skipped = [], []
        for snap in self.store.list_snapshots(self.session_id):
            if paths and snap.path not in paths:
                continue
            p = self.root / snap.path
            current = _read(p)
            cur_hash = sha256_bytes(current) if current is not None else None
            if cur_hash != snap.last_hash and not force:
                skipped.append(snap.path)
                continue
            if snap.existed:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(snap.original or b"")
            elif p.exists():
                p.unlink()
                _prune_empty_dirs(p.parent, self.root)
            self.store.delete_snapshot(self.session_id, snap.path)
            self.known.pop(snap.path, None)
            restored.append(snap.path)
        return restored, skipped


class _Binary(str):
    pass


_BINARY = _Binary("")


def _text(data: bytes | None) -> str:
    if data is None:
        return ""
    if b"\x00" in data[:8192]:
        return _BINARY
    return data.decode("utf-8", errors="replace")


def _prune_empty_dirs(d: Path, root: Path) -> None:
    while d != root and d.is_dir() and not any(d.iterdir()):
        d.rmdir()
        d = d.parent
