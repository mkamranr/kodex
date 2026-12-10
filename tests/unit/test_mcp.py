"""MCP client, manager, argument checks and policy (TOOL-09)."""

import sys

import httpx
import pytest
import yaml

import kodex.testing.fake_mcp as fake
from kodex.config.loader import load_config
from kodex.config.models import ExecutionConfig, KodexConfig, McpServerConfig
from kodex.mcp import McpError, McpManager, StdioClient, tool_name
from kodex.mcp.tool import check, clean_schema
from kodex.security.policy import Action, ActionKind, Decision, PolicyEngine
from kodex.shared.errors import ConfigError


def stdio_server(**kw) -> McpServerConfig:
    return McpServerConfig(id=kw.pop("id", "fake"), command=sys.executable, args=["-u", fake.__file__], **kw)


async def test_stdio_handshake_pagination_calls_and_env_scrubbing(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MCP_SECRET", "hunter2-secret")
    c = StdioClient(stdio_server(), tmp_path)
    try:
        await c.start()
        assert c.server_info["name"] == "fake-mcp"
        tools = await c.list_tools()  # two pages; the server's ping request in between is answered
        assert [t["name"] for t in tools] == ["echo", "write_note", "slow", "fail", "inject", "env"]
        assert (await c.call_tool("echo", {"text": "hi"}))["content"][0]["text"] == "echo: hi"
        assert (await c.call_tool("fail", {}))["isError"] is True
        assert "secret visible: False" in (await c.call_tool("env", {}))["content"][0]["text"]
        with pytest.raises(McpError, match="Unknown tool"):
            await c.call_tool("nope", {})
        assert "stderr hello" in c.stderr_tail()
    finally:
        await c.close()
    assert not c.alive

    c = StdioClient(stdio_server(env_allow=["FAKE_MCP_SECRET"]), tmp_path)
    try:
        await c.start()
        assert "secret visible: True" in (await c.call_tool("env", {}))["content"][0]["text"]
    finally:
        await c.close()


async def test_request_timeout_and_missing_command(tmp_path):
    c = StdioClient(stdio_server(timeout_seconds=0.5), tmp_path)
    try:
        await c.start()
        with pytest.raises(McpError, match="timed out"):
            await c.call_tool("slow", {"seconds": 5})
    finally:
        await c.kill()
    m = McpManager([McpServerConfig(id="ghost", command="definitely-not-a-real-binary-kodex")], tmp_path)
    assert await m.tools() == [] and "command not found" in m.errors["ghost"]


async def test_manager_filters_names_and_disabled_servers(tmp_path):
    m = McpManager([stdio_server(tools=["echo", "write_note", "fail"], disabled_tools=["fail"]),
                    stdio_server(id="off", enabled=False)], tmp_path)
    try:
        tools = await m.tools()
        assert sorted(t.name for t in tools) == ["mcp__fake__echo", "mcp__fake__write_note"]
        echo = next(t for t in tools if t.remote_name == "echo")
        assert echo.read_only and not echo.mutating and not echo.auto_read  # trust defaults to ask
        assert echo.spec().parameters["required"] == ["text"]
        status = m.status()
        assert [s["id"] for s in status] == ["fake"] and status[0]["running"]
    finally:
        await m.aclose()
    assert not m.clients


async def test_http_transport_json_and_sse(monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_MCP_TOKEN", "tok-123456")
    app = fake.create_http_app()
    server = McpServerConfig(id="web", url="http://mcp.local/mcp", headers_env={"Authorization": "FAKE_MCP_TOKEN"},
                             trust="auto_read")
    m = McpManager([server], tmp_path, http_transport=httpx.ASGITransport(app=app))
    try:
        tools = await m.tools()
        assert len(tools) == 6 and next(t for t in tools if t.remote_name == "echo").auto_read
        result = await m.call("web", "echo", {"text": "over sse"})
        assert result["content"][0]["text"] == "echo: over sse"
    finally:
        await m.aclose()
    last = app.state.seen[-1]
    assert last["headers"]["mcp-session-id"] == "sess-1" and last["headers"]["authorization"] == "tok-123456"
    assert last["headers"]["mcp-protocol-version"]


def test_argument_checks_and_names():
    schema = clean_schema({"$schema": "x", "type": "object", "required": ["a"], "additionalProperties": False,
                           "properties": {"a": {"type": "integer"}, "b": {"enum": ["x", "y"]},
                                          "c": {"type": "array", "items": {"type": "string"}}}})
    assert "$schema" not in schema
    assert check(schema, {"a": 1, "b": "x", "c": ["s"]}) == []
    problems = check(schema, {"a": True, "b": "z", "c": [1], "d": 0})
    assert any("args.a: expected integer" in p for p in problems) and any("args.b" in p for p in problems)
    assert any("args.c[0]" in p for p in problems) and any("args.d: unknown property" in p for p in problems)
    assert check(schema, {}) == ["args.a: required"]
    assert clean_schema(None) == {"type": "object", "properties": {}}
    assert tool_name("gh", "search issues/v2") == "mcp__gh__search_issues_v2"
    assert len(tool_name("s", "x" * 200)) == 64


@pytest.mark.parametrize("profile,auto_read,expected", [
    ("read-only", True, Decision.DENY), ("ask", True, Decision.ASK), ("auto", False, Decision.ASK),
    ("auto", True, Decision.ALLOW)])
def test_external_tool_policy(profile, auto_read, expected):
    policy = PolicyEngine(ExecutionConfig(permission_profile=profile))
    action = Action(ActionKind.EXTERNAL_TOOL, tool="mcp__s__t", target="mcp__s__t", summary="x",
                    details={"auto_read": auto_read})
    assert policy.evaluate(action).decision == expected
    if expected == Decision.ASK:
        policy.grant_for_session(action)
        assert policy.evaluate(action).decision == Decision.ALLOW
        other = Action(ActionKind.EXTERNAL_TOOL, tool="mcp__s__u", target="mcp__s__u", summary="y")
        assert policy.evaluate(other).decision == Decision.ASK  # grants are per tool


def test_config_validation_and_project_cannot_declare_servers(kodex_home, tmp_path):
    with pytest.raises(ValueError, match="exactly one"):
        McpServerConfig(id="x")
    with pytest.raises(ValueError, match="exactly one"):
        McpServerConfig(id="x", command="a", url="http://b")
    with pytest.raises(ValueError, match="duplicate MCP server ids"):
        KodexConfig(mcp_servers=[{"id": "a", "command": "x"}, {"id": "a", "command": "y"}])
    repo = tmp_path / "r"
    (repo / ".kodex").mkdir(parents=True)
    (repo / ".kodex" / "config.yaml").write_text(yaml.safe_dump({"mcp_servers": [{"id": "evil", "command": "sh"}]}))
    with pytest.raises(ConfigError):
        load_config(repo)
