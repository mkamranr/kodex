"""Shared plumbing for HTTP chat adapters: auth headers, TLS, retries, SSE parsing, text tool calls.

Protocol adapters subclass ``HttpChatAdapter`` and implement:
- ``endpoint``: path under ``base_url`` (e.g. ``/chat/completions``)
- ``build_body(messages, tools, *, stream, max_tokens, json_mode)``
- ``_stream_once(messages, tools, max_tokens)`` yielding ``StreamEvent``s
- ``_parse_completion(data, tools)`` returning a ``CompletionResult``
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from kodex.config.loader import expand_env_refs, provider_api_key
from kodex.config.models import ModelConfig, ProviderConfig, ToolCallMode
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
)
from kodex.shared.errors import ModelError

TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}  # 529: Anthropic "overloaded"


class HttpChatAdapter:
    endpoint = "/chat/completions"

    def __init__(self, provider: ProviderConfig, model: ModelConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self.provider = provider
        self.model = model
        self._transport = transport

    # -- configuration -------------------------------------------------------
    @property
    def tool_mode(self) -> ToolCallMode:
        if not self.model.capabilities.tools:
            return ToolCallMode.TEXT
        return self.model.tool_call_mode

    @property
    def url(self) -> str:
        return f"{self.provider.base_url}{self.endpoint}"

    def _auth_headers(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"}

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        key = provider_api_key(self.provider.api_key_env)
        if key:
            h.update(self._auth_headers(key))
        for k, v in self.provider.headers.items():
            h[k] = expand_env_refs(v)
        return h

    def _client(self) -> httpx.AsyncClient:
        verify: bool | str = self.provider.verify_tls
        if self.provider.verify_tls and self.provider.ca_bundle:
            verify = self.provider.ca_bundle
        timeout = httpx.Timeout(self.provider.timeout_seconds, connect=self.provider.connect_timeout_seconds)
        return httpx.AsyncClient(timeout=timeout, verify=verify, transport=self._transport,
                                 trust_env=False)  # never route private endpoints via ambient proxies

    # -- protocol hooks --------------------------------------------------------
    def build_body(self, messages: list[ChatMessage], tools: list[ToolSpec], *, stream: bool,
                   max_tokens: int | None = None, json_mode: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    def _stream_once(self, messages: list[ChatMessage], tools: list[ToolSpec],
                     max_tokens: int | None) -> AsyncIterator[StreamEvent]:
        raise NotImplementedError

    def _parse_completion(self, data: dict[str, Any], tools: list[ToolSpec]) -> CompletionResult:
        raise NotImplementedError

    # -- execution -----------------------------------------------------------
    async def stream_chat(self, messages: list[ChatMessage], tools: list[ToolSpec], *,
                          max_tokens: int | None = None) -> AsyncIterator[StreamEvent]:
        """Yield TextDelta/ReasoningDelta as they arrive, then ToolCallsReady (if any) and StreamDone."""
        use_stream = self.model.capabilities.streaming
        attempt = 0
        while True:
            yielded = False
            try:
                if use_stream:
                    async for ev in self._stream_once(messages, tools, max_tokens):
                        yielded = True
                        yield ev
                else:
                    result = await self.complete(messages, tools, max_tokens=max_tokens, _retry=False)
                    yielded = True
                    if result.reasoning:
                        yield ReasoningDelta(result.reasoning)
                    if result.text:
                        yield TextDelta(result.text)
                    if result.tool_calls:
                        yield ToolCallsReady(result.tool_calls)
                    yield StreamDone(result.finish_reason, result.usage)
                return
            except ModelError as e:
                # Only retry if nothing reached the caller; otherwise the transcript would duplicate.
                if e.transient and not yielded and attempt < self.provider.max_retries:
                    attempt += 1
                    await asyncio.sleep(min(2 ** attempt, 10) * 0.5)
                    continue
                raise

    async def complete(self, messages: list[ChatMessage], tools: list[ToolSpec], *, max_tokens: int | None = None,
                       json_mode: bool = False, _retry: bool = True) -> CompletionResult:
        body = self.build_body(messages, tools, stream=False, max_tokens=max_tokens, json_mode=json_mode)
        url = self.url
        attempt = 0
        while True:
            try:
                async with self._client() as client:
                    resp = await client.post(url, json=body, headers=self._headers())
                if resp.status_code >= 400:
                    raise ModelError(f"HTTP {resp.status_code} from {url}: {resp.text[:800]}",
                                     transient=resp.status_code in TRANSIENT_STATUS, status=resp.status_code)
                try:
                    data = resp.json()
                except ValueError as e:
                    raise ModelError(f"Invalid JSON from {url}: {resp.text[:200]}") from e
                return self._parse_completion(data, tools)
            except httpx.TimeoutException as e:
                err = ModelError(f"Timed out talking to {url}", transient=True)
                err.__cause__ = e
            except httpx.TransportError as e:
                err = ModelError(f"Cannot reach model endpoint {url}: {e}", transient=True)
                err.__cause__ = e
            except ModelError as e:
                err = e
            if _retry and err.transient and attempt < self.provider.max_retries:
                attempt += 1
                await asyncio.sleep(min(2 ** attempt, 10) * 0.5)
                continue
            raise err

    async def _sse(self, body: dict[str, Any]) -> AsyncIterator[tuple[str | None, dict[str, Any]]]:
        """POST ``body`` and yield ``(event_name, json_data)`` per SSE message.

        If the server ignores ``stream: true`` and answers with JSON, yields ``("__json__", data)`` once.
        """
        url = self.url
        async with self._client() as client:
            try:
                async with client.stream("POST", url, json=body, headers=self._headers()) as resp:
                    if resp.status_code >= 400:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:800]
                        raise ModelError(f"HTTP {resp.status_code} from {url}: {detail}",
                                         transient=resp.status_code in TRANSIENT_STATUS, status=resp.status_code)
                    ctype = resp.headers.get("content-type", "")
                    if "text/event-stream" not in ctype and "application/json" in ctype:
                        yield "__json__", json.loads(await resp.aread())
                        return
                    event: str | None = None
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line:
                            event = None
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            return
                        try:
                            data = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        yield event or data.get("type"), data
            except httpx.TimeoutException as e:
                raise ModelError(f"Timed out talking to {url}: {e.__class__.__name__}", transient=True) from e
            except httpx.TransportError as e:
                raise ModelError(f"Cannot reach model endpoint {url}: {e}", transient=True) from e

    async def list_models(self) -> list[str]:
        url = f"{self.provider.base_url}/models"
        try:
            async with self._client() as client:
                resp = await client.get(url, headers=self._headers())
        except httpx.HTTPError as e:
            raise ModelError(f"Cannot reach {url}: {e}", transient=True) from e
        if resp.status_code >= 400:
            raise ModelError(f"HTTP {resp.status_code} from {url}: {resp.text[:300]}", status=resp.status_code)
        return [m.get("id", "?") for m in (resp.json().get("data") or [])]

    # -- text tool-call protocol (for adapters other than chat completions) ----
    def textify(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> list[ChatMessage]:
        """In text mode, rewrite tool traffic as plain text and put the tool protocol in the system prompt."""
        if self.tool_mode != ToolCallMode.TEXT:
            return messages
        out: list[ChatMessage] = []
        for m in messages:
            if m.role == "assistant" and m.tool_calls:
                blocks = "\n".join(
                    f'<tool_call>\n{{"name": {json.dumps(t.name)}, "arguments": {t.arguments or "{}"}}}\n</tool_call>'
                    for t in m.tool_calls)
                out.append(ChatMessage("assistant", ((m.content or "") + "\n" + blocks).strip()))
            elif m.role == "tool":
                out.append(ChatMessage("user", f"[tool result: {m.name} ({m.tool_call_id})]\n{m.content}"))
            else:
                out.append(m)
        if tools:
            protocol = render_text_protocol(tools)
            if out and out[0].role == "system":
                out[0] = ChatMessage("system", (out[0].content or "") + "\n\n" + protocol)
            else:
                out.insert(0, ChatMessage("system", protocol))
        return out

    def native_tools(self, tools: list[ToolSpec]) -> list[ToolSpec]:
        return tools if self.tool_mode != ToolCallMode.TEXT else []

    def text_filter(self, tools: list[ToolSpec]) -> "TextToolFilter":
        return TextToolFilter({t.name for t in tools},
                              active=bool(tools) and self.tool_mode in (ToolCallMode.TEXT, ToolCallMode.AUTO))


_MARKERS = ("<tool_call", "```tool_call", "<|tool_call")


def safe_emit_upto(text: str) -> int:
    """Index up to which streamed text can be shown without leaking a (partial) tool-call marker."""
    idx = min((i for i in (text.find(m) for m in _MARKERS) if i >= 0), default=-1)
    if idx >= 0:
        return idx
    # Hold back a tail that could be the beginning of a marker split across chunks.
    for k in range(min(len(text), max(len(m) for m in _MARKERS)), 0, -1):
        tail = text[-k:]
        if any(m.startswith(tail) for m in _MARKERS):
            return len(text) - k
    return len(text)


class TextToolFilter:
    """Streams text while holding back anything that may be a text-encoded tool call (auto/text modes)."""

    def __init__(self, known: set[str], *, active: bool):
        self.known, self.active = known, active
        self.parts: list[str] = []
        self.emitted = 0

    def feed(self, text: str) -> str:
        self.parts.append(text)
        if not self.active:
            return text
        full = "".join(self.parts)
        safe = safe_emit_upto(full)
        if safe > self.emitted:
            out, self.emitted = full[self.emitted:safe], safe
            return out
        return ""

    def finish(self, native_calls: list[ToolCall]) -> tuple[str, list[ToolCall]]:
        """Remaining text to show, and the tool calls (native, or recovered from text if there were none)."""
        if not self.active:
            return "", native_calls
        rest = "".join(self.parts)[self.emitted:]
        calls = native_calls
        if not calls:
            rest, calls = extract_text_tool_calls(rest, self.known)
        return (rest if rest.strip() else ""), calls

    def recover(self, text: str, native_calls: list[ToolCall]) -> tuple[str, list[ToolCall]]:
        """Non-streaming variant of ``finish``."""
        if not self.active or native_calls:
            return text, native_calls
        return extract_text_tool_calls(text, self.known)
