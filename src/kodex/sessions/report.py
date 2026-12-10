"""Usage aggregation and redacted export bundles built from the local audit trail.

Everything here reads the local SQLite store and writes local files; nothing is uploaded.
"""

from __future__ import annotations

import io
import json
import platform
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

from kodex import __version__
from kodex.config.models import KodexConfig
from kodex.sessions.store import SessionRecord, SessionStore
from kodex.shared.events import EventType

# Event fields that may carry prompts, model output or code. Omitted from exports unless asked for.
CONTENT_FIELDS = ("content", "text", "prompt", "preview", "plan")


def _blank() -> dict[str, Any]:
    return {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "model_seconds": 0.0, "requests_without_usage": 0}


def _add(acc: dict[str, Any], data: dict[str, Any]) -> None:
    acc["requests"] += 1
    acc["model_seconds"] = round(acc["model_seconds"] + float(data.get("seconds") or 0), 2)
    usage = data.get("usage")
    if not usage:
        acc["requests_without_usage"] += 1
        return
    p, c = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
    acc["prompt_tokens"] += p
    acc["completion_tokens"] += c
    acc["total_tokens"] += int(usage.get("total_tokens") or (p + c))


def _cost(cfg: KodexConfig | None, model_ref: str, acc: dict[str, Any]) -> float | None:
    if cfg is None or not model_ref:
        return None
    try:
        _, m = cfg.find_model(model_ref)
    except Exception:  # model removed from config since the session ran
        return None
    if m.cost_per_1k_input is None and m.cost_per_1k_output is None:
        return None
    return round(acc["prompt_tokens"] / 1000 * (m.cost_per_1k_input or 0)
                 + acc["completion_tokens"] / 1000 * (m.cost_per_1k_output or 0), 6)


def usage_summary(events: list[dict[str, Any]], cfg: KodexConfig | None = None) -> dict[str, Any]:
    """Aggregate ``model.response`` events into totals, per model and per delegated task.

    Token counts are only as complete as what the endpoint reports: ``requests_without_usage``
    says how many responses carried no usage data. Cost is estimated only for models with
    ``cost_per_1k_input``/``cost_per_1k_output`` configured.
    """
    total, by_model, by_task = _blank(), {}, {}
    for e in events:
        if e["type"] != EventType.MODEL_RESPONSE.value:
            continue
        d = e["data"]
        _add(total, d)
        _add(by_model.setdefault(d.get("model") or "unknown", _blank()), d)
        if d.get("task_id"):
            _add(by_task.setdefault(d["task_id"], _blank()), d)
    costs = {ref: _cost(cfg, ref, acc) for ref, acc in by_model.items()}
    for ref, c in costs.items():
        by_model[ref]["estimated_cost"] = c
    known = [c for c in costs.values() if c is not None]
    total["estimated_cost"] = round(sum(known), 6) if known else None
    total["cost_complete"] = bool(known) and len(known) == len(costs)
    return {**total, "by_model": by_model, "by_task": by_task}


def session_bundle(store: SessionStore, rec: SessionRecord, cfg: KodexConfig, *,
                   include_transcript: bool = False) -> dict[str, Any]:
    """A diagnostic bundle for one session. Prompts and model output are omitted by default.
    Callers must pass the serialised result through a ``Redactor`` before writing it."""
    events = store.load_events(rec.id)
    usage = usage_summary(events, cfg)
    if not include_transcript:
        for e in events:
            for k in CONTENT_FIELDS:
                if k in e["data"]:
                    e["data"][k] = f"[omitted: {len(str(e['data'][k]))} chars]"
    return {
        "kodex_version": __version__, "platform": platform.platform(), "python": platform.python_version(),
        "session": rec.to_dict(),
        "providers": [{"id": p.id, "protocol": p.protocol, "models": [m.model_dump(mode="json") for m in p.models]}
                      for p in cfg.providers],
        "usage": usage,
        "tasks": store.list_tasks(rec.id),
        "events": events,
        "transcript": [m.to_dict() for m in store.load_messages(rec.id)] if include_transcript else "omitted",
    }


