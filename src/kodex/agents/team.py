"""Multi-agent execution (spec §7.3 AGT-05..10, §9): delegation, bounded parallelism, isolation, integration.

The orchestrator calls the `delegate` tool with a small task graph. ``TeamRunner`` then:

1. validates the graph (unique ids, known dependencies, no cycles, roles allowed by the permission profile) and
   serialises writer tasks whose declared files overlap;
2. runs each task as a child agent (a ``Session`` with its own transcript, role, model route and budget) once its
   dependencies have succeeded, at most ``execution.max_parallel_agents`` at a time;
3. isolates writers in a disposable git worktree (snapshot of the user's working tree) where possible. Otherwise
   writers take turns in the real workspace under ``team_lock``;
4. integrates each isolated patch into the user's workspace with a three-way merge, all-or-nothing per task, through
   the session's change tracker (so review, hunk revert and rollback cover it), after approval in the ask profile.
   Edits that overlap changes made since the task started are reported as a conflict and nothing is applied;
5. persists every task, its child transcript, patch and result, and publishes events tagged with ``task_id``.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kodex.agents.roles import ROLES, WRITER_ROLES, assignment_prompt
from kodex.agents.worktree import IsolationError, Worktree, merge3
from kodex.config.models import PermissionProfile
from kodex.runtime.approvals import ApprovalChoice, ApprovalRequest
from kodex.runtime.changes import ChangeTracker
from kodex.runtime.engine import Session, TurnResult, running_as_admin
from kodex.security.paths import Workspace
from kodex.security.policy import Action, ActionKind, Decision, PolicyEngine, PolicyResult
from kodex.shared.events import Event, EventType
from kodex.shared.util import new_id, truncate_middle
from kodex.tools.base import ToolResult

SUCCESS = ("completed", "integrated")
REPORT_CHARS = 2500


@dataclass
class TaskSpec:
    key: str
    role: str
    title: str
    objective: str
    expected_output: str = ""
    context: str = ""
    files: list[str] = field(default_factory=list)
    completion_criteria: str = ""
    depends_on: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TaskSpec":
        return cls(key=d["id"], role=d["role"], title=d["title"], objective=d["objective"],
                   expected_output=d.get("expected_output", ""), context=d.get("context", ""),
                   files=[_norm(f) for f in d.get("files", [])], completion_criteria=d.get("completion_criteria", ""),
                   depends_on=list(dict.fromkeys(d.get("depends_on", []))))

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _norm(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


class GraphError(ValueError):
    pass


def validate(specs: list[TaskSpec], *, max_tasks: int, read_only: bool) -> None:
    if len(specs) > max_tasks:
        raise GraphError(f"Too many tasks ({len(specs)}); the limit per delegation is {max_tasks}. Split the work "
                         "into stages.")
    keys = [s.key for s in specs]
    dup = {k for k in keys if keys.count(k) > 1}
    if dup:
        raise GraphError(f"Task ids must be unique: {', '.join(sorted(dup))}")
    for s in specs:
        if s.role not in ROLES or s.role == "orchestrator":
            raise GraphError(f"Task {s.key}: unknown role '{s.role}'")
        if read_only and s.role in WRITER_ROLES:
            raise GraphError(f"Task {s.key}: the session is read-only, so only analyst, planner and reviewer tasks "
                             "can be delegated")
        for d in s.depends_on:
            if d == s.key or d not in keys:
                raise GraphError(f"Task {s.key}: depends_on '{d}' is not another task in this delegation")
        for f in s.files:
            if not f or f.startswith("/") or ":" in f[:3] or ".." in f.split("/"):
                raise GraphError(f"Task {s.key}: '{f}' must be a path inside the workspace")
    order = _topo(specs)
    if order is None:
        raise GraphError("The tasks' depends_on lists form a cycle")


def _topo(specs: list[TaskSpec]) -> list[str] | None:
    deps = {s.key: set(s.depends_on) for s in specs}
    order: list[str] = []
    while deps:
        ready = [k for k, d in deps.items() if not d]
        if not ready:
            return None
        for k in ready:
            order.append(k)
            del deps[k]
        for d in deps.values():
            d.difference_update(ready)
    return order


def _reachable(specs: dict[str, TaskSpec], src: str, dst: str) -> bool:
    stack, seen = [src], set()
    while stack:
        k = stack.pop()
        if k == dst:
            return True
        if k not in seen:
            seen.add(k)
            stack.extend(specs[k].depends_on)
    return False


def _overlap(a: list[str], b: list[str]) -> set[str]:
    out = set()
    for x in a:
        for y in b:
            if x == y or y.startswith(x + "/") or x.startswith(y + "/"):
                out.add(x if len(x) <= len(y) else y)
    return out


def serialize_overlaps(specs: list[TaskSpec]) -> list[str]:
    """Writers that declare overlapping files and could run concurrently are ordered (later waits for earlier)."""
    by_key = {s.key: s for s in specs}
    notes = []
    writers = [s for s in specs if s.role in WRITER_ROLES and s.files]
    for i, a in enumerate(writers):
        for b in writers[i + 1:]:
            shared = _overlap(a.files, b.files)
            if shared and not _reachable(by_key, a.key, b.key) and not _reachable(by_key, b.key, a.key):
                b.depends_on.append(a.key)
                notes.append(f"{b.key} will run after {a.key}: both change {', '.join(sorted(shared))}")
    return notes


# --------------------------------------------------------------------------- child agents
class IsolatedPolicy(PolicyEngine):
    """Policy for an agent working in a disposable worktree: file edits there are allowed (the user approves the
    merged patch instead); commands keep the normal rules, because they can reach beyond the copy."""

    def evaluate(self, action: Action) -> PolicyResult:
        if action.kind in (ActionKind.WRITE, ActionKind.DELETE) and self.profile != PermissionProfile.READ_ONLY:
            return PolicyResult(Decision.ALLOW, "edit inside the agent's isolated copy")
        return super().evaluate(action)


class RecordingTracker:
    """The parent's change tracker, recording which files this agent wrote (shared-workspace agents)."""

    def __init__(self, inner: ChangeTracker):
        self._inner = inner
        self.touched: set[str] = set()

    def before_write(self, rel: str) -> None:
        self.touched.add(rel)
        self._inner.before_write(rel)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ChildAgent(Session):
    uses_semantic_search = False

    def __init__(self, parent: Session, record, *, task: dict[str, Any], spec: TaskSpec, root: Path, isolated: bool):
        cfg = parent.config.model_copy(deep=True)
        limits = cfg.team.agents.get(spec.role)
        if limits and limits.max_steps:
            cfg.execution.max_steps = limits.max_steps
        role = ROLES[spec.role]
        if role.read_only:
            cfg.execution.permission_profile = PermissionProfile.READ_ONLY
        model = parent.config.agent_routes.get(spec.role) or parent.model_override
        super().__init__(parent.runtime, Workspace(root), record, approver=parent.approver, model_override=model,
                         config=cfg)
        self.parent = parent
        self.task_id = task["id"]
        self.spec = spec
        self.isolated = isolated
        self.can_delegate = False
        self.use_mcp = False
        # Agents in temporary worktrees keep their symbol index in memory and skip language servers.
        from kodex.context.symbols import SymbolIndex
        self.ctx.lsp = None
        self.ctx.index = SymbolIndex(self.workspace.root, self.scanner, db_path=Path(":memory:"))
        self.team = False
        self.token_limit = limits.max_tokens if limits else None
        self.redact = parent.redact
        self.policy = (IsolatedPolicy if isolated else PolicyEngine)(self.config.execution, is_root=running_as_admin(),
                                                                     privacy=self.config.privacy)
        self.policy.session_grants = parent.policy.session_grants  # "allow for this session" spans the team
        if not isolated:
            self.tracker = RecordingTracker(parent.tracker)  # type: ignore[assignment]
            self.ctx.tracker = self.tracker  # type: ignore[assignment]
        self.ctx.redact = parent.redact

    _cancel_requested = False

    def cancel(self) -> None:
        # Only this agent: its own pending approval is withdrawn by the cancellation race in request_approval;
        # the shared approver's other questions (from sibling agents) stay open.
        self._cancel_requested = True
        self.cancel_event.set()

    def _reset_cancel(self) -> None:
        # A child runs once. It is registered before run() starts, so a cancel that arrives in between (its own or
        # the team's) must survive the reset at the start of the run.
        if not (self._cancel_requested or self.parent.cancel_event.is_set()):
            self.cancel_event.clear()

    async def emit(self, type_: EventType, data: dict[str, Any] | None = None) -> None:
        await self.parent.bus.publish(Event(type=type_, session_id=self.parent.id, turn_id=self.turn_id,
                                            agent=self.spec.role, data={**(data or {}), "task_id": self.task_id}))

    async def request_approval(self, req: ApprovalRequest):  # type: ignore[override]
        req.details = {**req.details, "agent": self.spec.title, "role": self.spec.role, "task_id": self.task_id,
                       "isolated": self.isolated}
        return await super().request_approval(req)

    def _system_prompt(self, role, tool_names):  # type: ignore[override]
        return self._base_system_prompt(role, tool_names) + "\n\n" + assignment_prompt(
            key=self.spec.key, title=self.spec.title, isolated=self.isolated,
            files=self.spec.files if self.spec.role in WRITER_ROLES else [])


