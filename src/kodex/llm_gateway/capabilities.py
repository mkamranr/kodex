"""Capability probe (LLM-11): verify what an endpoint actually supports instead of assuming."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from kodex.llm_gateway.gateway import ChatAdapter
from kodex.llm_gateway.types import ChatMessage, StreamDone, TextDelta, ToolCallsReady, ToolSpec
from kodex.shared.errors import ModelError


@dataclass
class CheckResult:
    name: str
    ok: bool | None  # None = skipped
    detail: str = ""
    seconds: float = 0.0


@dataclass
class CapabilityReport:
    model: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def usable_for_agent(self) -> bool:
        by = {c.name: c.ok for c in self.checks}
        return bool(by.get("chat")) and bool(by.get("tool_calling"))

    def to_dict(self) -> dict:
        return {"model": self.model, "usable_for_agent": self.usable_for_agent,
                "checks": [c.__dict__ for c in self.checks]}


PING_TOOL = ToolSpec(
    name="get_weather",
    description="Get the current weather for a city.",
    parameters={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
)


async def probe(adapter: ChatAdapter, *, include_models: bool = True) -> CapabilityReport:
    report = CapabilityReport(model=f"{adapter.provider.id}/{adapter.model.id}")

    async def timed(name: str, coro):
        t = time.monotonic()
        try:
            ok, detail = await coro
        except ModelError as e:
            ok, detail = False, str(e)
        except Exception as e:  # noqa: BLE001 - report anything
            ok, detail = False, f"{type(e).__name__}: {e}"
        report.checks.append(CheckResult(name, ok, detail, round(time.monotonic() - t, 2)))
        return ok

    if include_models and hasattr(adapter, "list_models"):
        async def models():
            ids = await adapter.list_models()  # type: ignore[attr-defined]
            listed = adapter.model.model_name in ids
            return True, (f"{len(ids)} model(s); configured model "
                          + ("listed" if listed else f"NOT listed (server has: {', '.join(ids[:5])})"))
        await timed("models_endpoint", models())

    async def chat():
        r = await adapter.complete([ChatMessage("user", "Reply with the single word: pong")], [], max_tokens=16)
        return bool(r.text.strip()), f"replied {r.text.strip()[:40]!r}"
    if not await timed("chat", chat()):
        return report

    async def streaming():
        chunks = 0
        async for ev in adapter.stream_chat([ChatMessage("user", "Count from 1 to 5.")], [], max_tokens=32):
            if isinstance(ev, TextDelta):
                chunks += 1
        return chunks > 0, f"{chunks} delta chunk(s)"
    if adapter.model.capabilities.streaming:
        await timed("streaming", streaming())
    else:
        report.checks.append(CheckResult("streaming", None, "disabled in config"))

    async def tools():
        calls = []
        async for ev in adapter.stream_chat(
                [ChatMessage("system", "You are a tool-using assistant. Use tools when helpful."),
                 ChatMessage("user", "What is the weather in Paris? Use the tool.")], [PING_TOOL], max_tokens=256):
            if isinstance(ev, ToolCallsReady):
                calls = ev.calls
        if not calls:
            return False, "model did not call the tool (try tool_call_mode: text, or enable the server's tool parser)"
        args = json.loads(calls[0].arguments)
        ok = calls[0].name == "get_weather" and "city" in args
        return ok, f"called {calls[0].name}({calls[0].arguments}) mode={getattr(adapter, 'tool_mode', '?')}"
    await timed("tool_calling", tools())

    async def json_out():
        r = await adapter.complete([ChatMessage("user", 'Return a JSON object {"ok": true} and nothing else.')], [],
                                   max_tokens=32)
        text = r.text.strip().strip("`")
        text = text[4:] if text.lower().startswith("json") else text
        json.loads(text)
        return True, "valid JSON"
    await timed("json_output", json_out())
    return report
