"""Approval requests and the pluggable approver interface used by CLI, API and scripts."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from kodex.shared.util import new_id


class ApprovalChoice(str, Enum):
    APPROVE = "approve"
    APPROVE_SESSION = "approve_session"
    DENY = "deny"


@dataclass
class ApprovalRequest:
    kind: str  # action | plan
    summary: str
    tool: str | None = None
    reason: str = ""
    risk: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: new_id("apr_"))

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ApprovalDecision:
    choice: ApprovalChoice
    message: str | None = None  # optional feedback passed to the model on denial

    @property
    def approved(self) -> bool:
        return self.choice in (ApprovalChoice.APPROVE, ApprovalChoice.APPROVE_SESSION)


Approver = Callable[[ApprovalRequest], Awaitable[ApprovalDecision]]


async def deny_all(req: ApprovalRequest) -> ApprovalDecision:
    """Non-interactive mode: anything needing approval is denied (spec §6.3)."""
    return ApprovalDecision(ApprovalChoice.DENY, "Approval required but running non-interactively; action denied.")


async def approve_all(req: ApprovalRequest) -> ApprovalDecision:  # tests / explicit --yes
    return ApprovalDecision(ApprovalChoice.APPROVE)


class PendingApprovals:
    """Future-based approver for the local API: clients answer via HTTP."""

    def __init__(self) -> None:
        self.pending: dict[str, tuple[ApprovalRequest, asyncio.Future[ApprovalDecision]]] = {}

    async def __call__(self, req: ApprovalRequest) -> ApprovalDecision:
        fut: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        self.pending[req.id] = (req, fut)
        try:
            return await fut
        finally:
            self.pending.pop(req.id, None)

    def resolve(self, approval_id: str, decision: ApprovalDecision) -> bool:
        item = self.pending.get(approval_id)
        if not item or item[1].done():
            return False
        item[1].set_result(decision)
        return True

    def cancel_all(self) -> None:
        for _, fut in list(self.pending.values()):
            if not fut.done():
                fut.set_result(ApprovalDecision(ApprovalChoice.DENY, "Task cancelled."))
