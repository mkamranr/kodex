"""Optional semantic code search (spec CTX-07) through a local OpenAI-compatible ``/v1/embeddings`` endpoint.

Off unless ``context.embeddings.enabled`` names a configured provider and an embedding model. Lexical search
(``search``) never depends on it. Files are split into overlapping line windows. Each window is redacted, embedded
and stored as a float32 vector in ``~/.kodex/index/<repo-hash>.vec.db``. That database holds vectors and line
ranges only, never source text; snippets are read from the workspace when results are shown. Ignored and
secret-looking files are never embedded. Refreshes are incremental (path, mtime and size), and changing the
embedding model rebuilds the store.

Ranking is cosine similarity. numpy is used when installed; otherwise pure Python, which is fine for a few
thousand chunks.
"""

from __future__ import annotations

import array
import asyncio
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from kodex.config.models import EmbeddingsConfig, KodexConfig, ModelConfig, ProviderConfig
from kodex.context.ignore import is_secret_name
from kodex.context.scanner import RepoScanner
from kodex.context.symbols import index_path
from kodex.shared.errors import ModelError

SCHEMA_VERSION = 1


def vector_path(root: Path) -> Path:
    return index_path(root).with_suffix(".vec.db")


def chunk_text(text: str, size: int, overlap: int) -> list[tuple[int, int, str]]:
    """Overlapping windows of ``size`` lines as (first line, last line, text); blank windows are skipped."""
    lines = text.splitlines()
    out: list[tuple[int, int, str]] = []
    step = max(1, size - overlap)
    i = 0
    while i < len(lines):
        part = lines[i:i + size]
        if any(line.strip() for line in part):
            out.append((i + 1, i + len(part), "\n".join(part)))
        if i + size >= len(lines):
            break
        i += step
    return out


class EmbeddingClient:
    """POST {base_url}/embeddings with the provider's key, headers and TLS settings (no ambient proxies)."""

    def __init__(self, provider: ProviderConfig, model: str, *, transport: Any = None):
        from kodex.llm_gateway.base import HttpChatAdapter
        self._http = HttpChatAdapter(provider, ModelConfig(id="embeddings", model_name=model), transport=transport)
        self.model = model
        self.url = f"{provider.base_url}/embeddings"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        import httpx
        try:
            async with self._http._client() as client:
                resp = await client.post(self.url, headers=self._http._headers(),
                                         json={"model": self.model, "input": texts})
        except httpx.HTTPError as e:
            raise ModelError(f"Cannot reach {self.url}: {e}", transient=True) from e
        if resp.status_code >= 400:
            raise ModelError(f"HTTP {resp.status_code} from {self.url}: {resp.text[:300]}", status=resp.status_code)
        try:
            data = sorted(resp.json()["data"], key=lambda d: d.get("index", 0))
            vectors = [[float(x) for x in d["embedding"]] for d in data]
        except (KeyError, TypeError, ValueError) as e:
            raise ModelError(f"Unexpected /embeddings response from {self.url}: {e}") from None
        if len(vectors) != len(texts):
            raise ModelError(f"{self.url} returned {len(vectors)} embeddings for {len(texts)} inputs")
        return vectors


