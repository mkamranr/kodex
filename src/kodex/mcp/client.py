"""Minimal MCP client (TOOL-09): JSON-RPC 2.0 over stdio or streamable HTTP.

Only what Kodex needs as a tool host: ``initialize``, ``tools/list`` and ``tools/call``, plus answering
``ping`` and sending ``notifications/cancelled``. No sampling, roots or resources are offered to servers.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx

from kodex import __version__
from kodex.config.models import McpServerConfig
from kodex.shared.util import is_windows
from kodex.tools.shell import kill_tree, scrubbed_env

PROTOCOL_VERSION = "2025-06-18"
MAX_LINE = 16 * 1024 * 1024


class McpError(Exception):
    pass


class McpClient:
    """One connection to one server. Subclasses implement the transport."""

    def __init__(self, server: McpServerConfig):
        self.server = server
        self._ids = itertools.count(1)
        self.server_info: dict[str, Any] = {}
        self.instructions: str | None = None
        self.protocol_version: str | None = None

    # --------------------------------------------------------------- transport
    async def _open(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _request(self, msg: dict[str, Any], timeout: float) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:  # pragma: no cover
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def kill(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    @property
    def alive(self) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError

    # ---------------------------------------------------------------- protocol
    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        rid = next(self._ids)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        timeout = timeout or self.server.timeout_seconds
        try:
            reply = await asyncio.wait_for(self._request(msg, timeout), timeout)
        except asyncio.TimeoutError:
            await self._cancel(rid, "timed out")
            raise McpError(f"{method} timed out after {timeout:g}s") from None
        except asyncio.CancelledError:
            await self._cancel(rid, "cancelled by the user")
            raise
        if "error" in reply:
            err = reply["error"] or {}
            raise McpError(f"{method} failed: {err.get('message', err)} (code {err.get('code')})")
        return reply.get("result")

    async def _cancel(self, rid: int, reason: str) -> None:
        try:
            await asyncio.wait_for(self._notify("notifications/cancelled", {"requestId": rid, "reason": reason}), 2)
        except Exception:  # noqa: BLE001 - best effort
            pass

    async def start(self) -> None:
        await self._open()
        result = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "kodex", "version": __version__}}, timeout=self.server.startup_timeout_seconds)
        if not isinstance(result, dict):
            raise McpError("initialize returned no result")
        self.server_info = result.get("serverInfo") or {}
        self.instructions = result.get("instructions")
        self.protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
        await self._notify("notifications/initialized")

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor = None
        for _ in range(50):  # pagination guard
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {}) or {}
            tools.extend(t for t in result.get("tools", []) if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self.request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise McpError("tools/call returned no result")
        return result

    @staticmethod
    def answer(msg: dict[str, Any]) -> dict[str, Any]:
        """Reply to a request the server sent us: we only support ping."""
        if msg.get("method") == "ping":
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Method not supported"}}


class StdioClient(McpClient):
    """Server as a child process; newline-delimited JSON on stdin/stdout, stderr kept for diagnostics."""

    def __init__(self, server: McpServerConfig, cwd: Path, pass_env: list[str] | None = None):
        super().__init__(server)
        self.cwd = cwd
        self.pass_env = pass_env or []
        self.proc: asyncio.subprocess.Process | None = None
        self._pending: dict[Any, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._stderr: collections.deque[str] = collections.deque(maxlen=40)
        self._tasks: list[asyncio.Task] = []

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def stderr_tail(self) -> str:
        return "".join(self._stderr)[-2000:]

    async def _open(self) -> None:
        assert self.server.command
        exe = shutil.which(self.server.command)
        if exe is None:
            raise McpError(f"command not found: {self.server.command}")
        env = scrubbed_env([*self.pass_env, *self.server.env_allow])
        env.update(self.server.env)
        kwargs: dict[str, Any] = {}
        if is_windows():
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = await asyncio.create_subprocess_exec(
                exe, *self.server.args, cwd=str(self.cwd), env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=MAX_LINE, **kwargs)
        except OSError as e:
            raise McpError(f"cannot start {self.server.command}: {e}") from e
        self._tasks = [asyncio.create_task(self._read_loop()), asyncio.create_task(self._drain_stderr())]

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self._stderr.append(line.decode("utf-8", "replace"))

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    continue  # oversized line: drop it
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # servers sometimes log to stdout; ignore non-protocol lines
                for m in msg if isinstance(msg, list) else [msg]:
                    if not isinstance(m, dict):
                        continue
                    if "method" in m and "id" in m:
                        try:
                            await self._write(self.answer(m))
                        except McpError:
                            pass
                    elif "id" in m and m["id"] in self._pending:
                        fut = self._pending.pop(m["id"])
                        if not fut.done():
                            fut.set_result(m)
        finally:
            tail = self.stderr_tail().strip()
            err = McpError("server exited" + (f": {tail[-500:]}" if tail else ""))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def _write(self, msg: dict[str, Any]) -> None:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise McpError("server is not running")
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as e:
                raise McpError("server closed its input") from e

    async def _request(self, msg: dict[str, Any], timeout: float) -> dict[str, Any]:
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg["id"]] = fut
        try:
            await self._write(msg)
            return await fut
        finally:
            self._pending.pop(msg["id"], None)

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    async def close(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()  # well-behaved servers exit on EOF
                await asyncio.wait_for(proc.wait(), 2)
            except (asyncio.TimeoutError, OSError):
                pass
            await kill_tree(proc)
        for t in self._tasks:
            t.cancel()
        self._tasks = []

    async def kill(self) -> None:
        if self.proc is not None:
            await kill_tree(self.proc)
        await self.close()


class HttpClient(McpClient):
    """Streamable HTTP transport: each message is a POST; replies come back as JSON or as an SSE stream."""

    def __init__(self, server: McpServerConfig, transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(server)
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self.session_id: str | None = None

    @property
    def alive(self) -> bool:
        return self._http is not None

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        for header, var in self.server.headers_env.items():
            if os.environ.get(var):
                h[header] = os.environ[var]
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    async def _open(self) -> None:
        self._http = httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(10, read=None),
                                       follow_redirects=False)

    async def _post(self, msg: dict[str, Any]) -> httpx.Response:
        assert self._http is not None and self.server.url
        try:
            return await self._http.send(self._http.build_request("POST", self.server.url, json=msg,
                                                                  headers=self._headers()), stream=True)
        except httpx.HTTPError as e:
            raise McpError(f"cannot reach {self.server.url}: {e}") from e

    async def _request(self, msg: dict[str, Any], timeout: float) -> dict[str, Any]:
        r = await self._post(msg)
        try:
            if r.status_code >= 400:
                await r.aread()
                raise McpError(f"HTTP {r.status_code}: {r.text[:300]}")
            if sid := r.headers.get("mcp-session-id"):
                self.session_id = sid
            if r.headers.get("content-type", "").startswith("text/event-stream"):
                data: list[str] = []
                async for line in r.aiter_lines():
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        reply = self._match("\n".join(data), msg["id"])
                        data = []
                        if reply is not None:
                            return reply
                if data and (reply := self._match("\n".join(data), msg["id"])) is not None:
                    return reply
                raise McpError("stream ended without a reply")
            body = json.loads(await r.aread() or b"{}")
            for m in body if isinstance(body, list) else [body]:
                if isinstance(m, dict) and m.get("id") == msg["id"]:
                    return m
            raise McpError("response did not contain a reply")
        except json.JSONDecodeError as e:
            raise McpError(f"invalid JSON from server: {e}") from e
        finally:
            await r.aclose()

    @staticmethod
    def _match(data: str, rid: Any) -> dict[str, Any] | None:
        try:
            m = json.loads(data)
        except json.JSONDecodeError:
            return None
        return m if isinstance(m, dict) and m.get("id") == rid and "method" not in m else None

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        r = await self._post({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})
        await r.aclose()

    async def close(self) -> None:
        if self._http is None:
            return
        if self.session_id and self.server.url:
            try:
                await self._http.delete(self.server.url, headers=self._headers())
            except httpx.HTTPError:
                pass
        await self._http.aclose()
        self._http = None

    async def kill(self) -> None:
        await self.close()