# --------------------------------------------------------------------------- runner
class TeamRunner:
    def __init__(self, parent: Session):
        self.p = parent
        self.store = parent.store
        self.rows: dict[str, dict[str, Any]] = {}  # key -> task row (kept in sync with the store)
        self.specs: dict[str, TaskSpec] = {}

    # -- bookkeeping -------------------------------------------------------------------------------------------
    def _update(self, key: str, **fields: Any) -> None:
        row = self.rows[key]
        self.store.update_task(row["id"], **fields)
        row.update(fields)

    def view(self, key: str) -> dict[str, Any]:
        r = self.rows[key]
        return {"id": r["id"], "key": key, "graph_id": r["graph_id"], "role": r["role"], "title": r["title"],
                "status": r["status"], "spec": r["spec"], "isolation": r.get("isolation"),
                "child_session_id": r.get("child_session_id"), "started_at": r.get("started_at"),
                "finished_at": r.get("finished_at"), "result": r.get("result") or {},
                "patch": truncate_middle(r.get("patch") or "", 40_000)}

    async def _publish(self, key: str) -> None:
        await self.p.emit(EventType.TASK_UPDATED, {"task": self.view(key)})

    async def _finish(self, key: str, status: str, **result: Any) -> None:
        self._update(key, status=status, finished_at=time.time(),
                     result={**(self.rows[key].get("result") or {}), **result})
        await self._publish(key)

    # -- entry point ---------------------------------------------------------------------------------------------
    async def run(self, raw: list[dict[str, Any]]) -> ToolResult:
        p = self.p
        specs = [TaskSpec.from_dict(d) for d in raw]
        try:
            validate(specs, max_tasks=p.config.team.max_tasks_per_delegation,
                     read_only=p.config.execution.permission_profile == PermissionProfile.READ_ONLY)
        except GraphError as e:
            return ToolResult.error(f"Delegation rejected: {e}", kind="invalid")
        notes = serialize_overlaps(specs)
        graph_id = new_id("grf_")
        for s in specs:
            self.specs[s.key] = s
            self.rows[s.key] = self.store.create_task(p.id, graph_id, s.key, s.role, s.title, s.to_dict())
        await p.emit(EventType.TASK_GRAPH, {"graph_id": graph_id, "notes": notes,
                                            "tasks": [self.view(k) for k in self.rows]})
        for n in notes:
            await p.emit(EventType.WARNING, {"message": f"Ordering tasks to avoid overlapping edits: {n}"})

        sem = asyncio.Semaphore(max(1, p.config.execution.max_parallel_agents))
        pending = [s.key for s in specs]
        running: dict[str, asyncio.Task[None]] = {}
        while pending or running:
            for key in list(pending):
                if p.cancel_event.is_set():
                    pending.remove(key)
                    await self._finish(key, "cancelled", error="Cancelled before it started")
                    continue
                deps = [self.rows[d]["status"] for d in self.specs[key].depends_on]
                if any(st not in SUCCESS and st not in ("pending", "running", "integrating") for st in deps):
                    pending.remove(key)
                    failed = [d for d in self.specs[key].depends_on if self.rows[d]["status"] not in SUCCESS]
                    await self._finish(key, "skipped", error=f"Skipped because {', '.join(failed)} did not succeed")
                elif all(st in SUCCESS for st in deps):
                    pending.remove(key)
                    running[key] = asyncio.ensure_future(self._run_task(key, sem))
            if not running:
                break
            done, _ = await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
            for key in [k for k, t in running.items() if t in done]:
                task = running.pop(key)
                if task.exception() is not None:  # defensive: a bug must not leave the graph hanging
                    await self._finish(key, "failed", error=f"Internal error: {task.exception()}")
        return self._report()

    # -- one task ------------------------------------------------------------------------------------------------
    async def _run_task(self, key: str, sem: asyncio.Semaphore) -> None:
        p, spec = self.p, self.specs[key]
        async with sem:
            if p.cancel_event.is_set():
                await self._finish(key, "cancelled", error="Cancelled before it started")
                return
            writer = spec.role in WRITER_ROLES
            isolated = (writer and p.git and p.config.team.isolation == "worktree" and spec.role != "tester")
            # Shared-workspace writers take turns; read-only agents don't need the lock.
            lock = p.team_lock if writer and not isolated else contextlib.nullcontext()
            async with lock:  # type: ignore[attr-defined]
                await self._execute(key, spec, isolated)

    async def _execute(self, key: str, spec: TaskSpec, isolated: bool) -> None:
        p = self.p
        row = self.rows[key]
        wt: Worktree | None = None
        started = time.time()
        try:
            if isolated:
                try:
                    wt = await asyncio.to_thread(Worktree.create, p.workspace.root, row["id"])
                except (IsolationError, OSError) as e:
                    await self._finish(key, "failed", error=f"Could not create an isolated copy: {e}")
                    return
                self._update(key, worktree=str(wt.path), base_revision=wt.base)
            record = self.store.create_session(
                str(p.workspace.root), model=None, role=spec.role, parent_id=p.id, title=spec.title,
                permission_profile=p.config.execution.permission_profile.value,
                metadata={"task_id": row["id"], "graph_id": row["graph_id"]})
            self._update(key, status="running", started_at=started, child_session_id=record.id,
                         isolation="worktree" if wt else "shared")
            await self._publish(key)
            child = ChildAgent(p, record, task=row, spec=spec, root=wt.workspace if wt else p.workspace.root,
                               isolated=wt is not None)
            p.children[row["id"]] = child
            try:
                result, timed_out = await self._run_child(child, spec)
            finally:
                p.children.pop(row["id"], None)
            if not wt:
                # Checks run in the real workspace count for the session; those in an isolated copy ran before the
                # merge, so they are reported per task but don't validate the integrated result.
                p.ctx.validations.extend(child.ctx.validations)
                p.ctx.shell_changed.update(child.ctx.shell_changed)
            info = {"report": result.text, "error": result.error, "steps": result.steps, "tokens": child.tokens_used,
                    "validations": [v.__dict__ for v in result.validations], "seconds": round(time.time() - started, 1)}
            if timed_out or result.status != "completed":
                status = ("timed_out" if timed_out else "cancelled" if result.status == "cancelled" else "failed")
                if wt:  # keep the unfinished work for inspection; never merge it
                    info["changed"] = await asyncio.to_thread(self._file_list, wt)
                    self._update(key, patch=await asyncio.to_thread(self._patch, wt))
                await self._finish(key, status, **info)
                return
            if wt:
                await self._integrate(key, spec, wt, info)
            else:
                touched = sorted(getattr(child.tracker, "touched", set()))
                changes = {c.path: c for c in p.tracker.changes(touched)} if touched else {}
                info["changed"] = [{"path": t, "status": changes[t].status if t in changes else "unchanged",
                                    "adds": changes[t].adds if t in changes else 0,
                                    "dels": changes[t].dels if t in changes else 0} for t in touched]
                info["out_of_scope"] = self._out_of_scope(spec, touched)
                self._update(key, patch=p.tracker.unified_diff(touched) if touched else None)
                await self._finish(key, "completed", **info)
        finally:
            if wt:
                await asyncio.to_thread(wt.remove)

    async def _run_child(self, child: ChildAgent, spec: TaskSpec) -> tuple[TurnResult, bool]:
        limits = self.p.config.team.agents.get(spec.role)
        timeout = (limits.timeout_seconds if limits and limits.timeout_seconds else
                   self.p.config.team.agent_timeout_seconds)
        task = asyncio.ensure_future(child.run(self._prompt(spec), role=spec.role, plan_first=False))
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task in done:
            return task.result(), False
        child.cancel()  # cooperative stop: kills its commands, ends its loop
        done, _ = await asyncio.wait({task}, timeout=30)
        if task not in done:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return TurnResult("cancelled", error=f"Stopped after {timeout:.0f}s"), True
        res = task.result()
        res.error = f"Stopped after the {timeout:.0f}s time limit"
        return res, True

    def _prompt(self, spec: TaskSpec) -> str:
        parts = [f"Objective: {spec.objective}"]
        if spec.expected_output:
            parts.append(f"Expected output: {spec.expected_output}")
        if spec.completion_criteria:
            parts.append(f"Completion criteria: {spec.completion_criteria}")
        if spec.context:
            parts.append(f"Context from the lead agent:\n{spec.context}")
        for d in spec.depends_on:
            r = self.rows[d]
            report = (r.get("result") or {}).get("report") or ""
            files = ", ".join(c["path"] for c in (r.get("result") or {}).get("changed", [])) or "none"
            parts.append(f"Result of task {d} ({r['role']}: {r['title']}), status {r['status']}, files changed: "
                         f"{files}\n{truncate_middle(report, REPORT_CHARS)}")
        return "\n\n".join(parts)

    @staticmethod
    def _out_of_scope(spec: TaskSpec, paths: list[str]) -> list[str]:
        if not spec.files:
            return []
        return [x for x in paths if not any(x == f or x.startswith(f + "/") for f in spec.files)]

    # -- integration ---------------------------------------------------------------------------------------------
    @staticmethod
    def _file_list(wt: Worktree) -> list[dict[str, Any]]:
        return [{"path": rel, "status": {"A": "added", "D": "deleted"}.get(st, "modified")}
                for st, rel in wt.changed_files()]

    @staticmethod
    def _patch(wt: Worktree) -> str:
        out = []
        for _, rel in wt.changed_files():
            out.append(_udiff(wt.base_content(rel), wt.new_content(rel), rel))
        return "".join(out)

    def _plan(self, wt: Worktree, files: list[tuple[str, str]]) -> tuple[list[tuple[str, bytes | None, bytes | None]],
                                                                         list[dict[str, str]]]:
        """[(rel, current, result)] to apply, and conflicts. Nothing is written here."""
        plans, conflicts = [], []
        for _, rel in files:
            try:
                target = self.p.workspace.resolve(rel, for_write=True)
            except Exception as e:  # noqa: BLE001 - outside the workspace or otherwise not writable
                conflicts.append({"path": rel, "reason": str(e)})
                continue
            base, new = wt.base_content(rel), wt.new_content(rel)
            cur = target.read_bytes() if target.is_file() else None
            if cur == new:
                continue
            if cur == base:
                plans.append((rel, cur, new))
            elif None in (cur, base, new) or any(b"\0" in x for x in (cur, base, new) if x):
                conflicts.append({"path": rel, "reason": "changed in the workspace since the task started, and "
                                  "cannot be merged automatically (added, deleted or binary)"})
            else:
                merged, clean = merge3(cur, base, new)  # type: ignore[arg-type]
                if clean:
                    plans.append((rel, cur, merged))
                else:
                    conflicts.append({"path": rel, "reason": "overlapping edits: the same lines were changed in the "
                                      "workspace since the task started"})
        return plans, conflicts

    async def _integrate(self, key: str, spec: TaskSpec, wt: Worktree, info: dict[str, Any]) -> None:
        p = self.p
        files = await asyncio.to_thread(wt.changed_files)
        self._update(key, patch=await asyncio.to_thread(self._patch, wt))
        info["changed"] = await asyncio.to_thread(self._file_list, wt)
        info["out_of_scope"] = self._out_of_scope(spec, [rel for _, rel in files])
        if not files:
            await self._finish(key, "completed", **info)
            return
        self._update(key, status="integrating")
        await self._publish(key)
        async with p.team_lock:
            plans, conflicts = await asyncio.to_thread(self._plan, wt, files)
            if conflicts:
                await self._finish(key, "conflict", conflicts=conflicts, **info)
                return
            if not plans:
                await self._finish(key, "integrated", note="The workspace already had these changes", **info)
                return
            preview = "".join(_udiff(cur, new, rel) for rel, cur, new in plans)
            action = Action(ActionKind.WRITE, tool="integrate", summary=f"Apply changes from {spec.title}",
                            target=", ".join(rel for rel, _, _ in plans))
            decision = p.policy.evaluate(action)
            if decision.decision == Decision.DENY:
                await self._finish(key, "rejected", **{**info, "error": f"Not applied: {decision.reason}"})
                return
            if decision.decision == Decision.ASK:
                d = await p.request_approval(ApprovalRequest(
                    kind="integration", summary=f"Apply changes from {spec.title}", tool="integrate",
                    reason=f"{ROLES[spec.role].title} made these changes in an isolated copy",
                    details={"preview": preview, "files": [rel for rel, _, _ in plans], "agent": spec.title,
                             "role": spec.role, "task_id": self.rows[key]["id"]}))
                if d.choice == ApprovalChoice.APPROVE_SESSION:
                    p.policy.grant_for_session(action)
                if not d.approved:
                    await self._finish(key, "rejected", **{**info, "error": "The user did not apply these changes" +
                                                           (f": {d.message}" if d.message else "")})
                    return
                # The workspace may have changed while waiting for the user: re-plan against it.
                fresh, conflicts = await asyncio.to_thread(self._plan, wt, files)
                if conflicts:
                    await self._finish(key, "conflict", conflicts=conflicts, **info)
                    return
                plans = fresh
            applied = []
            for rel, _, new in plans:
                target = p.workspace.resolve(rel, for_write=True)
                p.tracker.before_write(rel)
                if new is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(new)
                p.tracker.after_write(rel)
                applied.append(rel)
            p.scanner.invalidate()
            await p.emit(EventType.FILE_CHANGED, {"paths": applied, "integrated_from": self.rows[key]["id"]})
            await self._finish(key, "integrated", applied=applied, **info)

    # -- report for the orchestrator -----------------------------------------------------------------------------
    def _report(self) -> ToolResult:
        counts: dict[str, int] = {}
        for r in self.rows.values():
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        lines = ["Delegation finished: " + ", ".join(f"{n} {st}" for st, n in counts.items()) + "."]
        for key, r in self.rows.items():
            res = r.get("result") or {}
            lines += ["", f"## {key}: {r['title']} ({r['role']}): {r['status']}"]
            if res.get("changed"):
                lines.append("Files: " + ", ".join(f"{c['path']} ({c['status']})" for c in res["changed"]))
            if res.get("out_of_scope"):
                lines.append("Outside its declared files: " + ", ".join(res["out_of_scope"]))
            for v in res.get("validations", []):
                where = " (in its isolated copy, before integration)" if r.get("isolation") == "worktree" else ""
                lines.append(f"Validation: {'passed' if v['passed'] else 'FAILED'} `{v['command']}` "
                             f"(exit {v['exit_code']}){where}")
            for c in res.get("conflicts", []):
                lines.append(f"Conflict in {c['path']}: {c['reason']}. Nothing from this task was applied.")
            if res.get("error"):
                lines.append(f"Error: {res['error']}")
            if r["status"] == "rejected":
                lines.append("The user did not apply this task's changes.")
            if res.get("report"):
                lines.append("Report:\n" + truncate_middle(res["report"], REPORT_CHARS))
        ok = all(r["status"] in SUCCESS for r in self.rows.values())
        return ToolResult(ok=ok, content="\n".join(lines),
                          data={"graph_id": next(iter(self.rows.values()))["graph_id"],
                                "tasks": [{"key": k, "status": r["status"]} for k, r in self.rows.items()]})


def _udiff(a: bytes | None, b: bytes | None, rel: str) -> str:
    if (a and b"\0" in a) or (b and b"\0" in b):
        return f"Binary file {rel} changed\n"
    at = (a or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
    bt = (b or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
    lines = difflib.unified_diff(at, bt, fromfile=f"a/{rel}" if a is not None else "/dev/null",
                                 tofile=f"b/{rel}" if b is not None else "/dev/null")
    return "".join(x if x.endswith("\n") else x + "\n" for x in lines)
