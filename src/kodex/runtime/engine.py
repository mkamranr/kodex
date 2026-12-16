"""Kodex runtime: sessions, the agent loop, policy enforcement and task summaries.

CLI and local API both drive this module; there is no second implementation.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, TypeVar

from kodex.agents.roles import TEAM_LEAD, Role, allows_mcp, build_system_prompt, get_role
from kodex.config.loader import cap_profile, secret_values
from kodex.config.models import KodexConfig, PermissionProfile
from kodex.context.ignore import IgnoreRules
from kodex.context.instructions import load_instructions
from kodex.skills.loader import Skill, discover, select
from kodex.skills.loader import render as render_skills
from kodex.context.scanner import RepoScanner
from kodex.llm_gateway.gateway import ModelGateway
from kodex.llm_gateway.types import (ChatMessage, ReasoningDelta, StreamDone, TextDelta, ToolCall, ToolCallsReady,
                                     ToolSpec)
from kodex.runtime.approvals import (ApprovalChoice, ApprovalDecision, ApprovalRequest, Approver, deny_all)
from kodex.runtime.budget import available_tokens, fit_history, repair_transcript
from kodex.runtime.bus import EventBus
from kodex.runtime.changes import ChangeTracker, FileChange
from kodex.security.paths import Workspace
from kodex.security.policy import Action, Decision, PolicyEngine
from kodex.security.redaction import Redactor
from kodex.sessions.store import SessionRecord, SessionStore
from kodex.shared.errors import CancelledByUser, ConfigError, ModelError
from kodex.shared.events import Event, EventType
from kodex.shared.util import new_id
from kodex.tools import git as gitx
from kodex.tools.base import PermissionDenied, Tool, ToolContext, ToolRegistry, ToolResult, Validation
from kodex.tools.builtin import builtin_tools
from kodex.tools.shell import default_shell_name

T = TypeVar("T")

REASONING_NOTES_CHARS = 6_000
STALL_NUDGE_STEPS = 3   # steps in a row that repeat the previous call or change nothing
STALL_STOP_STEPS = 6
STALL_NUDGE = ("You are not making progress: your last steps repeated the same action or changed nothing. Stop and "
               "re-examine your assumptions. Re-read the latest failure output. If a test keeps failing, check whether "
               "the test's expected value is itself wrong (work it out) before changing the code again. If you still "
               "cannot make progress, stop and report what is blocking you.")
OVERFLOW_NUDGE = ("Your reasoning used up the whole output limit before you acted, so nothing was done. Stop planning "
                  "and act now: make the next tool call immediately. Write one small file per call, and never draft "
                  "file contents or long code in your reasoning.")


def running_as_admin() -> bool:
    if hasattr(os, "geteuid"):
        return os.geteuid() == 0
    try:  # Windows
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False


@dataclass
class TurnResult:
    status: str  # completed | failed | cancelled | incomplete | plan_rejected
    text: str = ""
    error: str | None = None
    changes: list[FileChange] = field(default_factory=list)
    shell_changed: list[str] = field(default_factory=list)
    validations: list[Validation] = field(default_factory=list)
    steps: int = 0
    plan: list[dict[str, str]] = field(default_factory=list)

    @property
    def validation_status(self) -> str:
        if not self.validations:
            return "not_run"
        latest: dict[str, Validation] = {}
        for v in self.validations:
            latest[v.kind] = v
        return "passed" if all(v.passed for v in latest.values()) else "failed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "text": self.text, "error": self.error, "steps": self.steps,
            "validation_status": self.validation_status,
            "validations": [v.__dict__ for v in self.validations],
            "changes": [{"path": c.path, "status": c.status, "additions": c.additions, "deletions": c.deletions,
                         "pre_existing_user_changes": c.pre_dirty, "externally_modified": c.externally_modified}
                        for c in self.changes],
            "shell_changed_files": self.shell_changed, "plan": self.plan,
        }


class KodexRuntime:
    """Process-wide services shared by all sessions."""

    def __init__(self, config: KodexConfig, store: SessionStore | None = None, gateway: ModelGateway | None = None):
        self.config = config
        self.store = store or SessionStore()
        self.gateway = gateway or ModelGateway(config)
        self.sessions: dict[str, Session] = {}
        self.mcp: dict[str, Any] = {}  # workspace root -> McpManager (servers are shared by that root's sessions)
        self.mcp_http_transport: Any = None  # tests inject an ASGI transport for HTTP MCP servers
        self.lsp: dict[str, Any] = {}  # workspace root -> LspManager
        self.semantic: dict[str, Any] = {}  # workspace root -> SemanticSearch (context.embeddings)
        self._recover_interrupted_tasks()

    def semantic_search(self, root: Path, scanner: RepoScanner, redact: Any) -> Any:
        """Semantic search for a workspace (CTX-07), or None when context.embeddings is off."""
        if self.config.embeddings_provider() is None:
            return None
        key = str(root)
        if key not in self.semantic:
            from kodex.context.embeddings import SemanticSearch
            self.semantic[key] = SemanticSearch(root, scanner, self.config, redact=redact,
                                                transport=getattr(self.gateway, "_transport", None))
        return self.semantic[key]

    def mcp_manager(self, root: Path) -> Any:
        """The MCP manager for a workspace, or None when no server is configured. Servers start lazily."""
        servers = [s for s in self.config.mcp_servers if s.enabled]
        if not servers:
            return None
        key = str(root)
        if key not in self.mcp:
            from kodex.mcp.manager import McpManager
            self.mcp[key] = McpManager(servers, root, pass_env=self.config.execution.pass_env,
                                       http_transport=self.mcp_http_transport)
        return self.mcp[key]

    def lsp_manager(self, root: Path) -> Any:
        """Language servers for a workspace (TOOL-08), or None when none are configured. Servers start lazily."""
        servers = [s for s in self.config.lsp_servers if s.enabled]
        if not servers:
            return None
        key = str(root)
        if key not in self.lsp:
            from kodex.context.lsp import LspManager
            self.lsp[key] = LspManager(servers, root, pass_env=self.config.execution.pass_env)
        return self.lsp[key]

    async def aclose(self) -> None:
        """Stop MCP and language-server processes. Call before the event loop that started them ends."""
        managers = [*self.mcp.values(), *self.lsp.values()]
        self.mcp, self.lsp = {}, {}
        for sem in self.semantic.values():
            sem.close()
        self.semantic = {}
        for m in managers:
            await m.aclose()

    def _recover_interrupted_tasks(self) -> None:
        """Delegated tasks that were active when the process stopped are marked interrupted; their worktrees go."""
        from kodex.agents.worktree import remove_stale
        for t in self.store.interrupt_stale_tasks():
            if t.get("worktree"):
                rec = self.store.get_session(t["session_id"])
                if rec:
                    remove_stale(Path(rec.project_path), Path(t["worktree"]))

    def open_session(self, workspace: str | Path, *, session_id: str | None = None, role: str = "orchestrator",
                     model: str | None = None, approver: Approver | None = None) -> "Session":
        ws = Workspace(workspace)
        if session_id:
            record = self.store.get_session(session_id)
            if record is None:
                raise ConfigError(f"Session '{session_id}' not found")
            if Path(record.project_path).resolve() != ws.root:
                raise ConfigError(f"Session {record.id} belongs to {record.project_path}, not {ws.root}")
            if record.id in self.sessions:
                s = self.sessions[record.id]
                if approver:
                    s.approver = approver
                return s
        else:
            git = gitx.is_git_repo(ws.root)
            record = self.store.create_session(
                str(ws.root), model=model or self.gateway.resolve(role), role=role,
                permission_profile=self.config.execution.permission_profile.value,
                base_revision=gitx.head_revision(ws.root) if git else None,
                metadata={"branch": gitx.current_branch(ws.root) if git else None})
        s = Session(self, ws, record, approver=approver or deny_all, model_override=model)
        self.sessions[record.id] = s
        return s


class Session:
    uses_semantic_search = True  # delegated agents (often in temporary worktrees) do without it

    def __init__(self, runtime: KodexRuntime, workspace: Workspace, record: SessionRecord, *, approver: Approver,
                 model_override: str | None = None, config: KodexConfig | None = None):
        self.runtime = runtime
        # Each session owns a copy so per-session settings (e.g. permission profile) don't leak across sessions.
        self.config = (config or runtime.config).model_copy(deep=True)
        self.store = runtime.store
        self.workspace = workspace
        self.record = record
        self.approver = approver
        self.model_override = model_override or (record.model if record.model else None)
        self.redact = Redactor(secret_values(self.config))
        self.bus = EventBus(self.store, self.redact)
        self.rules = IgnoreRules(workspace.root, self.config.context.extra_ignore, self.config.context.max_file_bytes)
        self.scanner = RepoScanner(workspace.root, self.rules)
        self.git = gitx.is_git_repo(workspace.root)
        self.tracker = ChangeTracker(workspace.root, self.store, record.id,
                                     gitx.dirty_paths(workspace.root) if self.git else set())
        self.registry = ToolRegistry(builtin_tools())
        self.cancel_event = asyncio.Event()
        self._busy = asyncio.Lock()
        self.team_lock = asyncio.Lock()  # exclusive writes to this workspace by delegated agents and integrations
        self.turn_id: str | None = None
        self.agent: str | None = None
        self.team: bool = bool(record.metadata.get("team", self.config.team.enabled))
        self.can_delegate = True  # False for delegated agents: no recursive delegation
        self.use_mcp = True  # False for delegated agents: MCP servers run against the main workspace only
        self.tokens_used = 0
        self._last_finish: str | None = None
        self._last_reasoning = ""
        self.token_limit: int | None = None
        self.children: dict[str, "Session"] = {}  # running delegated agents, by task id
        self.requested_skills: list[str] = []  # explicit skills for the current run (--skill / API)
        self.active_skills: list[Skill] = []  # selected for the current turn; prompt text only
        self.policy = PolicyEngine(self.config.execution, is_root=running_as_admin(), privacy=self.config.privacy)
        self.ctx = ToolContext(
            workspace=workspace, config=self.config, scanner=self.scanner, rules=self.rules, tracker=self.tracker,
            redact=self.redact, authorize=self._authorize, emit=self._emit_tool_event, cancel=self.cancel_event,
            git=self.git, project_commands=self.project_commands(), commands=self.project_commands,
            delegate=self._delegate,
            lsp=runtime.lsp_manager(workspace.root))
        if self.uses_semantic_search:
            self.ctx.embeddings = runtime.semantic_search(workspace.root, self.scanner, self.redact)

    # ------------------------------------------------------------------ helpers
    def set_permission_profile(self, profile: PermissionProfile) -> None:
        if cap_profile(self.config, profile) != profile:
            raise ValueError(f"The administrator's policy allows at most "
                             f"'{cap_profile(self.config, profile).value}' permissions on this machine")
        self.config.execution.permission_profile = profile
        self.store.update_session(self.id, permission_profile=profile.value)
        self.record.permission_profile = profile.value

    def set_model(self, ref: str) -> None:
        self.runtime.gateway.adapter(ref)  # validates
        self.model_override = ref
        self.store.update_session(self.id, model=ref)
        self.record.model = ref

    @property
    def id(self) -> str:
        return self.record.id

    @property
    def busy(self) -> bool:
        return self._busy.locked()

    def project_commands(self) -> dict[str, str]:
        p = self.config.project
        detected = self.scanner.repo_map().suggested_commands if hasattr(self, "scanner") else {}
        cmds = dict(detected)
        for k, v in (("test", p.test_command), ("build", p.build_command), ("lint", p.lint_command)):
            if v:
                cmds[k] = v
        return cmds

    async def emit(self, type_: EventType, data: dict[str, Any] | None = None) -> None:
        await self.bus.publish(Event(type=type_, session_id=self.id, turn_id=self.turn_id, agent=self.agent,
                                     data=data or {}))

    async def _emit_tool_event(self, type_: EventType, data: dict[str, Any]) -> None:
        await self.emit(type_, data)

    def history(self) -> list[ChatMessage]:
        return repair_transcript(self.store.load_messages(self.id))

    def set_team(self, enabled: bool) -> None:
        self.team = enabled
        self.record.metadata = {**self.record.metadata, "team": enabled}
        self.store.update_session(self.id, metadata=self.record.metadata)

    async def _delegate(self, tasks: list[dict[str, Any]]) -> ToolResult:
        from kodex.agents.team import TeamRunner
        return await TeamRunner(self).run(tasks)

    def cancel_task(self, task_id: str) -> bool:
        child = self.children.get(task_id)
        if child is None:
            return False
        child.cancel()
        return True

    def cancel(self) -> None:
        for child in list(self.children.values()):
            child.cancel()
        self.cancel_event.set()
        if hasattr(self.approver, "cancel_all"):
            self.approver.cancel_all()  # type: ignore[attr-defined]

    def _reset_cancel(self) -> None:
        """Start of a run: forget a cancel aimed at the previous one."""
        self.cancel_event.clear()

    async def _race(self, aw: Awaitable[T]) -> T:
        """Await ``aw`` unless the user cancels first."""
        task = asyncio.ensure_future(aw)
        stop = asyncio.ensure_future(self.cancel_event.wait())
        try:
            done, _ = await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            stop.cancel()
        if task in done:
            return task.result()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        raise CancelledByUser()

    # ----------------------------------------------------------------- approvals
    async def request_approval(self, req: ApprovalRequest) -> ApprovalDecision:
        await self.emit(EventType.APPROVAL_REQUESTED, req.to_dict())
        try:
            decision = await self._race(self.approver(req))
        except CancelledByUser:
            decision = ApprovalDecision(ApprovalChoice.DENY, "Task cancelled.")
        await self.emit(EventType.APPROVAL_DECIDED, {"id": req.id, "choice": decision.choice.value,
                                                     "message": decision.message, "summary": req.summary})
        return decision

    async def _authorize(self, action: Action) -> None:
        result = self.policy.evaluate(action)
        if result.decision == Decision.ALLOW:
            return
        if result.decision == Decision.DENY:
            await self.emit(EventType.POLICY_DENIED, {"tool": action.tool, "summary": action.summary,
                                                      "reason": result.reason, "risk": result.risk})
            raise PermissionDenied(f"{action.summary} — blocked by policy: {result.reason}")
        decision = await self.request_approval(ApprovalRequest(
            kind="action", summary=action.summary, tool=action.tool, reason=result.reason, risk=result.risk,
            details={**action.details, "command": action.command, "target": action.target}))
        if decision.choice == ApprovalChoice.APPROVE_SESSION:
            self.policy.grant_for_session(action)
        if not decision.approved:
            msg = f"{action.summary} — the user denied this action."
            if decision.message:
                msg += f" User says: {decision.message}"
            raise PermissionDenied(msg)

    # ------------------------------------------------------------------- tasks
    def resolve_workflow(self, name: str, prompt: str, values: dict[str, str] | None = None
                         ) -> tuple[Any, list[dict[str, Any]]]:
        """A workflow template rendered for ``prompt``. Raises KeyError (unknown) or ValueError (bad values)."""
        from kodex.workflows.loader import resolve
        if not self.can_delegate:
            raise ValueError("Workflows need a top-level session (delegated agents cannot start one)")
        return resolve(self.workspace.root, name, prompt, values,
                       include_project=self.config.skills.project_skills)

    async def run(self, prompt: str, *, role: str | None = None, plan_first: bool | None = None,
                  team: bool | None = None, skills: list[str] | None = None, workflow: str | None = None,
                  workflow_vars: dict[str, str] | None = None) -> TurnResult:
        if self._busy.locked():
            raise RuntimeError("This session is already running a task")
        if team is not None and team != self.team and self.can_delegate:
            self.set_team(team)
        if workflow:
            wf = self.resolve_workflow(workflow, prompt, workflow_vars)  # errors before the task starts
            async with self._busy:
                self._reset_cancel()
                self.requested_skills = list(skills or [])
                return await self._turn(prompt, get_role("orchestrator"), workflow=wf)
        async with self._busy:
            self._reset_cancel()
            self.requested_skills = list(skills or [])
            plan_first = self.config.execution.plan_approval if plan_first is None else plan_first
            role = role or self.record.role or "orchestrator"
            if plan_first and role == "orchestrator" and \
                    self.config.execution.permission_profile != PermissionProfile.READ_ONLY:
                planned = await self._turn(prompt, get_role("planner"))
                if planned.status != "completed":
                    return planned
                decision = await self.request_approval(ApprovalRequest(
                    kind="plan", summary="Approve the implementation plan?", details={
                        "plan": planned.text, "steps": planned.plan}))
                if not decision.approved:
                    planned.status = "plan_rejected"
                    if decision.message:
                        self.store.append_messages(self.id, [ChatMessage("user", f"Plan feedback: {decision.message}")])
                    await self.emit(EventType.SUMMARY, planned.to_dict())
                    return planned
                follow = "The plan is approved. Implement it now, validate the changes, then give the final report."
                if decision.message:
                    follow += f"\nAdditional guidance from the user: {decision.message}"
                return await self._turn(follow, get_role("implementer"))
            return await self._turn(prompt, get_role(role))

    async def _turn(self, prompt: str, role: Role, *, workflow: tuple[Any, list[dict[str, Any]]] | None = None
                    ) -> TurnResult:
        self.turn_id = new_id("turn_")
        self.agent = role.name
        ctx = self.ctx
        ctx.validations = []
        ctx.shell_changed = set()
        ctx.project_commands = self.project_commands()
        self.store.update_session(self.id, status="running", title=self.record.title or prompt[:80])
        self.record.title = self.record.title or prompt[:80]
        await self.emit(EventType.TURN_STARTED, {"prompt": prompt, "role": role.name,
                                                 **({"workflow": workflow[0].name} if workflow else {})})
        await self._choose_skills(prompt)

        try:
            model_ref = self.model_override or self.runtime.gateway.resolve(role.name)
            adapter = self.runtime.gateway.adapter(model_ref)
        except ConfigError as e:
            return await self._finish(TurnResult("failed", error=str(e)), role)

        tools = self.registry.subset(role.tools)
        if self.config.execution.permission_profile == PermissionProfile.READ_ONLY:
            # Don't offer tools that policy would deny anyway; run_command stays for read-only commands.
            tools = ToolRegistry([t for t in tools.tools.values() if not t.mutating and t.name != "run_tests"])
        if self.config.privacy.external_network != "ask":
            tools = ToolRegistry([t for t in tools.tools.values() if t.name != "fetch_url"])  # denied anyway
        if self.ctx.embeddings is None:
            tools = ToolRegistry([t for t in tools.tools.values() if t.name != "semantic_search"])
        mcp_tools = await self._mcp_tools(role)
        if mcp_tools:
            tools = ToolRegistry([*tools.tools.values(), *mcp_tools])
        if (self.team or workflow) and self.can_delegate and role.name == "orchestrator":
            from kodex.tools.delegate import DelegateTool
            tools = ToolRegistry([*tools.tools.values(), DelegateTool()])
        specs = tools.specs()
        system = self._system_prompt(role, [s.name for s in specs])
        self.store.append_messages(self.id, [ChatMessage("user", prompt)], self.turn_id)

        result = TurnResult("incomplete")
        last_sig: tuple[str, str] | None = None
        repeat = 0
        error_streak = 0
        empty_streak = 0
        overflow_streak = 0
        stalled = 0
        thinking_next: str | None = None
        max_steps = self.config.execution.max_steps
        try:
            if workflow is not None:
                await self._start_workflow(tools, *workflow)
            for step in range(1, max_steps + 1):
                result.steps = step
                if self.cancel_event.is_set():
                    raise CancelledByUser()
                history = self.history()
                budget = available_tokens(adapter.model.context_window, adapter.model.max_output_tokens, system, specs,
                                          self.config.context.output_reserve_ratio)
                if budget < 1000:
                    return await self._finish(TurnResult("failed", error=(
                        f"Model context window ({adapter.model.context_window}) is too small for the system prompt "
                        "and tool schemas. Increase context_window or reduce max_output_tokens.")), role)
                fitted, stats = fit_history(history, budget)
                if stats["elided_tool_results"] or stats["dropped_messages"] or stats["truncated"]:
                    await self.emit(EventType.WARNING, {"message": "Context trimmed to fit the model window", **stats})
                messages = [ChatMessage("system", system), *fitted]
                text, calls = await self._race(self._call_model(model_ref, messages, specs, thinking=thinking_next))
                thinking_next = None
                if self.token_limit and self.tokens_used > self.token_limit:
                    if calls or text:
                        self.store.append_messages(self.id, [ChatMessage("assistant", text or "(stopped)")],
                                                   self.turn_id)
                    return await self._finish(TurnResult("incomplete", text=text, steps=step, error=(
                        f"Token budget exhausted ({self.tokens_used:,} of {self.token_limit:,} tokens).")), role)

                assistant = ChatMessage("assistant", text or None, tool_calls=calls)
                await self.emit(EventType.MESSAGE_COMPLETED, {"text": text, "tool_calls": [
                    {"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls]})
                if calls:
                    overflow_streak = 0
                if not calls:
                    if not text.strip() and self._last_finish == "length":
                        # The model spent its whole output budget thinking. Keep what it worked out, push it to
                        # act, and (where the model's thinking control is known) retry with thinking off.
                        overflow_streak += 1
                        notes = self._last_reasoning.strip()[-REASONING_NOTES_CHARS:]
                        self.store.append_messages(self.id, [
                            ChatMessage("assistant", "(My reasoning was cut off at the output limit. Notes so far:)\n"
                                        + notes if notes else "(My response was cut off at the output limit.)"),
                            ChatMessage("user", OVERFLOW_NUDGE)], self.turn_id)
                        if overflow_streak >= 2:
                            return await self._finish(TurnResult("failed", steps=step, error=(
                                f"The model spent its entire output budget ({adapter.model.max_output_tokens:,} "
                                "tokens) reasoning without acting, twice in a row. Set thinking to off or low for "
                                "this model, or raise max_output_tokens.")), role)
                        switch = adapter.model.thinking not in ("default", "off")
                        thinking_next = "off" if switch else None
                        await self.emit(EventType.WARNING, {"message": (
                            "The model used its whole output budget thinking without acting; "
                            + ("retrying with thinking off." if switch else "asking it to act now."))})
                        continue
                    if not text.strip():
                        empty_streak += 1
                        self.store.append_messages(self.id, [ChatMessage("assistant", "(empty response)"),
                                                             ChatMessage("user", "Your last response was empty. Continue "
                                                                         "the task, or give your final report.")],
                                                   self.turn_id)
                        if empty_streak >= 2:
                            return await self._finish(TurnResult("failed", error="Model returned empty responses",
                                                                 steps=step), role)
                        continue
                    self.store.append_messages(self.id, [assistant], self.turn_id)
                    result = TurnResult("completed", text=text, steps=step)
                    break

                tool_msgs: list[ChatMessage] = []
                failures = 0
                idle = 0  # calls that repeated the previous one exactly or changed nothing
                for i, call in enumerate(calls):
                    if self.cancel_event.is_set():
                        for rest in calls[i:]:
                            tool_msgs.append(ChatMessage("tool", "[not executed: task cancelled by user]",
                                                         tool_call_id=rest.id, name=rest.name))
                        break
                    res = await self._run_tool(tools, call)
                    sig = (call.name, call.arguments)
                    repeat = repeat + 1 if sig == last_sig else 0
                    last_sig = sig
                    content = res.content
                    if repeat >= 2:
                        content += (f"\n[note: you have made this identical call {repeat + 1} times in a row. "
                                    "Change approach instead of repeating it.]")
                    if not res.ok and res.data.get("kind") in ("malformed", "unknown_tool", "exception", "workspace",
                                                               "conflict"):
                        failures += 1
                    if repeat >= 1 or res.data.get("kind") == "noop":
                        idle += 1
                    tool_msgs.append(ChatMessage("tool", content, tool_call_id=call.id, name=call.name))
                stalled = stalled + 1 if idle == len(calls) else 0
                if stalled >= STALL_STOP_STEPS:
                    self.store.append_messages(self.id, [assistant, *tool_msgs], self.turn_id)
                    return await self._finish(TurnResult("incomplete", steps=step, error=(
                        f"Stopped: the agent repeated the same action or changed nothing for {stalled} steps in a "
                        "row. Review the last failure and give it more specific guidance, then resume.")), role)
                if stalled == STALL_NUDGE_STEPS:
                    tool_msgs.append(ChatMessage("user", STALL_NUDGE))
                    # Thinking is off for speed; this is when deliberating pays off.
                    if adapter.model.thinking == "off":
                        thinking_next = "low"
                    await self.emit(EventType.WARNING, {"message": "The agent is repeating itself without progress; "
                                                        "asking it to re-examine its assumptions"
                                                        + (" with thinking on." if thinking_next else ".")})
                # Atomic commit: the assistant step and all of its tool results.
                self.store.append_messages(self.id, [assistant, *tool_msgs], self.turn_id)
                error_streak = error_streak + 1 if failures == len(calls) else 0
                if error_streak >= self.config.execution.max_consecutive_tool_errors:
                    return await self._finish(TurnResult("failed", error=(
                        f"Stopped after {error_streak} consecutive steps of failed tool calls. The model may not "
                        "support tool calling reliably (check `kodex models test`)."), steps=step), role)
                if self.cancel_event.is_set():
                    raise CancelledByUser()
            else:
                result = TurnResult("incomplete", steps=max_steps, error=(
                    f"Reached the step limit ({max_steps}) before the task finished. Resume to continue."))
        except CancelledByUser:
            await self.emit(EventType.CANCELLED, {"message": "Task cancelled by user"})
            result = TurnResult("cancelled", steps=result.steps, error="Cancelled by user")
        except ModelError as e:
            await self.emit(EventType.ERROR, {"message": str(e), "kind": "model", "status": e.status})
            result = TurnResult("failed", steps=result.steps, error=str(e))
        return await self._finish(result, role)

    async def _call_model(self, model_ref: str, messages: list[ChatMessage], specs: list[ToolSpec], *,
                          thinking: str | None = None) -> tuple[str, list[ToolCall]]:
        """One model step. Also records the finish reason and the reasoning tail in ``_last_finish`` and
        ``_last_reasoning``."""
        t0 = time.monotonic()
        reasoning: list[str] = []
        reasoning_len = 0
        await self.emit(EventType.MODEL_REQUEST, {"model": model_ref, "messages": len(messages), "tools": len(specs)})
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        finish = None
        usage = None
        served = None

        def on_fallback(frm: str, to: str, why: str) -> None:
            asyncio.ensure_future(self.emit(EventType.RETRY, {"message": f"Model {frm} failed ({why}); falling back to {to}"}))

        async for adapter, ev in self.runtime.gateway.stream_with_fallback(model_ref, messages, specs, on_fallback,
                                                                           thinking=thinking):
            served = f"{adapter.provider.id}/{adapter.model.id}"
            if isinstance(ev, TextDelta):
                text_parts.append(ev.text)
                await self.emit(EventType.MESSAGE_DELTA, {"text": ev.text})
            elif isinstance(ev, ReasoningDelta):
                reasoning.append(ev.text)
                reasoning_len += len(ev.text)
                if reasoning_len > 4 * REASONING_NOTES_CHARS:
                    reasoning[:] = ["".join(reasoning)[-REASONING_NOTES_CHARS:]]
                    reasoning_len = len(reasoning[0])
                await self.emit(EventType.REASONING_DELTA, {"text": ev.text})
            elif isinstance(ev, ToolCallsReady):
                calls = ev.calls
            elif isinstance(ev, StreamDone):
                finish, usage = ev.finish_reason, ev.usage
                if usage:
                    self.tokens_used += usage.total_tokens or ((usage.prompt_tokens or 0) + (usage.completion_tokens or 0))
        await self.emit(EventType.MODEL_RESPONSE, {
            "model": served, "finish_reason": finish, "seconds": round(time.monotonic() - t0, 2),
            "usage": usage.__dict__ if usage else None, "tool_calls": len(calls)})
        text = "".join(text_parts)
        if finish == "length" and not calls and text.strip():
            await self.emit(EventType.WARNING, {"message": "Model output hit max_output_tokens; response may be cut off"})
        self._last_finish = finish
        self._last_reasoning = "".join(reasoning)[-REASONING_NOTES_CHARS:]
        return text, calls

    async def _start_workflow(self, tools: ToolRegistry, wf: Any, tasks: list[dict[str, Any]]) -> None:
        """Run a workflow template's graph as the lead agent's first step: one ``delegate`` call through the
        normal tool path (validation, policy, events, transcript). The lead then reviews the results, may
        delegate follow-ups, and writes the final report."""
        call = ToolCall(id=new_id("call_"), name="delegate", arguments=json.dumps({"tasks": tasks}))
        text = f"Running the '{wf.name}' workflow ({len(tasks)} task{'s' if len(tasks) != 1 else ''})."
        assistant = ChatMessage("assistant", text, tool_calls=[call])
        await self.emit(EventType.MESSAGE_COMPLETED, {"text": text, "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": call.arguments}], "workflow": wf.name})
        res = await self._run_tool(tools, call)
        content = (res.content + f"\n\n[The '{wf.name}' workflow has finished. Check the outcome against the user's "
                   "request: fix or delegate follow-ups only if something failed or is missing, then give the final "
                   "report.]")
        self.store.append_messages(self.id, [assistant, ChatMessage("tool", content, tool_call_id=call.id,
                                                                    name=call.name)], self.turn_id)
        if self.cancel_event.is_set():
            raise CancelledByUser()

    async def _run_tool(self, tools: ToolRegistry, call: ToolCall) -> ToolResult:
        try:
            args_preview = json.loads(call.arguments) if call.arguments else {}
        except ValueError:
            args_preview = {"_raw": call.arguments[:500]}
        await self.emit(EventType.TOOL_CALL, {"id": call.id, "name": call.name, "arguments": args_preview})
        res = await tools.execute(call, self.ctx)
        await self.emit(EventType.TOOL_RESULT, {"id": call.id, "name": call.name, "ok": res.ok,
                                                "content": res.content[:4000], "data": res.data})
        return res

    async def _mcp_tools(self, role: Role) -> list[Tool]:
        """Tools from configured MCP servers (TOOL-09). Not offered in read-only, where policy denies them."""
        if not self.use_mcp or not allows_mcp(role) or                 self.config.execution.permission_profile == PermissionProfile.READ_ONLY:
            return []
        manager = self.runtime.mcp_manager(self.workspace.root)
        if manager is None:
            return []
        before = dict(manager.errors)
        tools = await manager.tools()
        for sid, err in manager.errors.items():
            if before.get(sid) != err:
                await self.emit(EventType.WARNING, {"message": f"MCP server '{sid}' unavailable: {err}"})
        return tools

    async def _choose_skills(self, prompt: str) -> None:
        """Select skills for this turn (spec §7.8). They only add prompt text; policy never sees them."""
        cfg = self.config.skills
        try:
            found, errors = discover(self.workspace.root, include_project=cfg.project_skills)
        except OSError as e:
            found, errors = {}, []
            await self.emit(EventType.WARNING, {"message": f"Could not load skills: {e}"})
        for err in errors:
            await self.emit(EventType.WARNING, {"message": f"Skill ignored ({err.path}): {err.message}"})
        rm = self.scanner.repo_map()
        self.active_skills, unknown = select(
            found, languages=[lang for lang, _ in rm.languages], manifest_kinds=[kind for _, kind in rm.manifests],
            prompt=prompt, requested=self.requested_skills, always=cfg.enabled, disabled=cfg.disabled,
            auto=cfg.auto, max_auto=cfg.max_auto)
        if self.active_skills or unknown:
            await self.emit(EventType.SKILLS_SELECTED, {
                "skills": [{"name": s.name, "source": s.source} for s in self.active_skills], "unknown": unknown})

    def _system_prompt(self, role: Role, tool_names: list[str]) -> str:
        base = self._base_system_prompt(role, tool_names)
        return base + "\n\n" + TEAM_LEAD if "delegate" in tool_names else base

    def _base_system_prompt(self, role: Role, tool_names: list[str]) -> str:
        git_info = None
        if self.git:
            branch = gitx.current_branch(self.workspace.root)
            dirty = len(gitx.dirty_paths(self.workspace.root))
            git_info = f"branch {branch}; {dirty} file(s) with uncommitted changes"
        prompt = build_system_prompt(
            role, workspace=str(self.workspace.root), shell=default_shell_name(self.config.execution.shell),
            profile=self.config.execution.permission_profile.value, repo_map=self.scanner.repo_map().render(),
            instructions=load_instructions(self.workspace.root), git_info=git_info,
            project_commands=self.ctx.project_commands, tool_names=tool_names,
            new_project=self.scanner.repo_map().files == 0)
        skills = render_skills(self.active_skills)
        return f"{prompt}\n\n{skills}" if skills else prompt

    async def _finish(self, result: TurnResult, role: Role) -> TurnResult:
        result.changes = self.tracker.changes()
        result.shell_changed = sorted(self.ctx.shell_changed)
        result.validations = list(self.ctx.validations)
        result.plan = list(self.ctx.plan)
        if result.status == "failed" and result.error:
            await self.emit(EventType.ERROR, {"message": result.error})
        self.store.update_session(self.id, status=result.status,
                                  metadata={**self.record.metadata, "last_role": role.name,
                                            "validation_status": result.validation_status})
        await self.emit(EventType.SUMMARY, result.to_dict())
        await self.emit(EventType.TURN_COMPLETED, {"status": result.status})
        self.turn_id = None
        return result

    # ------------------------------------------------------------------ review
    def diff(self, paths: list[str] | None = None) -> str:
        return self.tracker.unified_diff(paths)

    async def rollback(self, paths: list[str] | None = None, force: bool = False) -> tuple[list[str], list[str]]:
        restored, skipped = self.tracker.rollback(paths, force=force)
        self.scanner.invalidate()
        await self.emit(EventType.FILE_CHANGED, {"rollback": restored, "skipped": skipped})
        return restored, skipped
