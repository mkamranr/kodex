"""Anthropic Messages API adapter (LLM-08): ``POST {base_url}/messages``.

Works with any server that speaks the Messages protocol (for example vLLM's Anthropic-compatible
endpoint or a private gateway). Translation rules:
- system messages are joined into the top-level ``system`` field
- tool results become ``tool_result`` blocks on a user turn; consecutive same-role turns are merged
  because the protocol requires user/assistant alternation
- streamed ``input_json_delta`` fragments are assembled into one ``ToolCallsReady`` batch
- prompt tokens include cache creation/read tokens so usage totals stay comparable
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from kodex.llm_gateway.base import HttpChatAdapter
from kodex.llm_gateway.text_tools import lenient_json
from kodex.llm_gateway.types import (
    ChatMessage,
    CompletionResult,
    ReasoningDelta,
    StreamDone,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallsReady,
    ToolSpec,
    Usage,
)
from kodex.shared.errors import ModelError

ANTHROPIC_VERSION = "2023-06-01"
JSON_INSTRUCTION = "Respond with a single valid JSON object and nothing else."
STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length",
                "pause_turn": "stop", "refusal": "refusal"}


class AnthropicMessagesAdapter(HttpChatAdapter):
    endpoint = "/messages"

    def _auth_headers(self, key: str) -> dict[str, str]:
        return {"x-api-key": key}

    def _headers(self) -> dict[str, str]:
        h = super()._headers()
        # Configured headers win (applied in super), so only fill the version if it is not set.
        if not any(k.lower() == "anthropic-version" for k in h):
            h["anthropic-version"] = ANTHROPIC_VERSION
        return h

    # -- request building ----------------------------------------------------
    def build_messages(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str | None, list[dict[str, Any]]]:
        systems: list[str] = []
        conv: list[dict[str, Any]] = []

        def add(role: str, block: dict[str, Any]) -> None:
            if conv and conv[-1]["role"] == role:
                conv[-1]["content"].append(block)
            else:
                conv.append({"role": role, "content": [block]})

        for m in self.textify(messages, tools):
            if m.role == "system":
                if m.content:
                    systems.append(m.content)
            elif m.role == "user":
                add("user", {"type": "text", "text": m.content or "(empty)"})
            elif m.role == "assistant":
                if m.content:
                    add("assistant", {"type": "text", "text": m.content})
                for t in m.tool_calls:
                    add("assistant", {"type": "tool_use", "id": t.id, "name": t.name, "input": _input(t.arguments)})
            elif m.role == "tool":
                add("user", {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content or "(no output)"})
        if not conv or conv[0]["role"] != "user":
            conv.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
        return ("\n\n".join(systems) or None), conv

    def build_body(self, messages: list[ChatMessage], tools: list[ToolSpec], *, stream: bool,
                   max_tokens: int | None = None, json_mode: bool = False) -> dict[str, Any]:
        system, conv = self.build_messages(messages, tools)
        if json_mode:
            system = f"{system}\n\n{JSON_INSTRUCTION}" if system else JSON_INSTRUCTION
        body: dict[str, Any] = {"model": self.model.model_name, "messages": conv, "stream": stream,
                                "max_tokens": max_tokens or self.model.max_output_tokens}
        if system:
            body["system"] = system
        if self.model.temperature is not None:
            body["temperature"] = self.model.temperature
        if self.model.top_p is not None:
            body["top_p"] = self.model.top_p
        native = self.native_tools(tools)
        if native:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in native]
            choice: dict[str, Any] = {"type": "auto"}
            if not self.model.capabilities.parallel_tool_calls:
                choice["disable_parallel_tool_use"] = True
            body["tool_choice"] = choice
        body.update(self.model.extra_body)
        return body

    # -- response parsing ----------------------------------------------------
    def _parse_completion(self, data: dict[str, Any], tools: list[ToolSpec]) -> CompletionResult:
        if data.get("type") == "error" or (data.get("error") and not data.get("content")):
            raise ModelError(f"Model server error: {_err_message(data.get('error'))}")
        text_parts: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content") or []:
            kind = block.get("type")
            if kind == "text":
                text_parts.append(block.get("text") or "")
            elif kind == "tool_use":
                calls.append(_call(block.get("id"), block.get("name", ""), json.dumps(block.get("input") or {})))
            elif kind == "thinking":
                reasoning.append(block.get("thinking") or "")
        text, calls = self.text_filter(tools).recover("".join(text_parts), calls)
        finish = "tool_calls" if calls else STOP_REASONS.get(data.get("stop_reason") or "", data.get("stop_reason"))
        return CompletionResult(text=text, tool_calls=calls, finish_reason=finish, usage=_usage(data.get("usage")),
                                reasoning="\n".join(r for r in reasoning if r))

    async def _stream_once(self, messages: list[ChatMessage], tools: list[ToolSpec],
                           max_tokens: int | None) -> AsyncIterator[StreamEvent]:
        body = self.build_body(messages, tools, stream=True, max_tokens=max_tokens)
        filt = self.text_filter(tools)
        blocks: dict[int, dict[str, Any]] = {}  # index -> tool_use accumulator
        usage: dict[str, Any] = {}
        stop: str | None = None
        model_name: str | None = None
        async for event, data in self._sse(body):
            if event == "__json__":
                result = self._parse_completion(data, tools)
                if result.reasoning:
                    yield ReasoningDelta(result.reasoning)
                if result.text:
                    yield TextDelta(result.text)
                if result.tool_calls:
                    yield ToolCallsReady(result.tool_calls)
                yield StreamDone(result.finish_reason, result.usage, data.get("model"))
                return
            kind = data.get("type") or event
            if kind == "message_start":
                msg = data.get("message") or {}
                model_name = msg.get("model", model_name)
                usage.update(msg.get("usage") or {})
            elif kind == "content_block_start":
                cb = data.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    blocks[data.get("index", len(blocks))] = {"id": cb.get("id"), "name": cb.get("name", ""),
                                                              "json": "", "input": cb.get("input")}
                elif cb.get("type") == "text" and cb.get("text"):
                    out = filt.feed(cb["text"])
                    if out:
                        yield TextDelta(out)
            elif kind == "content_block_delta":
                delta = data.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta":
                    out = filt.feed(delta.get("text") or "")
                    if out:
                        yield TextDelta(out)
                elif dtype == "input_json_delta":
                    blocks.setdefault(data.get("index", -1), {"id": None, "name": "", "json": "", "input": None})
                    blocks[data.get("index", -1)]["json"] += delta.get("partial_json") or ""
                elif dtype == "thinking_delta" and delta.get("thinking"):
                    yield ReasoningDelta(delta["thinking"])
            elif kind == "message_delta":
                stop = (data.get("delta") or {}).get("stop_reason") or stop
                usage.update({k: v for k, v in (data.get("usage") or {}).items() if v is not None})
            elif kind == "error":
                err = data.get("error") or {}
                raise ModelError(f"Model server error: {_err_message(err)}",
                                 transient=err.get("type") in ("overloaded_error", "rate_limit_error", "api_error"))
        calls = []
        for b in blocks.values():
            if not b.get("name"):
                continue
            args = b["json"] or (json.dumps(b["input"]) if b.get("input") else "{}")
            calls.append(_call(b.get("id"), b["name"], args))
        rest, calls = filt.finish(calls)
        if rest:
            yield TextDelta(rest)
        if calls:
            yield ToolCallsReady(calls)
        finish = "tool_calls" if calls else (STOP_REASONS.get(stop, stop) if stop else None)
        yield StreamDone(finish, _usage(usage), model_name)


def _input(arguments: str) -> dict[str, Any]:
    """Tool-use ``input`` must be an object; arguments are stored as the raw JSON text the model produced."""
    try:
        obj = lenient_json(arguments or "{}")
    except (json.JSONDecodeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _call(call_id: str | None, name: str, arguments: str) -> ToolCall:
    return ToolCall(id=call_id or f"toolu_{uuid.uuid4().hex[:12]}", name=name, arguments=arguments or "{}")


def _usage(u: dict[str, Any] | None) -> Usage | None:
    if not u:
        return None
    prompt = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    out = int(u.get("output_tokens") or 0)
    return Usage(prompt, out, prompt + out)


def _err_message(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or err)
    return str(err)
