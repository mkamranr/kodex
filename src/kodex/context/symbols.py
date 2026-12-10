"""Persistent, incremental symbol index (CTX-06, CTX-08).

Definitions (classes, functions, methods, types, ...) are extracted per file and stored in SQLite under
``~/.kodex/index/<repo-hash>.db``, keyed by path, mtime and size. A refresh re-reads only files that
changed, so edits by Kodex (which update the scanner) and by the user are picked up cheaply.

Python is parsed with the standard ``ast`` module. Other languages use line-oriented extractors that
recognise declarations and track brace nesting for containers. They are heuristics, not compilers; for exact
references configure a language server (``lsp_servers``, see ``context/lsp.py``).
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable

from kodex.context.ignore import is_secret_name
from kodex.context.scanner import LANG_BY_EXT, RepoScanner
from kodex.shared.util import kodex_home

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1_000_000
STAT_INTERVAL = 5.0  # seconds between full stat passes that catch edits made outside Kodex
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_|_test\.|\.spec\.|\.test\.")


@dataclass
class Symbol:
    name: str
    kind: str  # class | interface | struct | enum | type | function | method | constant
    path: str
    line: int
    end_line: int
    col: int  # 0-based column of the name, for language-server positions
    container: str = ""
    signature: str = ""

    @property
    def qualname(self) -> str:
        return f"{self.container}.{self.name}" if self.container else self.name

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------------------------------- extractors

def _python(text: str, rel: str) -> list[Symbol]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    lines = text.splitlines()
    out: list[Symbol] = []

    def col_of(node: ast.AST, name: str) -> int:
        line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
        return max(line.find(name, getattr(node, "col_offset", 0)), 0)

    def sig(node: ast.AST) -> str:
        return lines[node.lineno - 1].strip()[:200] if 0 < node.lineno <= len(lines) else ""

    def walk(body: Iterable[ast.stmt], container: str, in_class: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                out.append(Symbol(node.name, "class", rel, node.lineno, node.end_lineno or node.lineno,
                                  col_of(node, node.name), container, sig(node)))
                walk(node.body, f"{container}.{node.name}" if container else node.name, True)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(Symbol(node.name, "method" if in_class else "function", rel, node.lineno,
                                  node.end_lineno or node.lineno, col_of(node, node.name), container, sig(node)))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and not container:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and t.id.isupper():
                        out.append(Symbol(t.id, "constant", rel, node.lineno, node.end_lineno or node.lineno,
                                          t.col_offset, "", sig(node)))
    walk(tree.body, "", False)
    return out


_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "function", "new", "else", "do", "try", "using",
             "lock", "foreach", "throw", "await", "typeof", "sizeof", "base", "this", "super", "constructor"}

# (kind, regex with a group named "name", opens a container scope), tried in order on each line.
_BRACE_RULES: dict[str, list[tuple[str, re.Pattern[str], bool]]] = {
    "ts": [
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(?P<name>[A-Za-z_$][\w$]*)"), True),
        ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+(?P<name>[A-Za-z_$][\w$]*)"), True),
        ("enum", re.compile(r"^\s*(?:export\s+)?(?:const\s+)?enum\s+(?P<name>[A-Za-z_$][\w$]*)"), True),
        ("type", re.compile(r"^\s*(?:export\s+)?type\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^=]*>)?\s*="), False),
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<name>[A-Za-z_$][\w$]*)"), False),
        ("function", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"), False),
        ("method", re.compile(r"^\s*(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set)\s+)*(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::\s*[^{;=]+)?\s*\{"), False),
    ],
    "cs": [
        ("class", re.compile(r"\b(?:class|record(?:\s+class)?)\s+(?P<name>[A-Za-z_]\w*)"), True),
        ("interface", re.compile(r"\binterface\s+(?P<name>[A-Za-z_]\w*)"), True),
        ("struct", re.compile(r"\b(?:struct|record\s+struct)\s+(?P<name>[A-Za-z_]\w*)"), True),
        ("enum", re.compile(r"\benum\s+(?P<name>[A-Za-z_]\w*)"), True),
        ("method", re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:(?:public|private|protected|internal|static|virtual|override|async|abstract|sealed|extern|unsafe|new|partial|final|synchronized|native|default)\s+)+[\w<>\[\],.?]+(?:\s*<[^>]*>)?\s+(?P<name>[A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\("), False),
    ],
    "go": [
        ("method", re.compile(r"^func\s+\(\s*\w*\s*\*?(?P<recv>[A-Za-z_]\w*)[^)]*\)\s*(?P<name>[A-Za-z_]\w*)"), False),
        ("function", re.compile(r"^func\s+(?P<name>[A-Za-z_]\w*)"), False),
        ("struct", re.compile(r"^type\s+(?P<name>[A-Za-z_]\w*)\s+struct\b"), False),
        ("interface", re.compile(r"^type\s+(?P<name>[A-Za-z_]\w*)\s+interface\b"), False),
        ("type", re.compile(r"^type\s+(?P<name>[A-Za-z_]\w*)\b"), False),
    ],
    "rs": [
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+(?P<name>[A-Za-z_]\w*)"), False),
        ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+(?P<name>[A-Za-z_]\w*)"), False),
        ("interface", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+(?P<name>[A-Za-z_]\w*)"), True),
        ("impl", re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:[\w:<>]+\s+for\s+)?(?P<name>[A-Za-z_]\w*)"), True),
        ("function", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(?P<name>[A-Za-z_]\w*)"), False),
    ],
}
_RULES_BY_EXT = {".ts": "ts", ".tsx": "ts", ".js": "ts", ".jsx": "ts", ".mjs": "ts", ".cjs": "ts",
                 ".cs": "cs", ".java": "cs", ".kt": "cs", ".go": "go", ".rs": "rs"}
_STRINGS = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`|//.*$')


def _braces(text: str, rel: str, family: str) -> list[Symbol]:
    rules = _BRACE_RULES[family]
    out: list[Symbol] = []
    scopes: list[tuple[str, int, Symbol | None]] = []  # (container name, depth before it opened, symbol)
    pending: tuple[str, Symbol | None] | None = None  # container declared, waiting for its "{"
    depth = 0
    in_block_comment = False
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw
        if in_block_comment:
            end = line.find("*/")
            if end < 0:
                continue
            line = line[end + 2:]
            in_block_comment = False
        start = line.find("/*")
        if start >= 0 and "*/" not in line[start:]:
            line = line[:start]
            in_block_comment = True
        code = _STRINGS.sub('""', line)
        stripped = code.strip()
        container = scopes[-1][0] if scopes else ""
        if stripped and not stripped.startswith(("*", "#", "@")):
            for kind, rx, opens in rules:
                m = rx.search(code)
                if not m:
                    continue
                name = m.group("name")
                if kind == "method" and name in _KEYWORDS:
                    break  # control flow or a constructor call followed by a block
                if kind == "method" and family == "ts" and not container:
                    break  # a call followed by a block at top level, not a method
                sym_container = container
                if kind == "method" and family == "go":
                    sym_container = m.group("recv")
                elif kind == "method" and family == "cs" and not container:
                    kind = "function"
                elif kind == "function" and family == "rs" and container:
                    kind = "method"
                sym = None
                if kind != "impl":
                    sym = Symbol(name, kind, rel, no, no, max(raw.find(name), 0), sym_container, raw.strip()[:200])
                    out.append(sym)
                if opens:
                    pending = (name, sym)
                break
        for ch in code:
            if ch == "{":
                if pending is not None:
                    scopes.append((pending[0], depth, pending[1]))
                    pending = None
                depth += 1
            elif ch == "}":
                depth = max(depth - 1, 0)
                while scopes and depth <= scopes[-1][1]:
                    _, _, sym = scopes.pop()
                    if sym is not None:
                        sym.end_line = no
        if pending is not None and stripped.endswith(";"):
            pending = None  # declaration without a body (e.g. a forward declaration)
    return out


def extract(rel: str, text: str) -> list[Symbol]:
    ext = os.path.splitext(rel)[1].lower()
    if ext in (".py", ".pyi"):
        return _python(text, rel)
    family = _RULES_BY_EXT.get(ext)
    return _braces(text, rel, family) if family else []


def supported(rel: str) -> bool:
    ext = os.path.splitext(rel)[1].lower()
    return ext in (".py", ".pyi") or ext in _RULES_BY_EXT


# ------------------------------------------------------------------------------------------------ index

def index_path(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(kodex_home()) / "index" / f"{digest}.db"


_COLS = "path, name, kind, line, end_line, col, container, signature"


class SymbolIndex:
    def __init__(self, root: Path, scanner: RepoScanner, db_path: Path | None = None):
        self.root = root
        self.scanner = scanner
        self.path = db_path or index_path(root)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._init()
        self._last_stat = 0.0
        self.last_refresh: dict = {}

    def _init(self) -> None:
        with self._lock, self._db:
            if self._db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                self._db.executescript("DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS symbols;"
                                       "DROP TABLE IF EXISTS meta;")
                self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, lang TEXT,
                                                  symbols INTEGER, indexed_at REAL);
                CREATE TABLE IF NOT EXISTS symbols (path TEXT, name TEXT, kind TEXT, line INTEGER, end_line INTEGER,
                                                    col INTEGER, container TEXT, signature TEXT);
                CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS symbols_path ON symbols(path);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            """)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -------------------------------------------------------------------------------------- refresh
    def _candidates(self, full_stat: bool) -> dict[str, tuple[float, int]]:
        out: dict[str, tuple[float, int]] = {}
        for rel, entry in self.scanner.scan().items():
            if not supported(rel) or is_secret_name(rel.rsplit("/", 1)[-1]):
                continue
            mtime, size = entry.mtime, entry.size
            if full_stat:
                try:
                    st = (self.root / rel).stat()
                    mtime, size = st.st_mtime, st.st_size
                except OSError:
                    continue
            if size <= MAX_FILE_BYTES:
                out[rel] = (mtime, size)
        return out

    def refresh(self, *, force_stat: bool = False, rescan: bool = False,
                progress: Callable[[int, int], None] | None = None) -> dict:
        """Bring the index up to date. Cheap when nothing changed."""
        start = time.monotonic()
        if rescan:
            self.scanner.scan(refresh=True)
        full = force_stat or rescan or (time.monotonic() - self._last_stat) > STAT_INTERVAL
        current = self._candidates(full)
        if full:
            self._last_stat = time.monotonic()
        with self._lock:
            known = {p: (m, s) for p, m, s in self._db.execute("SELECT path, mtime, size FROM files")}
        removed = [p for p in known if p not in current]
        changed = [p for p, ms in current.items() if known.get(p) != ms]
        parsed: list[tuple[str, float, int, list[Symbol]]] = []
        for i, rel in enumerate(changed):
            try:
                text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parsed.append((rel, *current[rel], extract(rel, text)))
            if progress and i % 200 == 0:
                progress(i, len(changed))
        if removed or parsed:
            with self._lock, self._db:
                for rel in removed:
                    self._db.execute("DELETE FROM files WHERE path=?", (rel,))
                    self._db.execute("DELETE FROM symbols WHERE path=?", (rel,))
                now = time.time()
                for rel, mtime, size, syms in parsed:
                    self._db.execute("DELETE FROM symbols WHERE path=?", (rel,))
                    self._db.executemany(
                        "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?)",
                        [(s.path, s.name, s.kind, s.line, s.end_line, s.col, s.container, s.signature) for s in syms])
                    self._db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                                     (rel, mtime, size, LANG_BY_EXT.get(os.path.splitext(rel)[1].lower(), "?"),
                                      len(syms), now))
                self._db.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)", (str(now),))
        self.last_refresh = {"updated": len(parsed), "removed": len(removed), "files": len(current),
                             "seconds": round(time.monotonic() - start, 3)}
        return self.last_refresh

    def clear(self) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM files")
            self._db.execute("DELETE FROM symbols")
            self._db.execute("DELETE FROM meta")

    # ---------------------------------------------------------------------------------------- query
    @staticmethod
    def _row(r: tuple) -> Symbol:
        return Symbol(r[1], r[2], r[0], r[3], r[4], r[5], r[6] or "", r[7] or "")

    def find(self, query: str, *, kind: str | None = None, path: str = "", limit: int = 50) -> list[Symbol]:
        """Exact name matches first, then case-insensitive, prefix, substring. ``A.b`` restricts to container A."""
        q = query.strip()
        container = ""
        if "." in q.strip("."):
            container, _, q = q.rpartition(".")
        if not q:
            return []

        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql = f"SELECT {_COLS} FROM symbols WHERE name LIKE ? ESCAPE '\\'"
        params: list = [f"%{esc(q)}%"]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if path:
            p = path.strip("/")
            sql += " AND (path = ? OR path LIKE ? ESCAPE '\\')"
            params += [p, esc(p) + "/%"]
        if container:
            sql += " AND (container = ? OR container LIKE ? ESCAPE '\\')"
            params += [container, f"%.{esc(container)}"]
        with self._lock:
            rows = [self._row(r) for r in self._db.execute(sql + " LIMIT 5000", params)]

        def rank(s: Symbol) -> tuple:
            exact = 0 if s.name == q else 1 if s.name.lower() == q.lower() else \
                2 if s.name.lower().startswith(q.lower()) else 3
            return (exact, 1 if TEST_PATH.search(s.path) else 0, len(s.name), s.path, s.line)
        return sorted(rows, key=rank)[:limit]

    def outline(self, rel: str) -> list[Symbol]:
        with self._lock:
            return [self._row(r) for r in self._db.execute(
                f"SELECT {_COLS} FROM symbols WHERE path=? ORDER BY line, col", (rel,))]

    def stats(self) -> dict:
        with self._lock:
            files, symbols = self._db.execute("SELECT COUNT(*), COALESCE(SUM(symbols), 0) FROM files").fetchone()
            langs = self._db.execute("SELECT lang, COUNT(*), SUM(symbols) FROM files GROUP BY lang "
                                     "ORDER BY COUNT(*) DESC").fetchall()
            upd = self._db.execute("SELECT value FROM meta WHERE key='updated_at'").fetchone()
        return {"path": str(self.path), "files": files, "symbols": symbols,
                "languages": [{"language": l, "files": f, "symbols": s or 0} for l, f, s in langs],
                "updated_at": float(upd[0]) if upd else None}

    def top_symbols(self, limit: int = 20) -> list[Symbol]:
        """Largest top-level types outside tests, for the repository map."""
        with self._lock:
            rows = [self._row(r) for r in self._db.execute(
                f"SELECT {_COLS} FROM symbols WHERE container='' AND kind IN ('class','interface','struct','enum') "
                "ORDER BY (end_line - line) DESC LIMIT ?", (limit * 4,))]
        return [s for s in rows if not TEST_PATH.search(s.path)][:limit]


def open_index(root: Path, cfg) -> SymbolIndex:
    """An index for ``root`` using the same ignore rules as a session (CLI and API helpers)."""
    from kodex.context.ignore import IgnoreRules
    rules = IgnoreRules(root, cfg.context.extra_ignore, cfg.context.max_file_bytes)
    return SymbolIndex(root, RepoScanner(root, rules))
