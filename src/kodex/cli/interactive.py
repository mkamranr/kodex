"""Interactive terminal session: REPL, approval prompts, Ctrl+C cancellation."""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from kodex.agents.roles import ROLES
from kodex.config.models import PermissionProfile
from kodex.runtime.approvals import ApprovalChoice, ApprovalDecision, ApprovalRequest
from kodex.runtime.engine import KodexRuntime, Session, TurnResult
from kodex.shared.util import is_windows

HELP = """\
[bold]Slash commands[/]
  /help               this help
  /diff [path]        show changes Kodex made in this session
  /rollback [path]    undo Kodex's changes (never overwrites your later edits)
  /plan <task>        plan first, ask for approval, then implement
  /role <name>        switch agent role ({roles})
  /model <ref>        switch model for this session
  /permission <p>     switch permission profile: read-only | ask | auto
  /team [on|off]      let the lead agent delegate subtasks to specialist agents
  /skill [name]       list skills, or toggle one on for the following tasks
  /workflow [name] .. list workflow templates, or run one: /workflow bugfix [key=value ...] <task>
  /tasks              delegated tasks in this session and their results
  /status             session, model, permissions
  /sessions           recent sessions for this project
  /new                start a new session
  /exit               quit (Ctrl+D)
Press Ctrl+C while a task runs to cancel it. End a line with \\ to continue on the next line.
"""


async def async_input(prompt: str, console: Console) -> str:
    """Read a line without blocking the event loop, so Ctrl+C can still cancel work."""
    console.print(prompt, end="")
    loop = asyncio.get_running_loop()
    if not is_windows() and sys.stdin.isatty():
        fut: asyncio.Future[str] = loop.create_future()
        fd = sys.stdin.fileno()

        def ready() -> None:
            if not fut.done():
                fut.set_result(sys.stdin.readline())
        loop.add_reader(fd, ready)
        try:
            line = await fut
        finally:
            loop.remove_reader(fd)
        if line == "":
            raise EOFError
        return line.rstrip("\n")
    line = await asyncio.to_thread(sys.stdin.readline)
    if line == "":
        raise EOFError
    return line.rstrip("\r\n")


class TerminalApprover:
    def __init__(self, console: Console):
        self.c = console
        self._lock = asyncio.Lock()  # parallel agents: one question at a time

    async def __call__(self, req: ApprovalRequest) -> ApprovalDecision:
        async with self._lock:
            return await self._ask(req)

    async def _ask(self, req: ApprovalRequest) -> ApprovalDecision:
        self.c.print()
        if req.details.get("agent"):
            where = "in its isolated copy" if req.details.get("isolated") else "in your workspace"
            self.c.print(f"[magenta]{escape(req.details['agent'])}[/] [dim]({req.details.get('role')}, {where})[/]")
        if req.kind == "plan":
            self.c.print(Panel(escape(req.details.get("plan") or "(no plan text)"), title="Proposed plan",
                               border_style="blue", title_align="left"))
            prompt = "[bold blue]Approve plan?[/] [dim]\\[y]es / \\[n]o / or type feedback[/] › "
        else:
            risk = f" [dim]risk: {req.risk}[/]" if req.risk else ""
            self.c.print(f"[bold yellow]Approval needed[/]: {escape(req.summary)}{risk}")
            if req.reason:
                self.c.print(f"  [dim]{escape(req.reason)}[/]")
            preview = req.details.get("preview")
            if preview:
                lines = preview.splitlines()
                shown = "\n".join(lines[:60]) + (f"\n… ({len(lines) - 60} more lines)" if len(lines) > 60 else "")
                self.c.print(Syntax(shown, "diff", theme="ansi_dark", background_color="default"))
            if req.details.get("cwd") and req.details.get("cwd") != ".":
                self.c.print(f"  [dim]cwd: {req.details['cwd']}[/]")
            prompt = ("[bold yellow]Allow?[/] [dim]\\[y]es / \\[a]lways this session / \\[n]o / or type a reason to deny[/] › ")
        while True:
            try:
                ans = (await async_input(prompt, self.c)).strip()
            except EOFError:
                return ApprovalDecision(ApprovalChoice.DENY, "No answer (input closed)")
            low = ans.lower()
            if low in ("y", "yes"):
                return ApprovalDecision(ApprovalChoice.APPROVE)
            if low in ("a", "always") and req.kind != "plan":
                return ApprovalDecision(ApprovalChoice.APPROVE_SESSION)
            if low in ("n", "no"):
                return ApprovalDecision(ApprovalChoice.DENY)
            if ans:
                if req.kind == "plan" and low.startswith(("y ", "yes ")):
                    return ApprovalDecision(ApprovalChoice.APPROVE, ans.split(" ", 1)[1])
                return ApprovalDecision(ApprovalChoice.DENY, ans)