def _pack(vec: list[float]) -> tuple[bytes, float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array.array("f", vec).tobytes(), norm


class VectorIndex:
    def __init__(self, root: Path, scanner: RepoScanner, cfg: EmbeddingsConfig, db_path: Path | None = None):
        self.root = root
        self.scanner = scanner
        self.cfg = cfg
        self.path = db_path or vector_path(root)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._init()
        self._cache: tuple[list[tuple[str, int, int]], Any, list[float]] | None = None
        self.last_refresh: dict[str, Any] = {}

    def _init(self) -> None:
        with self._lock, self._db:
            if self._db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                self._db.executescript("DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS chunks; "
                                       "DROP TABLE IF EXISTS meta;")
                self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, chunks INTEGER);
                CREATE TABLE IF NOT EXISTS chunks (path TEXT, start INTEGER, end INTEGER, vec BLOB, norm REAL);
                CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            """)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def clear(self) -> None:
        with self._lock, self._db:
            self._db.executescript("DELETE FROM files; DELETE FROM chunks; DELETE FROM meta;")
        self._cache = None

    def _candidates(self) -> dict[str, tuple[float, int]]:
        out: dict[str, tuple[float, int]] = {}
        for rel, entry in sorted(self.scanner.scan().items()):
            if is_secret_name(rel.rsplit("/", 1)[-1]) or not 0 < entry.size <= self.cfg.max_file_bytes:
                continue
            out[rel] = (entry.mtime, entry.size)
            if len(out) >= self.cfg.max_files:
                break
        return out

    async def refresh(self, client: EmbeddingClient, *, redact: Callable[[str], str] | None = None,
                      progress: Callable[[int, int], None] | None = None, rescan: bool = False) -> dict[str, Any]:
        """Embed new and changed files and drop removed ones. Progress is saved per batch, so an interrupted
        refresh resumes where it stopped."""
        start = time.monotonic()
        if rescan:
            self.scanner.scan(refresh=True)
        with self._lock:
            if self._meta("model") not in (None, client.model):
                self.clear()  # vectors from different models are not comparable
            known = {p: (m, s) for p, m, s in self._db.execute("SELECT path, mtime, size FROM files")}
        current = await asyncio.to_thread(self._candidates)
        removed = [p for p in known if p not in current]
        changed = [p for p, ms in current.items() if known.get(p) != ms]
        if removed:
            with self._lock, self._db:
                for rel in removed:
                    self._db.execute("DELETE FROM files WHERE path=?", (rel,))
                    self._db.execute("DELETE FROM chunks WHERE path=?", (rel,))
            self._cache = None
        embedded = chunks_done = 0
        pending: list[tuple[str, list[tuple[int, int, str]]]] = []
        pending_chunks = 0

        async def flush() -> None:
            nonlocal pending, pending_chunks, embedded, chunks_done
            texts = [(redact or str)(f"{rel}\n{body}") for rel, chunks in pending for _, _, body in chunks]
            vectors: list[list[float]] = []
            for i in range(0, len(texts), self.cfg.batch_size):
                vectors += await client.embed(texts[i:i + self.cfg.batch_size])
            k = 0
            with self._lock, self._db:
                for rel, chunks in pending:
                    self._db.execute("DELETE FROM chunks WHERE path=?", (rel,))
                    rows = []
                    for s, e, _ in chunks:
                        blob, norm = _pack(vectors[k])
                        rows.append((rel, s, e, blob, norm))
                        k += 1
                    self._db.executemany("INSERT INTO chunks VALUES (?,?,?,?,?)", rows)
                    self._db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?)", (rel, *current[rel], len(rows)))
                if vectors:
                    self._db.execute("INSERT OR REPLACE INTO meta VALUES ('dims', ?)", (str(len(vectors[0])),))
                self._db.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (client.model,))
                self._db.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)", (str(time.time()),))
            self._cache = None
            embedded += len(pending)
            chunks_done += k
            pending, pending_chunks = [], 0
            if progress:
                progress(embedded, len(changed))

        for rel in changed:
            try:
                raw = (self.root / rel).read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                chunks: list[tuple[int, int, str]] = []  # binary: remember it, embed nothing
            else:
                chunks = chunk_text(raw.decode("utf-8", errors="replace"), self.cfg.chunk_lines,
                                    self.cfg.overlap_lines)
            pending.append((rel, chunks))
            pending_chunks += len(chunks)
            if pending_chunks >= self.cfg.batch_size * 4:
                await flush()
        if pending:
            await flush()
        self.last_refresh = {"updated": embedded, "removed": len(removed), "chunks": chunks_done,
                             "files": len(current), "seconds": round(time.monotonic() - start, 3)}
        return self.last_refresh

    def _load(self) -> tuple[list[tuple[str, int, int]], Any, list[float]]:
        if self._cache is None:
            with self._lock:
                rows = self._db.execute("SELECT path, start, end, vec, norm FROM chunks").fetchall()
            keys = [(r[0], r[1], r[2]) for r in rows]
            norms = [r[4] for r in rows]
            try:
                import numpy as np
                matrix: Any = (np.vstack([np.frombuffer(r[3], dtype=np.float32) for r in rows])
                               if rows else np.zeros((0, 0), dtype=np.float32))
            except ImportError:
                matrix = [array.array("f", r[3]) for r in rows]
            self._cache = (keys, matrix, norms)
        return self._cache

    def search(self, query_vec: list[float], *, limit: int = 8, path: str = "") -> list[dict[str, Any]]:
        keys, matrix, norms = self._load()
        if not keys:
            return []
        qn = math.sqrt(sum(x * x for x in query_vec)) or 1.0
        prefix = path.strip("/")
        try:
            import numpy as np
            if isinstance(matrix, np.ndarray):
                if matrix.shape[1] != len(query_vec):
                    raise ModelError("The embedding model's dimensions changed; rebuild the index")
                scores = (matrix @ np.asarray(query_vec, dtype=np.float32)) / (np.asarray(norms) * qn)
                order = np.argsort(-scores)
                score_of = lambda i: float(scores[i])  # noqa: E731
                ranked = [int(i) for i in order]
            else:
                raise ImportError
        except ImportError:
            if matrix and len(matrix[0]) != len(query_vec):
                raise ModelError("The embedding model's dimensions changed; rebuild the index") from None
            plain = [sum(a * b for a, b in zip(row, query_vec)) / (n * qn) for row, n in zip(matrix, norms)]
            ranked = sorted(range(len(plain)), key=lambda i: -plain[i])
            score_of = lambda i: plain[i]  # noqa: E731
        out: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        for i in ranked:
            rel, s, e = keys[i]
            if prefix and not (rel == prefix or rel.startswith(prefix + "/")):
                continue
            if seen.get(rel, 0) >= 2:  # at most two windows per file, so one file cannot crowd out the rest
                continue
            seen[rel] = seen.get(rel, 0) + 1
            out.append({"path": rel, "start": s, "end": e, "score": round(score_of(i), 4)})
            if len(out) >= limit:
                break
        return out

    def stats(self) -> dict[str, Any]:
        with self._lock:
            files, chunks = self._db.execute("SELECT COUNT(*), COALESCE(SUM(chunks), 0) FROM files").fetchone()
            model, dims, updated = self._meta("model"), self._meta("dims"), self._meta("updated_at")
        return {"path": str(self.path), "files": files, "chunks": chunks, "model": model,
                "dims": int(dims) if dims else None, "updated_at": float(updated) if updated else None}


class SemanticSearch:
    """Index plus endpoint for one workspace: refreshes incrementally before each query."""

    def __init__(self, root: Path, scanner: RepoScanner, cfg: KodexConfig, *, transport: Any = None,
                 redact: Callable[[str], str] | None = None, db_path: Path | None = None):
        provider = cfg.embeddings_provider()
        if provider is None:
            raise ValueError("semantic search is not enabled (context.embeddings)")
        emb = cfg.context.embeddings
        self.index = VectorIndex(root, scanner, emb, db_path=db_path)
        self.client = EmbeddingClient(provider, emb.model or "", transport=transport)
        self.redact = redact
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock(self) -> asyncio.Lock:
        loop = id(asyncio.get_running_loop())
        return self._locks.setdefault(loop, asyncio.Lock())

    async def refresh(self, **kw: Any) -> dict[str, Any]:
        async with self._lock():
            return await self.index.refresh(self.client, redact=self.redact, **kw)

    async def search(self, query: str, *, limit: int = 8, path: str = "") -> tuple[list[dict[str, Any]], dict]:
        stats = await self.refresh()
        vec = (await self.client.embed([query]))[0]
        return await asyncio.to_thread(self.index.search, vec, limit=limit, path=path), stats

    def close(self) -> None:
        self.index.close()


def open_semantic(root: Path, cfg: KodexConfig, *, transport: Any = None) -> SemanticSearch:
    """Semantic search for ``root`` with the same ignore rules and redaction as a session (CLI and API)."""
    from kodex.config.loader import secret_values
    from kodex.context.ignore import IgnoreRules
    from kodex.security.redaction import Redactor
    rules = IgnoreRules(root, cfg.context.extra_ignore, cfg.context.max_file_bytes)
    return SemanticSearch(root, RepoScanner(root, rules), cfg, transport=transport,
                          redact=Redactor(secret_values(cfg)))
