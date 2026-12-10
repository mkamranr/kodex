"""Event contract shared by the runtime, CLI, local API and (later) desktop app.

Every observable thing the runtime does is published as an ``Event``. Clients
render events; the session store persists them as the audit trail.
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class EventType(str, Enum):
    SESSION_STARTED = "session.started"
    TURN_STARTED = "turn.started"
    TURN_COMPLETED = "turn.completed"
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    REASONING_DELTA = "reasoning.delta"
    TOOL_CALL = "tool.call"
    TOOL_OUTPUT = "tool.output"  # streaming partial output (e.g. shell)
    TOOL_RESULT = "tool.result"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_DECIDED = "approval.decided"
    POLICY_DENIED = "policy.denied"
    PLAN_UPDATED = "plan.updated"
    FILE_CHANGED = "file.changed"
    MODEL_REQUEST = "model.request"
    MODEL_RESPONSE = "model.response"
    RETRY = "retry"
    WARNING = "warning"
    ERROR = "error"
    CANCELLED = "cancelled"
    SUMMARY = "summary"
    SKILLS_SELECTED = "skills.selected"  # {skills: [{name, source}], unknown: [names]}
    # Multi-agent work. Events produced by a delegated agent are published on the parent session with
    # data["task_id"] set; clients show them in that task's lane, not in the main timeline.
    TASK_GRAPH = "task.graph"  # a delegation started: {graph_id, tasks: [task...]}
    TASK_UPDATED = "task.updated"  # a task changed state: {task}


class Event(BaseModel):
    type: EventType
    session_id: str | None = None
    turn_id: str | None = None
    agent: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    ts: float = Field(default_factory=time.time)

    def to_json_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


# Events that are high-volume and not useful in the persisted audit trail.
EPHEMERAL_EVENTS = {EventType.MESSAGE_DELTA, EventType.REASONING_DELTA, EventType.TOOL_OUTPUT}
