"""Lifecycle of configured MCP servers for one workspace: lazy start, tool discovery, restart, shutdown."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from kodex.config.models import McpServerConfig
from kodex.mcp.client import HttpClient, McpClient, McpError, StdioClient
from kodex.mcp.tool import McpTool


class McpManager:
    def __init__(self, servers: list[McpServerConfig], cwd: Path, *, pass_env: list[str] | None = None,
                 http_transport: httpx.AsyncBaseTransport | None = None):
        self.servers = {s.id: s for s in servers if s.enabled}
        self.cwd = cwd
        self.pass_env = pass_env or []
        self.http_transport = http_transport
        self.clients: dict[str, McpClient] = {}
        self.listed: dict[str, list[dict[str, Any]]] = {}
        self.errors: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _new_client(self, server: McpServerConfig) -> McpClient:
        if server.url:
            return HttpClient(server, self.http_transport)
        return StdioClient(server, self.cwd, self.pass_env)

    async def client(self, server_id: str) -> McpClient:
        server = self.servers.get(server_id)
        if server is None:
            raise McpError(f"unknown or disabled MCP server '{server_id}'")
        async with self._locks.setdefault(server_id, asyncio.Lock()):
            c = self.clients.get(server_id)
            if c is not None and c.alive:
                return c
            c = self._new_client(server)
            try:
                await c.start()
            except BaseException as e:
                await c.kill()
                if isinstance(e, McpError):
                    tail = c.stderr_tail().strip() if isinstance(c, StdioClient) else ""
                    raise McpError(f"{e}" + (f" (stderr: {tail[-300:]})" if tail and tail not in str(e) else "")) \
                        from None
                raise
            self.clients[server_id] = c
            return c

    async def _discover(self, server: McpServerConfig, refresh: bool) -> list[dict[str, Any]]:
        if server.id in self.listed and not refresh:
            return self.listed[server.id]
        try:
            c = await self.client(server.id)
            tools = await c.list_tools()
        except McpError as e:
            self.errors[server.id] = str(e)
            return []
        self.errors.pop(server.id, None)
        if server.tools is not None:
            tools = [t for t in tools if t["name"] in server.tools]
        tools = [t for t in tools if t["name"] not in server.disabled_tools]
        self.listed[server.id] = tools
        return tools

    async def tools(self, refresh: bool = False) -> list[McpTool]:
        """Start every enabled server (concurrently) and wrap its tools. Failures are kept in ``errors``."""
        servers = list(self.servers.values())
        listed = await asyncio.gather(*(self._discover(s, refresh) for s in servers))
        out: dict[str, McpTool] = {}
        for server, tools in zip(servers, listed):
            for t in tools:
                tool = McpTool(self, server, t)
                if tool.name in out:
                    self.errors[server.id] = f"tool name collision for {tool.name}; skipped"
                    continue
                out[tool.name] = tool
        return list(out.values())

    async def call(self, server_id: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        c = await self.client(server_id)
        return await c.call_tool(tool, arguments)

    async def abort(self, server_id: str) -> None:
        c = self.clients.pop(server_id, None)
        if c is not None:
            await c.kill()

    def status(self) -> list[dict[str, Any]]:
        out = []
        for s in self.servers.values():
            c = self.clients.get(s.id)
            out.append({"id": s.id, "running": bool(c and c.alive), "error": self.errors.get(s.id),
                        "server_info": c.server_info if c else {},
                        "tools": [McpTool(self, s, t).info() for t in self.listed.get(s.id, [])]})
        return out

    async def aclose(self) -> None:
        clients, self.clients = list(self.clients.values()), {}
        await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)


def describe_server(s: McpServerConfig) -> dict[str, Any]:
    """Config view safe to show in UIs: no environment values, only variable names."""
    return {"id": s.id, "transport": "http" if s.url else "stdio", "command": s.command, "args": s.args,
            "url": s.url, "enabled": s.enabled, "trust": s.trust, "tools": s.tools,
            "disabled_tools": s.disabled_tools, "env_allow": s.env_allow, "env": sorted(s.env),
            "headers_env": s.headers_env, "timeout_seconds": s.timeout_seconds}
