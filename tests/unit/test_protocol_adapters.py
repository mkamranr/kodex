"""OpenAI Responses (LLM-07) and Anthropic Messages (LLM-08) adapters against the mock server."""

import json

import httpx
import pytest

from kodex.config.models import KodexConfig
from kodex.llm_gateway.anthropic_messages import AnthropicMessagesAdapter
from kodex.llm_gateway.capabilities import probe
from kodex.llm_gateway.gateway import ModelGateway
from kodex.llm_gateway.openai_responses import OpenAIResponsesAdapter
from kodex.llm_gateway.types import (ChatMessage, ReasoningDelta, StreamDone, TextDelta, ToolCall, ToolCallsReady,
                                     ToolSpec)
from kodex.shared.errors import ModelError
from kodex.testing.mock_server import MockState, create_app

TOOLS = [ToolSpec("read_file", "Read", {"type": "object", "properties": {"path": {"type": "string"}}})]
PROTOCOLS = ["openai-responses", "anthropic-messages"]
HISTORY = [ChatMessage("system", "sys prompt"), ChatMessage("user", "fix it"),
           ChatMessage("assistant", "Reading.", [ToolCall("c1", "read_file", '{"path": "a.py"}'),
                                                 ToolCall("c2", "read_file", '{"path": "b.py"}')]),
           ChatMessage("tool", "A", tool_call_id="c1", name="read_file"),
           ChatMessage("tool", "B", tool_call_id="c2", name="read_file"),
           ChatMessage("user", "and now?")]


def gw(state, protocol, api_key_env=None, **model):
    cfg = KodexConfig.model_validate({
        "default_model": "m",
        "providers": [{"id": "p", "protocol": protocol, "base_url": "http://x/v1", "max_retries": 1,
                       "api_key_env": api_key_env,
                       "models": [{"id": "m", "model_name": "mock-coder", **model}]}]})
    return ModelGateway(cfg, transport=httpx.ASGITransport(app=create_app(state)))


async def collect(adapter, messages=None, tools=TOOLS):
    text, reasoning, calls, done = "", "", [], None
    async for ev in adapter.stream_chat(messages or [ChatMessage("user", "hi")], tools):
        if isinstance(ev, TextDelta):
            text += ev.text
        elif isinstance(ev, ReasoningDelta):
            reasoning += ev.text
        elif isinstance(ev, ToolCallsReady):
            calls = ev.calls
        elif isinstance(ev, StreamDone):
            done = ev
    return text, reasoning, calls, done


