"""Thinking control per model, streamed usage reporting, and version probes needing no approval."""

import pytest

from kodex.llm_gateway import openai_chat
from kodex.llm_gateway.types import ChatMessage, StreamDone
from kodex.security.commands import Risk, assess_command
from kodex.testing.mock_server import MockState
from tests.unit.test_gateway import TOOLS, collect, gw


@pytest.mark.parametrize("thinking,expect", [
    ("default", {}),
    ("off", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("low", {"reasoning_effort": "low"}),
    ("high", {"reasoning_effort": "high"}),
])
async def test_thinking_maps_to_request_fields(thinking, expect):
    state = MockState(script=[{"text": "ok"}])
    await collect(gw(state, thinking=thinking).adapter("m"))
    body = state.requests[0]
    for key in ("chat_template_kwargs", "reasoning_effort"):
        assert body.get(key) == expect.get(key)


async def test_extra_body_overrides_and_merges_with_thinking():
    state = MockState(script=[{"text": "ok"}])
    await collect(gw(state, thinking="off", extra_body={"chat_template_kwargs": {"foo": 1},
                                                        "reasoning_effort": "medium"}).adapter("m"))
    body = state.requests[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False, "foo": 1}
    assert body["reasoning_effort"] == "medium"


async def test_gateway_thinking_override_only_for_explicit_levels():
    for configured, sent in (("low", {"enable_thinking": False}), ("default", None)):
        state = MockState(script=[{"text": "ok"}])
        g = gw(state, thinking=configured)
        async for _ in g.stream_with_fallback("m", [ChatMessage("user", "hi")], TOOLS, thinking="off"):
            pass
        assert state.requests[0].get("chat_template_kwargs") == sent


async def test_stream_reports_usage_and_falls_back_when_stream_options_rejected():
    state = MockState(script=[{"text": "ok"}])
    events = [ev async for ev in gw(state).adapter("m").stream_chat([ChatMessage("user", "hi")], TOOLS)]
    assert state.requests[0]["stream_options"] == {"include_usage": True}
    done = [e for e in events if isinstance(e, StreamDone)][0]
    assert done.usage and done.usage.total_tokens == 15

    openai_chat._NO_STREAM_USAGE.clear()
    try:
        old = MockState(script=[{"text": "hello"}, {"text": "again"}], reject_stream_options=True)
        g = gw(old)
        text, _ = await collect(g.adapter("m"))
        assert text == "hello"
        assert "stream_options" in old.requests[0] and "stream_options" not in old.requests[1]
        await collect(g.adapter("m"))  # remembered: no rejected round trip the next time
        assert len(old.requests) == 3 and "stream_options" not in old.requests[2]
    finally:
        openai_chat._NO_STREAM_USAGE.clear()


def test_bare_yaml_off_is_accepted():
    import yaml

    from kodex.config.models import ModelConfig
    raw = yaml.safe_load("id: m\nmodel_name: m\nthinking: off\n")
    assert raw["thinking"] is False  # YAML 1.1
    assert ModelConfig.model_validate(raw).thinking == "off"


@pytest.mark.parametrize("cmd,risk", [
    ("python --version; pip --version", Risk.READ),
    ("node -v", Risk.READ),
    ("dotnet --version", Risk.READ),
    ("python -V", Risk.READ),
    ("rm -v", Risk.DESTRUCTIVE),
    ("sudo --version", Risk.PRIVILEGE),
])
def test_version_probes_are_read_only(cmd, risk):
    assert assess_command(cmd).risk == risk


def test_running_a_script_is_still_not_read_only():
    assert assess_command("python script.py").risk != Risk.READ