def diagnostics_bundle(output: Path, *, cfg: KodexConfig, store: SessionStore, redact: Callable[[str], str],
                       checks: list[dict[str, Any]], project: str | None = None, sessions: int = 5,
                       include_transcript: bool = False) -> list[str]:
    """Write a zip with environment checks, the effective config and recent session bundles.

    Every member is redacted. Returns the member names so the caller can show what was written.
    """
    members: dict[str, str] = {
        "environment.json": json.dumps({
            "kodex_version": __version__, "platform": platform.platform(), "python": platform.python_version(),
            "created_at": time.time(), "project": project, "checks": checks}, indent=2, default=str),
        "config.json": json.dumps(cfg.model_dump(mode="json"), indent=2, default=str),
    }
    recent = store.list_sessions(project, limit=sessions) if sessions > 0 else []
    members["sessions.json"] = json.dumps(
        [{**r.to_dict(), "usage": usage_summary(store.load_events(r.id, types=[EventType.MODEL_RESPONSE.value]), cfg)}
         for r in recent], indent=2, default=str)
    for r in recent:
        members[f"sessions/{r.id}.json"] = json.dumps(
            session_bundle(store, r, cfg, include_transcript=include_transcript), indent=2, default=str)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in members.items():
            zf.writestr(name, redact(text))
    output.write_bytes(buf.getvalue())
    return list(members)


def metrics_summary(store: SessionStore, *, since: float | None = None) -> dict[str, Any]:
    """Aggregate counters for team observability (spec §13, §20): no prompts, code, paths or model output.

    Built from the local audit trail. Kodex never sends it anywhere; sharing the file is the user's choice."""
    now = time.time()
    sessions = [s for s in store.list_sessions(limit=1_000_000) if since is None or s.updated_at >= since]
    tasks: dict[str, int] = {}
    validation: dict[str, int] = {}
    approvals = {"requested": 0, "approve": 0, "approve_session": 0, "deny": 0}
    denials = 0
    tools: dict[str, dict[str, int]] = {}
    delegated: dict[str, int] = {}
    events_all: list[dict[str, Any]] = []
    for s in sessions:
        events = store.load_events(s.id, types=[EventType.SUMMARY.value, EventType.APPROVAL_REQUESTED.value,
                                                EventType.APPROVAL_DECIDED.value, EventType.POLICY_DENIED.value,
                                                EventType.TOOL_RESULT.value, EventType.MODEL_RESPONSE.value],
                                  limit=1_000_000)
        events_all += [e for e in events if e["type"] == EventType.MODEL_RESPONSE.value]
        for e in events:
            d, t = e["data"], e["type"]
            if since is not None and e["ts"] < since:
                continue
            if t == EventType.SUMMARY.value and not d.get("task_id"):  # one per turn; delegated agents excluded
                tasks[d.get("status", "unknown")] = tasks.get(d.get("status", "unknown"), 0) + 1
                vs = d.get("validation_status") or "not_run"
                validation[vs] = validation.get(vs, 0) + 1
            elif t == EventType.APPROVAL_REQUESTED.value:
                approvals["requested"] += 1
            elif t == EventType.APPROVAL_DECIDED.value and d.get("choice") in approvals:
                approvals[d["choice"]] += 1
            elif t == EventType.POLICY_DENIED.value:
                denials += 1
            elif t == EventType.TOOL_RESULT.value:
                row = tools.setdefault(str(d.get("name")), {"calls": 0, "failed": 0})
                row["calls"] += 1
                row["failed"] += 0 if d.get("ok") else 1
        for task in store.list_tasks(s.id):
            delegated[task["status"]] = delegated.get(task["status"], 0) + 1
    calls = sum(r["calls"] for r in tools.values())
    failed = sum(r["failed"] for r in tools.values())
    finished = sum(tasks.values())
    usage = usage_summary([e for e in events_all if since is None or e["ts"] >= since])
    return {
        "kind": "kodex-metrics", "version": 1, "kodex_version": __version__, "generated_at": now,
        "period": {"since": since, "until": now},
        "sessions": len(sessions),
        "tasks": {"total": finished, "by_status": tasks,
                  "completion_rate": round(tasks.get("completed", 0) / finished, 3) if finished else None},
        "validation": validation,
        "approvals": approvals, "policy_denials": denials,
        "tool_calls": {"total": calls, "failed": failed, "failure_rate": round(failed / calls, 3) if calls else None,
                       "by_tool": dict(sorted(tools.items()))},
        "delegated_tasks": delegated,
        "model": {k: usage[k] for k in ("requests", "prompt_tokens", "completion_tokens", "total_tokens",
                                        "model_seconds", "requests_without_usage")}
                 | {"by_model": {m: {"requests": u["requests"], "total_tokens": u["total_tokens"]}
                                 for m, u in usage["by_model"].items()}},
    }
