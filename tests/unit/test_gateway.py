import json

import httpx
import pytest

from kodex.config.models import KodexConfig
from kodex.llm_gateway.capabilities import probe
from kodex.llm_gateway.gateway import ModelGateway
from kodex.llm_gateway.text_tools import extract_text_tool_calls
from kodex.llm_gateway.types import ChatMessage, TextDelta, ToolCall, ToolCallsReady, ToolSpec
from kodex.shared.errors import ModelError
from kodex.testing.mock_server import MockState, create_app

TOOLS = [ToolSpec("read_file", "Read", {"type": "object", "properties": {"path": {"type": "string"}}})]


def gw(state, **model_overrides):
    cfg = KodexConfig.model_validate({
        "default_model": "m", "fallback_models": {"m": ["backup"]},
        "providers": [{"id": "p", "base_url": "http://x/v1", "max_retries": 1,
                       "models": [{"id": "m", "model_name": "mock-coder", **model_overrides},
                                  {"id": "backup", "model_name": "mock-backup"}]}]})
    return ModelGateway(cfg, transport=httpx.ASGITransport(app=create_app(state)))


async def collect(adapter, messages=None, tools=TOOLS):
    text, calls = "", []
    async for ev in adapter.stream_chat(messages or [ChatMessage("user", "hi")], tools):
        if isinstance(ev, TextDelta):
            text += ev.text
        elif isinstance(ev, ToolCallsReady):
            calls = ev.calls
    return text, calls


async def test_streaming_text_and_tool_calls():
    state = MockState(script=[{"text": "Looking now.", "tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]}])
    text, calls = await collect(gw(state).adapter("m"))
    assert text == "Looking now."
    assert calls[0].name == "read_file" and json.loads(calls[0].arguments) == {"path": "a.py"}
    body = state.requests[0]
    assert body["stream"] is True and body["tools"][0]["function"]["name"] == "read_file"


async def test_text_tool_call_recovery_in_auto_mode():
    state = MockState(script=[{"text": "Let me read it.", "raw_text_tool_calls": True,
                               "tool_calls": [{"name": "read_file", "arguments": {"path": "b.py"}}]}])
    text, calls = await collect(gw(state).adapter("m"))
    assert "<tool_call" not in text and text.strip() == "Let me read it."
    assert calls and calls[0].name == "read_file"


async def test_text_mode_sends_no_tools_and_renders_history():
    state = MockState(script=[{"text": "ok"}])
    adapter = gw(state, tool_call_mode="text").adapter("m")
    history = [ChatMessage("system", "sys"), ChatMessage("user", "hi"),
               ChatMessage("assistant", None, [ToolCall("c1", "read_file", '{"path":"a"}')]),
               ChatMessage("tool", "content", tool_call_id="c1", name="read_file")]
    await collect(adapter, history)
    body = state.requests[0]
    assert "tools" not in body
    assert "<tool_call>" in body["messages"][0]["content"]  # protocol in system prompt
    assert all(m["role"] != "tool" for m in body["messages"])


async def test_non_streaming_mode():
    state = MockState(script=[{"text": "", "tool_calls": [{"name": "read_file", "arguments": {"path": "c"}}]}])
    adapter = gw(state, capabilities={"streaming": False}).adapter("m")
    _, calls = await collect(adapter)
    assert state.requests[0]["stream"] is False and calls[0].name == "read_file"


async def test_retry_on_transient_error():
    state = MockState(script=[{"error": 503}, {"text": "recovered"}])
    text, _ = await collect(gw(state).adapter("m"))
    assert text == "recovered" and len(state.requests) == 2


async def test_non_transient_error_raises():
    state = MockState(script=[{"error": 400, "message": "bad request"}])
    with pytest.raises(ModelError) as e:
        await collect(gw(state).adapter("m"))
    assert "400" in str(e.value) and not e.value.transient


async def test_fallback_model():
    state = MockState(script=[{"error": 503}, {"error": 503}, {"text": "from backup"}])
    g = gw(state)
    got = []
    async for adapter, ev in g.stream_with_fallback("m", [ChatMessage("user", "x")], []):
        if isinstance(ev, TextDelta):
            got.append((adapter.model.id, ev.text))
    assert {m for m, _ in got} == {"backup"} and "".join(t for _, t in got) == "from backup"


def test_extract_text_tool_calls_variants():
    content = ('a <tool_call>{"name": "read_file", "arguments": {"path": "x",}}</tool_call> b '
               '```tool_call\n{"name": "read_file", "arguments": "{\\"path\\": \\"y\\"}"}\n``` '
               '<tool_call>{"name": "unknown", "arguments": {}}</tool_call>')
    rest, calls = extract_text_tool_calls(content, {"read_file"})
    assert [json.loads(c.arguments)["path"] for c in calls] == ["x", "y"]
    assert "unknown" in rest


async def test_capability_probe():
    state = MockState(script=[
        {"text": "pong"}, {"text": "1 2 3 4 5"},
        {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Paris"}}]},
        {"text": '{"ok": true}'}])
    report = await probe(gw(state).adapter("m"))
    by = {c.name: c.ok for c in report.checks}
    assert by == {"models_endpoint": True, "chat": True, "streaming": True, "tool_calling": True, "json_output": True}
    assert report.usable_for_agent


async def test_capability_probe_reports_missing_tool_support():
    state = MockState(script=[{"text": "pong"}, {"text": "1 2 3"}, {"text": "It is sunny."}, {"text": "nope"}])
    report = await probe(gw(state).adapter("m"))
    by = {c.name: c.ok for c in report.checks}
    assert by["tool_calling"] is False and by["json_output"] is False
    assert not report.usable_for_agent
