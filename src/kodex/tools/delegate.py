"""`delegate`: the orchestrator's way to hand subtasks to specialist agents (team mode only)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from kodex.tools.base import Tool, ToolArgs, ToolContext, ToolResult


class TaskArg(ToolArgs):
    id: str = Field(..., min_length=1, max_length=24, pattern=r"^[A-Za-z0-9_-]+$",
                    description="Short unique id, e.g. api or tests")
    role: Literal["analyst", "planner", "implementer", "tester", "debugger", "reviewer", "docs"]
    title: str = Field(..., min_length=3, max_length=80, description="A few words shown to the user")
    objective: str = Field(..., min_length=10, description="What the agent must achieve")
    expected_output: str = Field("A concise report of what was done and its evidence",
                                 description="What the agent must report back")
    context: str = Field("", description="What you already know that the agent needs: files, findings, decisions")
    files: list[str] = Field(default_factory=list, description="Files the agent is expected to change "
                             "(workspace-relative). Writers with overlapping files run one after the other.")
    completion_criteria: str = Field("", description="How the agent knows it is done, e.g. a test that must pass")
    depends_on: list[str] = Field(default_factory=list, description="Ids of tasks that must finish first")


class DelegateTool(Tool):
    name = "delegate"
    description = ("Delegate subtasks to specialist agents. Tasks without depends_on run in parallel (bounded). "
                   "Writers work in isolated copies whose patches are merged into the workspace afterwards. Returns "
                   "each task's status, changed files, validation results and report.")
    timeout = None  # each agent has its own budget and timeout

    class Args(ToolArgs):
        tasks: list[TaskArg] = Field(..., min_length=1)

    async def run(self, ctx: ToolContext, args: "DelegateTool.Args") -> ToolResult:
        if ctx.delegate is None:
            return ToolResult.error("Delegation is not available in this session.", kind="unavailable")
        return await ctx.delegate([t.model_dump() for t in args.tasks])