async def run_turn(session: Session, prompt: str, console: Console, **kw) -> TurnResult:
    """Run one task with Ctrl+C mapped to graceful cancellation (second Ctrl+C aborts hard)."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(session.run(prompt, **kw))
    presses = 0

    def on_sigint(*_):
        nonlocal presses
        presses += 1
        if presses == 1:
            loop.call_soon_threadsafe(session.cancel)
            loop.call_soon_threadsafe(lambda: console.print("\n[yellow]Cancelling… (Ctrl+C again to force)[/]"))
        else:
            loop.call_soon_threadsafe(task.cancel)

    previous = signal.signal(signal.SIGINT, on_sigint)
    try:
        return await task
    except asyncio.CancelledError:
        return TurnResult("cancelled", error="Force-cancelled")
    finally:
        signal.signal(signal.SIGINT, previous)


def show_diff(session: Session, console: Console, path: str | None = None) -> None:
    paths = [session.workspace.rel(session.workspace.resolve(path))] if path else None
    changes = session.tracker.changes(paths)
    if not changes:
        console.print("[dim]No changes made by Kodex in this session.[/]")
        return
    for ch in changes:
        notes = []
        if ch.pre_dirty:
            notes.append("file had uncommitted user changes before Kodex; only Kodex's changes are shown")
        if ch.externally_modified:
            notes.append("modified outside Kodex after its last edit")
        console.rule(f"[bold]{ch.path}[/] [green]+{ch.additions}[/] [red]-{ch.deletions}[/]", align="left")
        for n in notes:
            console.print(f"[dim]{n}[/]")
        console.print(Syntax(ch.diff, "diff", theme="ansi_dark", background_color="default"))


def tasks_table(tasks: list[dict]) -> Table | str:
    if not tasks:
        return "[dim]No delegated tasks in this session.[/]"
    t = Table(box=None, padding=(0, 2), show_edge=False)
    for col in ("task", "agent", "status", "files", "after"):
        t.add_column(col, style="dim" if col in ("after",) else None)
    for row in tasks:
        res = row.get("result") or {}
        files = ", ".join(c["path"] for c in res.get("changed", [])) or "-"
        style = {"integrated": "green", "completed": "green", "conflict": "red", "failed": "red",
                 "rejected": "yellow", "cancelled": "yellow", "timed_out": "red"}.get(row["status"], "")
        t.add_row(f"{escape(row['key'])} {escape(row['title'])}", row["role"],
                  f"[{style}]{row['status']}[/]" if style else row["status"], escape(files),
                  ", ".join(row["spec"].get("depends_on", [])) or "-")
    return t


def status_table(session: Session) -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_row("[dim]project[/]", str(session.workspace.root))
    t.add_row("[dim]session[/]", session.id)
    model = session.model_override or session.runtime.gateway.resolve(session.record.role or "orchestrator")
    t.add_row("[dim]model[/]", model)
    t.add_row("[dim]role[/]", session.record.role or "orchestrator")
    t.add_row("[dim]permissions[/]", session.config.execution.permission_profile.value)
    t.add_row("[dim]team[/]", "on: the lead may delegate to specialist agents" if session.team else "off (/team on)")
    if session.git:
        from kodex.tools import git as gitx
        t.add_row("[dim]git[/]", f"{gitx.current_branch(session.workspace.root)} "
                                 f"({len(session.tracker.dirty)} pre-existing uncommitted file(s))")
    return t


def parse_workflow_args(arg: str) -> tuple[str, dict[str, str], str]:
    """'NAME [key=value ...] task text' -> (name, values, task)."""
    import re
    name, _, rest = arg.strip().partition(" ")
    values: dict[str, str] = {}
    words = rest.split(" ")
    while words and re.match(r"^[a-z][a-z0-9_]*=", words[0]):
        k, _, v = words.pop(0).partition("=")
        values[k] = v
    return name, values, " ".join(words).strip()


async def workflow_command(session: Session, arg: str, console: Console, skills: list[str]) -> None:
    from kodex.workflows.loader import discover
    if not arg:
        found, errors = discover(session.workspace.root, include_project=session.config.skills.project_skills)
        for wf in found.values():
            roles = " > ".join(dict.fromkeys(t["role"] for t in wf.tasks))
            console.print(f"  {wf.name:<16} [dim]{wf.source:<8}[/] {escape(wf.description)} [dim]({roles})[/]")
        for e in errors:
            console.print(f"  [red]{escape(str(e.path))}: {escape(e.message)}[/]")
        console.print("[dim]Run one with /workflow <name> [key=value ...] <task>.[/]")
        return
    name, values, task = parse_workflow_args(arg)
    if not task:
        console.print("[red]Describe the task after the workflow name, e.g. /workflow bugfix login fails on empty "
                      "passwords[/]")
        return
    try:
        session.resolve_workflow(name, task, values)
    except (KeyError, ValueError) as e:
        console.print(f"[red]{escape(str(e.args[0] if e.args else e))}[/]")
        return
    await run_turn(session, task, console, skills=skills, workflow=name, workflow_vars=values)


async def repl(runtime: KodexRuntime, workspace: Path, console: Console, *, session_id: str | None, role: str,
               model: str | None, initial_prompt: str | None, plan_first: bool, renderer,
               team: bool | None = None, skills: list[str] | None = None, workflow: str | None = None,
               workflow_vars: dict[str, str] | None = None) -> int:
    approver = TerminalApprover(console)
    session = runtime.open_session(workspace, session_id=session_id, role=role, model=model, approver=approver)
    if team is not None:
        session.set_team(team)
    session.bus.subscribe(renderer)
    console.print(Panel(status_table(session), title="[bold]Kodex[/]", subtitle="/help for commands",
                        border_style="cyan", expand=False, title_align="left"))
    if session_id:
        msgs = runtime.store.load_messages(session.id)
        console.print(f"[dim]Resumed session with {len(msgs)} message(s). Last task: "
                      f"{escape(session.record.title or '-')} [{session.record.status}][/]")
    current_role = role
    current_skills: list[str] = list(skills or [])
    pending = initial_prompt
    if workflow and initial_prompt:
        try:
            session.resolve_workflow(workflow, initial_prompt, workflow_vars)
            await run_turn(session, initial_prompt, console, skills=current_skills, workflow=workflow,
                           workflow_vars=workflow_vars)
        except (KeyError, ValueError) as e:
            console.print(f"[red]{escape(str(e.args[0] if e.args else e))}[/]")
        pending = None
    while True:
        if pending is None:
            try:
                line = await async_input("\n[bold cyan]›[/] ", console)
                while line.endswith("\\"):
                    line = line[:-1] + "\n" + await async_input("[dim]…[/] ", console)
            except (EOFError, KeyboardInterrupt):
                console.print()
                return 0
            pending = line.strip()
        prompt, pending = pending, None
        if not prompt:
            continue
        plan = plan_first
        if prompt.startswith("/"):
            cmd, _, arg = prompt[1:].partition(" ")
            arg = arg.strip()
            if cmd in ("exit", "quit", "q"):
                return 0
            if cmd in ("help", "?"):
                console.print(HELP.format(roles=", ".join(ROLES)))
            elif cmd == "diff":
                show_diff(session, console, arg or None)
            elif cmd == "rollback":
                restored, skipped = await session.rollback([arg] if arg else None)
                console.print(f"[green]Restored:[/] {', '.join(restored) or 'nothing'}")
                if skipped:
                    console.print(f"[yellow]Skipped (changed after Kodex's edit):[/] {', '.join(skipped)}")
            elif cmd == "role":
                if arg not in ROLES:
                    console.print(f"[red]Unknown role.[/] Available: {', '.join(ROLES)}")
                else:
                    current_role = arg
                    console.print(f"Role: [bold]{arg}[/]")
            elif cmd == "model":
                try:
                    session.set_model(arg)
                    console.print(f"Model: [bold]{arg}[/]")
                except Exception as e:  # noqa: BLE001
                    console.print(f"[red]{escape(str(e))}[/]")
            elif cmd == "permission":
                try:
                    session.set_permission_profile(PermissionProfile.parse(arg))
                    runtime.config.execution.permission_profile = session.config.execution.permission_profile
                    console.print(f"Permissions: [bold]{session.config.execution.permission_profile.value}[/]")
                except ValueError as e:
                    console.print(f"[red]{escape(str(e)) if 'admin' in str(e) else 'Use read-only, ask or auto'}[/]")
            elif cmd == "team":
                if arg not in ("", "on", "off"):
                    console.print("[red]Use /team on or /team off[/]")
                else:
                    session.set_team(arg != "off" if arg else not session.team)
                    console.print("Team mode: [bold]" + ("on[/]: the lead agent may delegate subtasks to specialist "
                                  "agents" if session.team else "off[/]: one agent does the whole task"))
            elif cmd == "skill":
                from kodex.skills.loader import discover
                found, _ = discover(session.workspace.root, include_project=session.config.skills.project_skills)
                if not arg:
                    for s_ in found.values():
                        mark = "[green]●[/]" if s_.name in current_skills else "[dim]○[/]"
                        console.print(f"  {mark} {s_.name:<22} [dim]{s_.source:<8}[/] {escape(s_.description)}")
                    console.print("[dim]Skills are also picked automatically by language and keywords.[/]")
                elif arg in current_skills:
                    current_skills.remove(arg)
                    console.print(f"Skill [bold]{escape(arg)}[/] off")
                elif arg in found:
                    current_skills.append(arg)
                    console.print(f"Skill [bold]{escape(arg)}[/] on for the following tasks")
                else:
                    console.print(f"[red]Unknown skill {escape(arg)}[/] (try /skill)")
            elif cmd == "workflow":
                await workflow_command(session, arg, console, current_skills)
            elif cmd == "tasks":
                console.print(tasks_table(runtime.store.list_tasks(session.id)))
            elif cmd == "status":
                console.print(status_table(session))
            elif cmd == "sessions":
                for r in runtime.store.list_sessions(str(session.workspace.root), limit=10):
                    console.print(f"  {r.id}  [dim]{r.status:<10}[/] {escape(r.title or '-')}")
            elif cmd == "new":
                was_team = session.team
                session = runtime.open_session(workspace, role=current_role, model=model, approver=approver)
                session.set_team(was_team)
                session.bus.subscribe(renderer)
                console.print(f"New session {session.id}")
            elif cmd == "plan":
                if arg:
                    await run_turn(session, arg, console, role=current_role, plan_first=True, skills=current_skills)
            else:
                console.print(f"[red]Unknown command /{escape(cmd)}[/] (try /help)")
            continue
        await run_turn(session, prompt, console, role=current_role, plan_first=plan, skills=current_skills)
