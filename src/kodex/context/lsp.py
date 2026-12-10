"""Optional Language Server Protocol client (TOOL-08): exact definitions and references.

Configured in the user config (``lsp_servers``). Servers start lazily, one per configured server, the first
time a tool needs a language they serve, and stop with the runtime. Kodex only reads through them: it opens
documents, asks for references or definitions, and never applies edits or code actions.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import pathname2url

from kodex.config.models import LspServerConfig
from kodex.context.scanner import LANG_BY_EXT
from kodex.shared.util import is_windows
from kodex.tools.shell import kill_tree, scrubbed_env

LANGUAGE_IDS = {"Python": "python", "TypeScript": "typescript", "JavaScript": "javascript", "C#": "csharp",
                "Java": "java", "Go": "go", "Rust": "rust", "C": "c", "C++": "cpp", "C/C++": "cpp", "Kotlin": "kotlin",
                "Ruby": "ruby", "PHP": "php", "Swift": "swift", "Scala": "scala", "Dart": "dart", "Lua": "lua"}


class LspError(Exception):
    pass


def path_to_uri(p: Path) -> str:
    return "file:" + pathname2url(str(p.resolve()))


def uri_to_path(uri: str) -> Path | None:
    u = urlparse(uri)
    if u.scheme != "file":
        return None
    path = unquote(u.path)
    if is_windows() and len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return Path(path)


def language_of(rel: str) -> str | None:
    return LANG_BY_EXT.get(os.path.splitext(rel)[1].lower())


class LspClient:
    def __init__(self, server: LspServerConfig, root: Path, pass_env: list[str] | None = None):
        self.server = server
        self.root = root
        self.pass_env = pass_env or []
        self.proc: asyncio.subprocess.Process | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self._write_lock = asyncio.Lock()
        self._opened: dict[str, tuple[float, int]] = {}  # uri -> (mtime, version)
        self.capabilities: dict[str, Any] = {}

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        exe = shutil.which(self.server.command)
        if exe is None:
            raise LspError(f"command not found: {self.server.command}")
        kwargs: dict[str, Any] = {}
        if is_windows():
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = await asyncio.create_subprocess_exec(
                exe, *self.server.args, cwd=str(self.root), env=scrubbed_env([*self.pass_env, *self.server.env_allow]),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                **kwargs)
        except OSError as e:
            raise LspError(f"cannot start {self.server.command}: {e}") from e
        self._tasks = [asyncio.create_task(self._read_loop())]
        root_uri = path_to_uri(self.root)
        result = await self.request("initialize", {
            "processId": os.getpid(), "rootUri": root_uri, "rootPath": str(self.root),
            "workspaceFolders": [{"uri": root_uri, "name": self.root.name}],
            "initializationOptions": self.server.initialization_options or None,
            "capabilities": {
                "textDocument": {"synchronization": {"didSave": False}, "references": {}, "definition": {},
                                 "documentSymbol": {"hierarchicalDocumentSymbolSupport": True}},
                "workspace": {"workspaceFolders": True, "configuration": True}},
        }, timeout=self.server.startup_timeout_seconds)
        self.capabilities = (result or {}).get("capabilities", {})
        await self.notify("initialized", {})

    # ----------------------------------------------------------------------------------- transport
    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        out = self.proc.stdout
        try:
            while True:
                length = None
                while True:
                    line = await out.readline()
                    if not line:
                        return
                    line = line.strip()
                    if not line:
                        break
                    name, _, value = line.decode("ascii", "replace").partition(":")
                    if name.lower() == "content-length":
                        length = int(value.strip())
                if length is None:
                    continue
                body = await out.readexactly(length)
                try:
                    msg = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if "method" in msg and "id" in msg:
                    await self._answer(msg)
                elif "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if not fut.done():
                        fut.set_result(msg)
        except (asyncio.IncompleteReadError, ConnectionResetError, ValueError):
            return
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(LspError("language server exited"))
            self._pending.clear()

    async def _answer(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "workspace/configuration":
            result: Any = [None] * len((msg.get("params") or {}).get("items", []))
        elif method == "workspace/workspaceFolders":
            result = [{"uri": path_to_uri(self.root), "name": self.root.name}]
        else:  # registerCapability, workDoneProgress/create, showMessageRequest, ...: acknowledge
            result = None
        try:
            await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except LspError:
            pass

    async def _write(self, msg: dict[str, Any]) -> None:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise LspError("language server is not running")
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        async with self._write_lock:
            try:
                self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as e:
                raise LspError("language server closed its input") from e

    async def request(self, method: str, params: Any, *, timeout: float | None = None) -> Any:
        rid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            reply = await asyncio.wait_for(fut, timeout or self.server.timeout_seconds)
        except asyncio.TimeoutError:
            try:
                await self.notify("$/cancelRequest", {"id": rid})
            except LspError:
                pass
            raise LspError(f"{method} timed out") from None
        finally:
            self._pending.pop(rid, None)
        if "error" in reply:
            raise LspError(f"{method} failed: {(reply['error'] or {}).get('message')}")
        return reply.get("result")

    async def notify(self, method: str, params: Any) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    # ------------------------------------------------------------------------------------- features
    async def sync(self, path: Path) -> str:
        """Open (or refresh) a document so the server sees its current content. Returns its URI."""
        uri = path_to_uri(path)
        mtime = path.stat().st_mtime
        text = path.read_text(encoding="utf-8", errors="replace")
        state = self._opened.get(uri)
        if state is None:
            lang = LANGUAGE_IDS.get(language_of(path.name) or "", "plaintext")
            if path.suffix.lower() == ".tsx":
                lang = "typescriptreact"
            elif path.suffix.lower() == ".jsx":
                lang = "javascriptreact"
            await self.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": lang, "version": 1, "text": text}})
            self._opened[uri] = (mtime, 1)
        elif state[0] != mtime:
            version = state[1] + 1
            await self.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                         "contentChanges": [{"text": text}]})
            self._opened[uri] = (mtime, version)
        return uri

    @staticmethod
    def _locations(result: Any) -> list[tuple[Path, int, int]]:
        items = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
        out = []
        for loc in items:
            if not isinstance(loc, dict):
                continue
            uri = loc.get("uri") or loc.get("targetUri")
            rng = loc.get("range") or loc.get("targetSelectionRange") or loc.get("targetRange") or {}
            p = uri_to_path(uri) if uri else None
            start = rng.get("start") or {}
            if p is not None:
                out.append((p, int(start.get("line", 0)) + 1, int(start.get("character", 0))))
        return out

    async def references(self, path: Path, line: int, col: int) -> list[tuple[Path, int, int]]:
        """``line`` is 1-based, ``col`` 0-based. Returns (absolute path, 1-based line, column)."""
        uri = await self.sync(path)
        result = await self.request("textDocument/references", {
            "textDocument": {"uri": uri}, "position": {"line": line - 1, "character": col},
            "context": {"includeDeclaration": True}})
        return self._locations(result)

    async def definition(self, path: Path, line: int, col: int) -> list[tuple[Path, int, int]]:
        uri = await self.sync(path)
        result = await self.request("textDocument/definition", {
            "textDocument": {"uri": uri}, "position": {"line": line - 1, "character": col}})
        return self._locations(result)

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None:
            try:
                await self.request("shutdown", None, timeout=2)
                await self.notify("exit", None)
                await asyncio.wait_for(proc.wait(), 2)
            except (LspError, asyncio.TimeoutError, OSError):
                pass
            await kill_tree(proc)
        for t in self._tasks:
            t.cancel()
        self._tasks = []


class LspManager:
    """Language servers for one workspace, started on first use per language."""

    def __init__(self, servers: list[LspServerConfig], root: Path, pass_env: list[str] | None = None):
        self.servers = [s for s in servers if s.enabled]
        self.root = root
        self.pass_env = pass_env or []
        self.clients: dict[str, LspClient] = {}
        self.errors: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def server_for(self, language: str | None) -> LspServerConfig | None:
        if not language:
            return None
        return next((s for s in self.servers if language.lower() in (x.lower() for x in s.languages)), None)

    async def client_for(self, language: str | None) -> LspClient | None:
        """A running client for the language, or None (no server configured, or it failed to start)."""
        server = self.server_for(language)
        if server is None or server.id in self.errors:
            return None
        async with self._locks.setdefault(server.id, asyncio.Lock()):
            c = self.clients.get(server.id)
            if c is not None and c.alive:
                return c
            c = LspClient(server, self.root, self.pass_env)
            try:
                await c.start()
            except LspError as e:
                self.errors[server.id] = str(e)
                await c.close()
                return None
            self.clients[server.id] = c
            return c

    def status(self) -> list[dict[str, Any]]:
        return [{"id": s.id, "languages": s.languages, "command": " ".join([s.command, *s.args]),
                 "running": bool(self.clients.get(s.id) and self.clients[s.id].alive), "error": self.errors.get(s.id)}
                for s in self.servers]

    async def aclose(self) -> None:
        clients, self.clients = list(self.clients.values()), {}
        await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)