def test_registry_selects_adapter_and_config_rejects_unknown():
    assert isinstance(gw(MockState(), "openai-responses").adapter("m"), OpenAIResponsesAdapter)
    assert isinstance(gw(MockState(), "anthropic-messages").adapter("m"), AnthropicMessagesAdapter)
    with pytest.raises(ValueError):  # pydantic ValidationError
        gw(MockState(), "made-up-protocol")


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_streaming_text_reasoning_tool_calls_and_usage(protocol):
    state = MockState(script=[{"text": "Looking now.", "reasoning": "think",
                               "tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}},
                                              {"name": "read_file", "arguments": {"path": "long/" + "x" * 40}}]}])
    text, reasoning, calls, done = await collect(gw(state, protocol).adapter("m"))
    assert text == "Looking now." and reasoning == "think"
    assert [json.loads(c.arguments)["path"] for c in calls] == ["a.py", "long/" + "x" * 40]
    assert all(c.id for c in calls) and len({c.id for c in calls}) == 2
    assert done.finish_reason == "tool_calls"
    assert done.usage.prompt_tokens == 10 and done.usage.completion_tokens == 5 and done.usage.total_tokens == 15
    body = state.requests[0]
    assert body["stream"] is True
    if protocol == "openai-responses":
        assert body["store"] is False and body["tools"][0] == {"type": "function", "name": "read_file",
                                                               "description": "Read",
                                                               "parameters": TOOLS[0].parameters}
    else:
        assert body["tools"][0]["input_schema"] == TOOLS[0].parameters and body["tool_choice"] == {"type": "auto"}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_non_streaming_path(protocol):
    state = MockState(script=[{"text": "Done.", "reasoning": "r",
                               "tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]}])
    text, reasoning, calls, done = await collect(gw(state, protocol, capabilities={"streaming": False}).adapter("m"))
    assert text == "Done." and reasoning == "r" and calls[0].name == "read_file"
    assert done.usage.total_tokens == 15 and state.requests[0]["stream"] is False


async def test_responses_history_mapping():
    state = MockState(script=[{"text": "ok"}])
    await collect(gw(state, "openai-responses").adapter("m"), HISTORY)
    body = state.requests[0]
    assert body["instructions"] == "sys prompt"
    assert body["input"] == [
        {"role": "user", "content": "fix it"},
        {"role": "assistant", "content": "Reading."},
        {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": '{"path": "a.py"}'},
        {"type": "function_call", "call_id": "c2", "name": "read_file", "arguments": '{"path": "b.py"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "A"},
        {"type": "function_call_output", "call_id": "c2", "output": "B"},
        {"role": "user", "content": "and now?"},
    ]


async def test_anthropic_history_mapping_merges_turns_and_alternates():
    state = MockState(script=[{"text": "ok"}])
    await collect(gw(state, "anthropic-messages").adapter("m"), HISTORY)
    body = state.requests[0]
    assert body["system"] == "sys prompt"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]  # strictly alternating
    assistant = body["messages"][1]["content"]
    assert assistant[0] == {"type": "text", "text": "Reading."}
    assert assistant[1] == {"type": "tool_use", "id": "c1", "name": "read_file", "input": {"path": "a.py"}}
    results = body["messages"][2]["content"]
    assert [b["type"] for b in results] == ["tool_result", "tool_result", "text"]  # results first, then the user text
    assert results[0]["tool_use_id"] == "c1" and results[2]["text"] == "and now?"


async def test_anthropic_first_message_must_be_user_and_bad_arguments_degrade():
    state = MockState(script=[{"text": "ok"}])
    msgs = [ChatMessage("assistant", None, [ToolCall("c1", "read_file", "{not json")]),
            ChatMessage("tool", "x", tool_call_id="c1", name="read_file")]
    await collect(gw(state, "anthropic-messages").adapter("m"), msgs)
    conv = state.requests[0]["messages"]
    assert conv[0]["role"] == "user" and conv[1]["content"][0]["input"] == {}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_length_finish_reason(protocol):
    state = MockState(script=[{"text": "partial", "finish_reason": "length"}])
    *_, done = await collect(gw(state, protocol).adapter("m"))
    assert done.finish_reason == "length"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_text_tool_call_recovery_in_auto_mode(protocol):
    state = MockState(script=[{"text": 'Let me read it.\n<tool_call>\n{"name": "read_file", "arguments": '
                                       '{"path": "b.py"}}\n</tool_call>'}])
    text, _, calls, _ = await collect(gw(state, protocol).adapter("m"))
    assert "<tool_call" not in text and text.strip() == "Let me read it."
    assert calls and calls[0].name == "read_file"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_text_mode_sends_no_tools_and_renders_history(protocol):
    state = MockState(script=[{"text": "ok"}])
    await collect(gw(state, protocol, tool_call_mode="text").adapter("m"), HISTORY)
    body = state.requests[0]
    assert "tools" not in body
    system = body.get("instructions") or body.get("system")
    assert "<tool_call>" in system  # the text protocol is in the system prompt
    dumped = json.dumps(body)
    assert "function_call" not in dumped and "tool_use" not in dumped and "[tool result: read_file (c1)]" in dumped


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_transient_error_is_retried(protocol):
    code = 529 if protocol == "anthropic-messages" else 503
    state = MockState(script=[{"error": code}, {"text": "recovered"}])
    text, *_ = await collect(gw(state, protocol).adapter("m"))
    assert text == "recovered" and len(state.requests) == 2


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_non_transient_error_is_raised(protocol):
    state = MockState(script=[{"error": 400, "message": "bad request"}])
    with pytest.raises(ModelError) as e:
        await collect(gw(state, protocol).adapter("m"))
    assert "400" in str(e.value) and not e.value.transient


def test_auth_headers(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "secret-key-123")
    h = gw(MockState(), "anthropic-messages", api_key_env="TEST_KEY").adapter("m")._headers()
    assert h["x-api-key"] == "secret-key-123" and "Authorization" not in h and h["anthropic-version"]
    r = gw(MockState(), "openai-responses", api_key_env="TEST_KEY").adapter("m")
    assert r._headers()["Authorization"] == "Bearer secret-key-123"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_capability_probe(protocol):
    state = MockState(script=[{"text": "pong"}, {"text": "1 2 3 4 5"},
                              {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Paris"}}]},
                              {"text": '{"ok": true}'}])
    report = await probe(gw(state, protocol).adapter("m"))
    by = {c.name: c.ok for c in report.checks}
    assert by["models_endpoint"] and by["chat"] and by["streaming"] and by["tool_calling"] and by["json_output"]
    assert report.usable_for_agent
