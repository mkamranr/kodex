"""Deterministic mock model server for tests, demos and air-gapped evaluation.

Serves the same script over OpenAI Chat Completions (``/v1/chat/completions``), the OpenAI Responses API
(``/v1/responses``) and Anthropic Messages (``/v1/messages``), streaming and non-streaming.

Responses come from a script: a list of steps, each consumed by one
/chat/completions request::

    [{"text": "Let me look.", "tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]},
     {"text": "Done."}]

A step may also set ``"raw_text_tool_calls": true`` to emit the calls as
``<tool_call>`` text (simulating a server without a tool parser), ``"error": 503``
to fail the request, or ``"delay": 2.0`` to sleep before answering.

Parallel agents make the request order nondeterministic, so a step may set ``"when": "text"``: it is then only
used for a request whose system prompt or first user message contains that text (e.g. ``"[task:api]"`` for a
delegated agent, ``"# Team mode"`` for the lead). Steps without ``when`` are served in order to any request.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


@dataclass
class MockState:
    script: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    model_ids: list[str] = field(default_factory=lambda: ["mock-coder"])
    default: dict[str, Any] = field(default_factory=lambda: {"text": "(mock script exhausted)"})
    chunk_size: int = 7
    embedding_requests: list[dict[str, Any]] = field(default_factory=list)
    embedding_dims: int = 64
    embedding_error: int = 0  # non-zero: /v1/embeddings fails with this HTTP status
    reject_stream_options: bool = False  # emulate servers that reject stream_options with HTTP 400


def mock_embedding(text: str, dims: int = 64) -> list[float]:
    """Deterministic bag-of-words vector: texts sharing words point the same way (enough to test ranking)."""
    import hashlib
    import re
    vec = [0.0] * dims
    for word in re.findall(r"[a-z]{3,}", text.lower()):
        h = int(hashlib.md5(word.encode()).hexdigest(), 16)
        vec[h % dims] += 1.0
    return vec


def _text(content: Any) -> str:
    """Plain text of a message ``content`` that may be a string or a list of content blocks."""
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return content or ""


def _haystack(body: dict[str, Any]) -> str:
    """System prompt + first user message, for any of the three protocols."""
    if "input" in body:  # Responses API
        items = body.get("input") or []
        system = body.get("instructions") or ""
    else:  # chat completions / Anthropic messages
        items = body.get("messages") or []
        system = _text(body.get("system")) or next(
            (_text(m.get("content")) for m in items if m.get("role") == "system"), "")
    first_user = next((_text(m.get("content")) for m in items if m.get("role") == "user"), "")
    return f"{system}\n{first_user}"


def _calls(step: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": c.get("id") or f"call_{uuid.uuid4().hex[:8]}", "name": c["name"],
             "arguments": c["arguments"] if isinstance(c["arguments"], str) else json.dumps(c["arguments"])}
            for c in step.get("tool_calls", [])]


def _next_step(state: MockState, body: dict[str, Any]) -> dict[str, Any]:
    hay = _haystack(body)
    for i, step in enumerate(state.script):
        when = step.get("when")
        if when is None or when in hay:
            return state.script.pop(i)
    return dict(state.default)


def create_app(state: MockState | None = None) -> FastAPI:
    state = state or MockState()
    app = FastAPI(title="Kodex mock OpenAI server")
    app.state.mock = state

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in state.model_ids]}

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Any:
        body = await request.json()
        inputs = body.get("input")
        inputs = [inputs] if isinstance(inputs, str) else list(inputs or [])
        state.embedding_requests.append({"model": body.get("model"), "count": len(inputs), "input": inputs})
        if state.embedding_error:
            return JSONResponse({"error": {"message": "embeddings unavailable"}}, status_code=state.embedding_error)
        return {"object": "list", "model": body.get("model"),
                "data": [{"object": "embedding", "index": i, "embedding": mock_embedding(t, state.embedding_dims)}
                         for i, t in enumerate(inputs)],
                "usage": {"prompt_tokens": sum(len(t.split()) for t in inputs), "total_tokens": 0}}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        state.requests.append(body)
        if state.reject_stream_options and "stream_options" in body:
            return JSONResponse({"error": {"message": "Unrecognized request argument: stream_options"}},
                                status_code=400)
        step = _next_step(state, body)
        if step.get("delay"):
            await asyncio.sleep(float(step["delay"]))
        if step.get("error"):
            return JSONResponse({"error": {"message": step.get("message", "mock failure")}}, status_code=int(step["error"]))
        calls = [{"id": c.get("id") or f"call_{uuid.uuid4().hex[:8]}", "name": c["name"],
                  "arguments": c["arguments"] if isinstance(c["arguments"], str) else json.dumps(c["arguments"])}
                 for c in step.get("tool_calls", [])]
        text = step.get("text", "")
        if step.get("raw_text_tool_calls") and calls:
            text += "".join(f'\n<tool_call>\n{{"name": "{c["name"]}", "arguments": {c["arguments"]}}}\n</tool_call>'
                            for c in calls)
            calls = []
        finish = step.get("finish_reason") or ("tool_calls" if calls else "stop")
        model = body.get("model", "mock")
        if not body.get("stream"):
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]
            return {"id": "chatcmpl-mock", "object": "chat.completion", "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

        async def gen():
            def chunk(delta: dict[str, Any], fr: str | None = None) -> str:
                return "data: " + json.dumps({"id": "chatcmpl-mock", "object": "chat.completion.chunk", "model": model,
                                              "choices": [{"index": 0, "delta": delta, "finish_reason": fr}]}) + "\n\n"
            yield chunk({"role": "assistant"})
            if step.get("reasoning"):
                yield chunk({"reasoning_content": step["reasoning"]})
            n = state.chunk_size
            for i in range(0, len(text), n):
                yield chunk({"content": text[i:i + n]})
                if step.get("stream_delay"):
                    await asyncio.sleep(float(step["stream_delay"]))
            for idx, c in enumerate(calls):
                args = c["arguments"]
                yield chunk({"tool_calls": [{"index": idx, "id": c["id"], "type": "function",
                                             "function": {"name": c["name"], "arguments": ""}}]})
                for i in range(0, len(args), 11):
                    yield chunk({"tool_calls": [{"index": idx, "function": {"arguments": args[i:i + 11]}}]})
            yield chunk({}, finish)
            if (body.get("stream_options") or {}).get("include_usage"):
                yield "data: " + json.dumps({"id": "chatcmpl-mock", "object": "chat.completion.chunk", "model": model,
                                             "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                                                      "total_tokens": 15}}) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def _begin(request: Request) -> tuple[dict[str, Any], dict[str, Any]]:
        body = await request.json()
        state.requests.append(body)
        step = _next_step(state, body)
        if step.get("delay"):
            await asyncio.sleep(float(step["delay"]))
        return body, step

    def sse(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n"

    @app.post("/v1/responses")
    async def responses(request: Request):
        body, step = await _begin(request)
        if step.get("error"):
            return JSONResponse({"error": {"message": step.get("message", "mock failure"), "type": "server_error"}},
                                status_code=int(step["error"]))
        calls, text, model = _calls(step), step.get("text", ""), body.get("model", "mock")
        length = step.get("finish_reason") == "length"
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        status = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}} if length \
            else {"status": "completed"}
        if not body.get("stream"):
            output: list[dict[str, Any]] = []
            if step.get("reasoning"):
                output.append({"type": "reasoning", "summary": [{"type": "summary_text", "text": step["reasoning"]}]})
            if text:
                output.append({"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": text, "annotations": []}]})
            output += [{"type": "function_call", "id": f"fc_{c['id']}", "call_id": c["id"], "name": c["name"],
                        "arguments": c["arguments"]} for c in calls]
            return {"id": "resp_mock", "object": "response", "model": model, "output": output, "usage": usage, **status}

        async def gen():
            yield sse("response.created", {"response": {"id": "resp_mock", "model": model, "status": "in_progress"}})
            if step.get("reasoning"):
                yield sse("response.reasoning_summary_text.delta", {"output_index": 0, "delta": step["reasoning"]})
            n = state.chunk_size
            for i in range(0, len(text), n):
                yield sse("response.output_text.delta", {"output_index": 0, "content_index": 0, "delta": text[i:i + n]})
            for idx, c in enumerate(calls, start=1):
                item = {"type": "function_call", "id": f"fc_{c['id']}", "call_id": c["id"], "name": c["name"],
                        "arguments": ""}
                yield sse("response.output_item.added", {"output_index": idx, "item": item})
                for i in range(0, len(c["arguments"]), 11):  # arguments only arrive as deltas
                    yield sse("response.function_call_arguments.delta",
                              {"output_index": idx, "item_id": item["id"], "delta": c["arguments"][i:i + 11]})
            yield sse("response.completed", {"response": {"id": "resp_mock", "model": model, "usage": usage, **status}})

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/v1/messages")
    async def messages(request: Request):
        body, step = await _begin(request)
        if step.get("error"):
            code = int(step["error"])
            return JSONResponse({"type": "error", "error": {"type": "overloaded_error" if code == 529 else "api_error",
                                                            "message": step.get("message", "mock failure")}},
                                status_code=code)
        calls, text, model = _calls(step), step.get("text", ""), body.get("model", "mock")
        stop = "tool_use" if calls else ("max_tokens" if step.get("finish_reason") == "length" else "end_turn")
        if not body.get("stream"):
            content: list[dict[str, Any]] = []
            if step.get("reasoning"):
                content.append({"type": "thinking", "thinking": step["reasoning"]})
            if text:
                content.append({"type": "text", "text": text})
            content += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": json.loads(c["arguments"])}
                        for c in calls]
            return {"id": "msg_mock", "type": "message", "role": "assistant", "model": model, "content": content,
                    "stop_reason": stop,
                    "usage": {"input_tokens": 8, "cache_read_input_tokens": 2, "output_tokens": 5}}

        async def gen():
            yield sse("message_start", {"message": {"id": "msg_mock", "type": "message", "role": "assistant",
                                                    "model": model, "content": [],
                                                    "usage": {"input_tokens": 8, "cache_read_input_tokens": 2,
                                                              "output_tokens": 1}}})
            idx = 0
            if step.get("reasoning"):
                yield sse("content_block_start", {"index": idx, "content_block": {"type": "thinking", "thinking": ""}})
                yield sse("content_block_delta", {"index": idx, "delta": {"type": "thinking_delta",
                                                                          "thinking": step["reasoning"]}})
                yield sse("content_block_stop", {"index": idx})
                idx += 1
            if text:
                yield sse("content_block_start", {"index": idx, "content_block": {"type": "text", "text": ""}})
                n = state.chunk_size
                for i in range(0, len(text), n):
                    yield sse("content_block_delta", {"index": idx, "delta": {"type": "text_delta", "text": text[i:i + n]}})
                yield sse("content_block_stop", {"index": idx})
                idx += 1
            for c in calls:
                yield sse("content_block_start", {"index": idx, "content_block": {"type": "tool_use", "id": c["id"],
                                                                                  "name": c["name"], "input": {}}})
                for i in range(0, len(c["arguments"]), 11):
                    yield sse("content_block_delta", {"index": idx, "delta": {"type": "input_json_delta",
                                                                              "partial_json": c["arguments"][i:i + 11]}})
                yield sse("content_block_stop", {"index": idx})
                idx += 1
            yield sse("ping", {})
            yield sse("message_delta", {"delta": {"stop_reason": stop}, "usage": {"output_tokens": 5}})
            yield sse("message_stop", {})

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def run(script_path: str | None, host: str = "127.0.0.1", port: int = 8765) -> None:
    import uvicorn
    state = MockState()
    if script_path:
        with open(script_path, encoding="utf-8") as f:
            state.script = json.load(f)
    uvicorn.run(create_app(state), host=host, port=port, log_level="warning")
