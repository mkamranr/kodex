"""OpenAI-compatible /v1/chat/completions adapter (vLLM, Ollama, LM Studio, llama.cpp, ...).

Normalizes known differences between servers:
- tool-call deltas with or without ``index``/``id``; arguments as string or object
- reasoning in ``reasoning_content`` or ``reasoning``
- servers that reject the ``system`` role
- models that emit tool calls as text (see text_tools)
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from kodex.config.models import ToolCallMode
from kodex.llm_gateway.base import TRANSIENT_STATUS, HttpChatAdapter, safe_emit_upto
from kodex.llm_gateway.text_tools import extract_text_tool_calls, render_text_protocol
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

__all__ = ["OpenAIChatAdapter", "TRANSIENT_STATUS"]


class OpenAIChatAdapter(HttpChatAdapter):
    endpoint = "/chat/completions"

    # -- request building ----------------------------------------------------
    def build_messages(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> list[dict[str, Any]]:
        text_mode = self.tool_mode == ToolCallMode.TEXT
        out: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "assistant":
                if text_mode and m.tool_calls:
                    blocks = "\n".join(
                        f'<tool_call>\n{{"name": {json.dumps(t.name)}, "arguments": {t.arguments or "{}"}}}\n</tool_call>'
                        for t in m.tool_calls)
                    out.append({"role": "assistant", "content": ((m.content or "") + "\n" + blocks).strip()})
                elif m.tool_calls:
                    out.append({
                        "role": "assistant",
                        "content": m.content or None,
                        "tool_calls": [
                            {"id": t.id, "type": "function", "function": {"name": t.name, "arguments": t.arguments or "{}"}}
                            for t in m.tool_calls
                        ],
                    })
                else:
                    out.append({"role": "assistant", "content": m.content or ""})
            elif m.role == "tool":
                if text_mode:
                    out.append({"role": "user", "content": f"[tool result: {m.name} ({m.tool_call_id})]\n{m.content}"})
                else:
                    out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or ""})
            else:
                out.append({"role": m.role, "content": m.content or ""})

        if text_mode and tools:
            protocol = render_text_protocol(tools)
            if out and out[0]["role"] == "system":
                out[0] = {"role": "system", "content": out[0]["content"] + "\n\n" + protocol}
            else:
                out.insert(0, {"role": "system", "content": protocol})

        if not self.model.capabilities.system_role:
            systems = [m["content"] for m in out if m["role"] == "system"]
            out = [m for m in out if m["role"] != "system"]
            if systems:
                prefix = "\n\n".join(systems)
                if out and out[0]["role"] == "user":
                    out[0] = {"role": "user", "content": f"{prefix}\n\n{out[0]['content']}"}
                else:
                    out.insert(0, {"role": "user", "content": prefix})
        return _merge_consecutive(out) if text_mode or not self.model.capabilities.system_role else out

    def build_body(self, messages: list[ChatMessage], tools: list[ToolSpec], *, stream: bool,
                   max_tokens: int | None = None, json_mode: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model.model_name,
            "messages": self.build_messages(messages, tools),
            "stream": stream,
            "max_tokens": max_tokens or self.model.max_output_tokens,
        }
        if self.model.temperature is not None:
            body["temperature"] = self.model.temperature
        if self.model.top_p is not None:
            body["top_p"] = self.model.top_p
        if tools and self.tool_mode != ToolCallMode.TEXT:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.parameters}} for t in tools]
            body["tool_choice"] = "auto"
            if not self.model.capabilities.parallel_tool_calls:
                body["parallel_tool_calls"] = False
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if stream and self._stream_usage:
            body["stream_options"] = {"include_usage": True}
        thinking = self.model.thinking
        if thinking == "off":
            body["chat_template_kwargs"] = {"enable_thinking": False}
        elif thinking != "default":
            body["reasoning_effort"] = thinking
        for k, v in self.model.extra_body.items():
            if isinstance(v, dict) and isinstance(body.get(k), dict):
                body[k] = {**body[k], **v}
            else:
                body[k] = v
        return body

    @property
    def _stream_usage(self) -> bool:
        return self.provider.base_url not in _NO_STREAM_USAGE

    async def _stream_once(self, messages, tools, max_tokens) -> AsyncIterator[StreamEvent]:
        try:
            async for ev in self._stream_attempt(messages, tools, max_tokens):
                yield ev
        except _StreamOptionsRejected:
            # Older servers reject stream_options; remember that and stream without usage reporting.
            _NO_STREAM_USAGE.add(self.provider.base_url)
            async for ev in self._stream_attempt(messages, tools, max_tokens):
                yield ev

    async def _stream_attempt(self, messages, tools, max_tokens) -> AsyncIterator[StreamEvent]:
        body = self.build_body(messages, tools, stream=True, max_tokens=max_tokens)
        url = f"{self.provider.base_url}/chat/completions"
        calls: dict[Any, dict[str, Any]] = {}
        order: list[Any] = []
        text_parts: list[str] = []
        finish: str | None = None
        usage: Usage | None = None
        model_name: str | None = None
        auto_text = self.tool_mode in (ToolCallMode.TEXT, ToolCallMode.AUTO)
        known = {t.name for t in tools}
        # In text/auto mode, hold back text that is (or may become) a tool-call block.
        emitted = 0
        async with self._client() as client:
            try:
                async with client.stream("POST", url, json=body, headers=self._headers()) as resp:
                    if resp.status_code >= 400:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:800]
                        if resp.status_code in (400, 422) and "stream_options" in detail and "stream_options" in body:
                            raise _StreamOptionsRejected()
                        raise ModelError(f"HTTP {resp.status_code} from {url}: {detail}",
                                         transient=resp.status_code in TRANSIENT_STATUS, status=resp.status_code)
                    ctype = resp.headers.get("content-type", "")
                    if "text/event-stream" not in ctype and "application/json" in ctype:
                        # Server ignored stream=true.
                        data = json.loads(await resp.aread())
                        result = self._parse_completion(data, tools)
                        if result.text:
                            yield TextDelta(result.text)
                        if result.tool_calls:
                            yield ToolCallsReady(result.tool_calls)
                        yield StreamDone(result.finish_reason, result.usage, data.get("model"))
                        return
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if "error" in chunk and not chunk.get("choices"):
                            err = chunk["error"]
                            raise ModelError(f"Model server error: {err.get('message', err) if isinstance(err, dict) else err}")
                        model_name = chunk.get("model", model_name)
                        if chunk.get("usage"):
                            usage = _usage(chunk["usage"])
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or choice.get("message") or {}
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if reasoning:
                                yield ReasoningDelta(reasoning)
                            content = delta.get("content")
                            if content:
                                text_parts.append(content)
                                if auto_text:
                                    full = "".join(text_parts)
                                    safe = safe_emit_upto(full)
                                    if safe > emitted:
                                        yield TextDelta(full[emitted:safe])
                                        emitted = safe
                                else:
                                    yield TextDelta(content)
                            for i, tc in enumerate(delta.get("tool_calls") or []):
                                key = tc.get("index", tc.get("id") or i)
                                if key not in calls:
                                    calls[key] = {"id": tc.get("id"), "name": "", "arguments": ""}
                                    order.append(key)
                                slot = calls[key]
                                if tc.get("id"):
                                    slot["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] = fn["name"] if not slot["name"] else slot["name"]
                                args = fn.get("arguments")
                                if isinstance(args, dict):
                                    slot["arguments"] = json.dumps(args)
                                elif args:
                                    slot["arguments"] += args
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
            except httpx.TimeoutException as e:
                raise ModelError(f"Timed out talking to {url}: {e.__class__.__name__}", transient=True) from e
            except httpx.TransportError as e:
                raise ModelError(f"Cannot reach model endpoint {url}: {e}", transient=True) from e

        tool_calls = [ToolCall(id=calls[k]["id"] or f"call_{uuid.uuid4().hex[:12]}", name=calls[k]["name"],
                               arguments=calls[k]["arguments"] or "{}") for k in order if calls[k]["name"]]
        if auto_text:
            full = "".join(text_parts)
            rest = full[emitted:]
            if not tool_calls:
                rest, tool_calls = extract_text_tool_calls(rest, known)
            if rest.strip():
                yield TextDelta(rest)
        if tool_calls:
            yield ToolCallsReady(tool_calls)
        yield StreamDone(finish, usage, model_name)

    def _parse_completion(self, data: dict[str, Any], tools: list[ToolSpec]) -> CompletionResult:
        choices = data.get("choices") or []
        if not choices:
            raise ModelError(f"Model response has no choices: {str(data)[:300]}")
        msg = choices[0].get("message") or {}
        text = msg.get("content") or ""
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments", "{}")
            if isinstance(args, dict):
                args = json.dumps(args)
            calls.append(ToolCall(id=tc.get("id") or f"call_{uuid.uuid4().hex[:12]}", name=fn.get("name", ""),
                                  arguments=args or "{}"))
        if not calls and self.tool_mode in (ToolCallMode.TEXT, ToolCallMode.AUTO) and tools:
            text, calls = extract_text_tool_calls(text, {t.name for t in tools})
        return CompletionResult(text=text, tool_calls=calls, finish_reason=choices[0].get("finish_reason"),
                                usage=_usage(data.get("usage")) if data.get("usage") else None,
                                reasoning=msg.get("reasoning_content") or msg.get("reasoning") or "")


# Base URLs of servers that rejected ``stream_options`` (process-wide; adapters are created per request).
_NO_STREAM_USAGE: set[str] = set()


class _StreamOptionsRejected(Exception):
    pass


def _usage(u: dict[str, Any] | None) -> Usage | None:
    if not u:
        return None
    return Usage(u.get("prompt_tokens"), u.get("completion_tokens"), u.get("total_tokens"))


def _merge_consecutive(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Some chat templates require strictly alternating roles."""
    out: list[dict[str, Any]] = []
    for m in msgs:
        if out and out[-1]["role"] == m["role"] and m["role"] in ("user", "system") and "tool_calls" not in m:
            out[-1] = {**out[-1], "content": f"{out[-1]['content']}\n\n{m['content']}"}
        else:
            out.append(dict(m))
    return out
