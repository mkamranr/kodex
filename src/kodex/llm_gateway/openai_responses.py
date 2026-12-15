"""OpenAI Responses API adapter (LLM-07): ``POST {base_url}/responses``.

Used by servers that expose the Responses API (OpenAI-compatible gateways, recent vLLM).
Requests are stateless: ``store`` is always false and the full history is sent each turn,
so nothing is kept server-side and sessions stay local.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from kodex.llm_gateway.base import HttpChatAdapter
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


class OpenAIResponsesAdapter(HttpChatAdapter):
    endpoint = "/responses"

    # -- request building ----------------------------------------------------
    def build_input(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str | None, list[dict[str, Any]]]:
        systems: list[str] = []
        items: list[dict[str, Any]] = []
        for m in self.textify(messages, tools):
            if m.role == "system":
                systems.append(m.content or "")
            elif m.role == "user":
                items.append({"role": "user", "content": m.content or ""})
            elif m.role == "assistant":
                if m.content:
                    items.append({"role": "assistant", "content": m.content})
                for t in m.tool_calls:
                    items.append({"type": "function_call", "call_id": t.id, "name": t.name,
                                  "arguments": t.arguments or "{}"})
            elif m.role == "tool":
                items.append({"type": "function_call_output", "call_id": m.tool_call_id, "output": m.content or ""})
        return ("\n\n".join(s for s in systems if s) or None), items

    def build_body(self, messages: list[ChatMessage], tools: list[ToolSpec], *, stream: bool,
                   max_tokens: int | None = None, json_mode: bool = False) -> dict[str, Any]:
        instructions, items = self.build_input(messages, tools)
        body: dict[str, Any] = {"model": self.model.model_name, "input": items, "stream": stream, "store": False,
                                "max_output_tokens": max_tokens or self.model.max_output_tokens}
        if instructions:
            body["instructions"] = instructions
        if self.model.temperature is not None:
            body["temperature"] = self.model.temperature
        if self.model.top_p is not None:
            body["top_p"] = self.model.top_p
        native = self.native_tools(tools)
        if native:
            body["tools"] = [{"type": "function", "name": t.name, "description": t.description,
                              "parameters": t.parameters} for t in native]
            body["tool_choice"] = "auto"
            if not self.model.capabilities.parallel_tool_calls:
                body["parallel_tool_calls"] = False
        if json_mode:
            body["text"] = {"format": {"type": "json_object"}}
        if self.model.thinking != "default":
            body["reasoning"] = {"effort": "minimal" if self.model.thinking == "off" else self.model.thinking}
        body.update(self.model.extra_body)
        return body

    # -- response parsing ----------------------------------------------------
    def _parse_completion(self, data: dict[str, Any], tools: list[ToolSpec]) -> CompletionResult:
        if data.get("error"):
            raise ModelError(f"Model server error: {_err_message(data['error'])}")
        if data.get("status") == "failed":
            raise ModelError(f"Response failed: {_err_message(data.get('error') or data.get('incomplete_details'))}")
        text_parts: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCall] = []
        for item in data.get("output") or []:
            kind = item.get("type")
            if kind == "message":
                for part in item.get("content") or []:
                    if part.get("type") in ("output_text", "refusal"):
                        text_parts.append(part.get("text") or part.get("refusal") or "")
            elif kind == "function_call":
                calls.append(_call(item.get("call_id") or item.get("id"), item.get("name", ""), item.get("arguments")))
            elif kind == "reasoning":
                for part in (item.get("summary") or []) + (item.get("content") or []):
                    if part.get("text"):
                        reasoning.append(part["text"])
        if not data.get("output") and isinstance(data.get("output_text"), str):
            text_parts.append(data["output_text"])
        text, calls = self.text_filter(tools).recover("".join(text_parts), calls)
        return CompletionResult(text=text, tool_calls=calls, finish_reason=_finish(data, calls),
                                usage=_usage(data.get("usage")), reasoning="\n".join(reasoning))

    async def _stream_once(self, messages: list[ChatMessage], tools: list[ToolSpec],
                           max_tokens: int | None) -> AsyncIterator[StreamEvent]:
        body = self.build_body(messages, tools, stream=True, max_tokens=max_tokens)
        filt = self.text_filter(tools)
        slots: dict[Any, dict[str, Any]] = {}  # output_index -> {"id", "item_id", "name", "arguments"}
        final: dict[str, Any] = {}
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
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                out = filt.feed(data.get("delta") or "")
                if out:
                    yield TextDelta(out)
            elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                if data.get("delta"):
                    yield ReasoningDelta(data["delta"])
            elif kind in ("response.output_item.added", "response.output_item.done"):
                item = data.get("item") or {}
                if item.get("type") == "function_call":
                    slot = slots.setdefault(data.get("output_index", item.get("id")), {"arguments": ""})
                    slot["id"] = item.get("call_id") or slot.get("id") or item.get("id")
                    slot["item_id"] = item.get("id")
                    slot["name"] = item.get("name") or slot.get("name", "")
                    if item.get("arguments"):  # authoritative full arguments
                        slot["arguments"] = item["arguments"]
            elif kind == "response.function_call_arguments.delta":
                slot = _slot_for(slots, data)
                slot["arguments"] = slot.get("arguments", "") + (data.get("delta") or "")
            elif kind == "response.function_call_arguments.done":
                _slot_for(slots, data)["arguments"] = data.get("arguments") or ""
            elif kind == "response.created":
                model_name = (data.get("response") or {}).get("model", model_name)
            elif kind in ("response.completed", "response.incomplete"):
                final = data.get("response") or {}
                model_name = final.get("model", model_name)
            elif kind == "response.failed":
                resp = data.get("response") or {}
                raise ModelError(f"Response failed: {_err_message(resp.get('error'))}")
            elif kind == "error":
                raise ModelError(f"Model server error: {_err_message(data.get('error') or data)}",
                                 transient=str(data.get("code", "")).startswith(("rate_limit", "server_error")))
        calls = [_call(s.get("id"), s.get("name", ""), s.get("arguments")) for s in slots.values() if s.get("name")]
        rest, calls = filt.finish(calls)
        if rest:
            yield TextDelta(rest)
        if calls:
            yield ToolCallsReady(calls)
        yield StreamDone(_finish(final, calls), _usage(final.get("usage")), model_name)


def _slot_for(slots: dict[Any, dict[str, Any]], data: dict[str, Any]) -> dict[str, Any]:
    idx = data.get("output_index")
    if idx in slots:
        return slots[idx]
    for s in slots.values():
        if data.get("item_id") and s.get("item_id") == data.get("item_id"):
            return s
    return slots.setdefault(idx if idx is not None else data.get("item_id"), {"arguments": ""})


def _call(call_id: str | None, name: str, arguments: Any) -> ToolCall:
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments)
    return ToolCall(id=call_id or f"call_{uuid.uuid4().hex[:12]}", name=name, arguments=arguments or "{}")


def _finish(data: dict[str, Any], calls: list[ToolCall]) -> str | None:
    if calls:
        return "tool_calls"
    if data.get("status") == "incomplete":
        reason = (data.get("incomplete_details") or {}).get("reason")
        return "length" if reason == "max_output_tokens" else (reason or "incomplete")
    return "stop" if data else None


def _usage(u: dict[str, Any] | None) -> Usage | None:
    if not u:
        return None
    return Usage(u.get("input_tokens"), u.get("output_tokens"), u.get("total_tokens"))


def _err_message(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or err.get("reason") or err)
    return str(err)
