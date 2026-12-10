"""Tool calling for models/servers without native function calling.

Two jobs:
1. Render tool specs into the system prompt with a strict text protocol
   (``tool_call_mode: text``).
2. Recover tool calls a model emitted as text. Several open-weight models (or vLLM
   deployments started without a tool parser) put calls in the content, e.g.
   ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>``. In ``auto`` mode
   these are recovered instead of being shown to the user as prose.
"""

from __future__ import annotations

import json
import re
import uuid

from kodex.llm_gateway.types import ToolCall, ToolSpec

_PATTERNS = [
    re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S),
    re.compile(r"```tool_call\s*(\{.*?\})\s*```", re.S),
    re.compile(r"<\|tool_call\|>\s*(\{.*?\})\s*(?:<\|/tool_call\|>|$)", re.S),
]


def render_text_protocol(tools: list[ToolSpec]) -> str:
    lines = [
        "# Tool use",
        "You can call tools. To call a tool, output exactly one block per call in this format and nothing "
        "else on those lines:",
        "<tool_call>",
        '{"name": "<tool name>", "arguments": { ...JSON arguments... }}',
        "</tool_call>",
        "After you emit tool calls, stop and wait: the results will be sent back to you. "
        "When the task is complete, answer without any tool_call block.",
        "",
        "Available tools (JSON Schema for arguments):",
    ]
    for t in tools:
        lines.append(f"- {t.name}: {t.description}\n  schema: {json.dumps(t.parameters, separators=(',', ':'))}")
    return "\n".join(lines)


def lenient_json(text: str) -> object:
    """Parse JSON with light repair for common model mistakes."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    repaired = re.sub(r",\s*([}\]])", r"\1", text)  # trailing commas
    return json.loads(repaired)


def extract_text_tool_calls(content: str, known_tools: set[str]) -> tuple[str, list[ToolCall]]:
    """Return (remaining_text, calls). Unknown tool names are left in the text."""
    calls: list[ToolCall] = []
    remaining = content
    for pat in _PATTERNS:
        for m in list(pat.finditer(remaining)):
            try:
                obj = lenient_json(m.group(1))
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            name = obj.get("name") or obj.get("tool") or (obj.get("function") or {}).get("name")
            args = obj.get("arguments", obj.get("parameters", obj.get("args", {})))
            if name not in known_tools:
                continue
            if not isinstance(args, str):
                args = json.dumps(args)
            calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:12]}", name=name, arguments=args))
            remaining = remaining.replace(m.group(0), "", 1)
    return remaining.strip(), calls
