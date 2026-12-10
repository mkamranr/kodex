"""Context budgeting (CTX-09 / §14): keep requests within the model window with a safety margin."""

from __future__ import annotations

import json
from dataclasses import replace

from kodex.llm_gateway.types import ChatMessage, ToolSpec
from kodex.shared.util import estimate_tokens

ELIDED = "[earlier tool output elided to fit the context window; re-run the tool if you need it again]"
KEEP_RECENT_TOOL_RESULTS = 6


def msg_tokens(m: ChatMessage) -> int:
    n = 4 + estimate_tokens(m.content or "")
    for t in m.tool_calls:
        n += 8 + estimate_tokens(t.name) + estimate_tokens(t.arguments)
    return n


def available_tokens(context_window: int, max_output: int, system: str, tools: list[ToolSpec],
                     margin_ratio: float) -> int:
    tool_tokens = estimate_tokens(json.dumps([t.__dict__ for t in tools])) if tools else 0
    margin = int(context_window * margin_ratio)
    return context_window - max_output - margin - tool_tokens - estimate_tokens(system)


def _units(history: list[ChatMessage]) -> list[list[ChatMessage]]:
    """Group messages so tool results stay attached to the assistant call that produced them."""
    units: list[list[ChatMessage]] = []
    for m in history:
        if m.role == "tool" and units:
            units[-1].append(m)
        else:
            units.append([m])
    return units


def fit_history(history: list[ChatMessage], budget: int) -> tuple[list[ChatMessage], dict]:
    """Return a copy of ``history`` that fits ``budget`` tokens, plus stats about what was trimmed."""
    msgs = [replace(m) for m in history]
    stats = {"elided_tool_results": 0, "dropped_messages": 0, "truncated": 0}
    total = sum(msg_tokens(m) for m in msgs)
    if total <= budget:
        return _merge_users(msgs), stats

    # 1. Elide old tool outputs, oldest first, keeping the most recent ones intact.
    tool_idx = [i for i, m in enumerate(msgs) if m.role == "tool" and m.content != ELIDED]
    for i in tool_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(tool_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= budget:
            break
        before = msg_tokens(msgs[i])
        msgs[i].content = ELIDED
        total -= before - msg_tokens(msgs[i])
        stats["elided_tool_results"] += 1

    # 2. Drop the oldest units, always keeping the latest user request and what follows it.
    if total > budget:
        units = _units(msgs)
        last_user = max((i for i, u in enumerate(units) if u[0].role == "user"), default=0)
        first_user = next((u for u in units if u[0].role == "user"), None)
        kept_head: list[list[ChatMessage]] = []
        i = 0
        while total > budget and i < last_user:
            for m in units[i]:
                total -= msg_tokens(m)
                stats["dropped_messages"] += 1
            units[i] = []
            i += 1
        if stats["dropped_messages"]:
            note = ChatMessage("user", "[Earlier conversation omitted to fit the context window.]")
            if first_user is not None and first_user[0].content and units[last_user] and units[last_user][0] is not first_user[0]:
                note.content += f"\nOriginal request was: {first_user[0].content[:1500]}"
            kept_head = [[note]]
            total += msg_tokens(note)
        msgs = [m for u in kept_head + units for m in u]

    # 3. Truncate the largest remaining tool outputs (including recent ones) as a last resort.
    if total > budget:
        for m in sorted((m for m in msgs if m.role == "tool"), key=msg_tokens, reverse=True):
            if total <= budget:
                break
            before = msg_tokens(m)
            keep = max(400, int(len(m.content or "") * 0.3))
            text = m.content or ""
            m.content = text[: keep // 2] + "\n...[truncated to fit context]...\n" + text[-keep // 2:]
            total -= before - msg_tokens(m)
            stats["truncated"] += 1
    stats["final_tokens"] = total
    return _merge_users(msgs), stats


def _merge_users(msgs: list[ChatMessage]) -> list[ChatMessage]:
    out: list[ChatMessage] = []
    for m in msgs:
        if out and m.role == "user" and out[-1].role == "user":
            out[-1] = ChatMessage("user", f"{out[-1].content}\n\n{m.content}")
        else:
            out.append(m)
    return out


def repair_transcript(history: list[ChatMessage]) -> list[ChatMessage]:
    """Make a persisted transcript valid again after an interruption (unanswered tool calls)."""
    out: list[ChatMessage] = []
    pending: dict[str, str] = {}
    for m in history:
        if m.role != "tool" and pending:
            for cid, name in pending.items():
                out.append(ChatMessage("tool", "[not executed: the session was interrupted]", tool_call_id=cid, name=name))
            pending = {}
        out.append(m)
        if m.role == "assistant":
            pending = {t.id: t.name for t in m.tool_calls}
        elif m.role == "tool":
            pending.pop(m.tool_call_id or "", None)
    for cid, name in pending.items():
        out.append(ChatMessage("tool", "[not executed: the session was interrupted]", tool_call_id=cid, name=name))
    return out
