"""Terminal rendering of runtime events (Rich) and NDJSON output for automation."""

from __future__ import annotations

import json
import sys
from typing import Any

from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from kodex.shared.events import Event, EventType

MAX_STREAMED_LINES = 60


def tool_label(name: str, args: dict[str, Any]) -> str:
    key = {"read_file": "path", "write_file": "path", "edit_file": "path", "delete_file": "path", "list_dir": "path",
           "search": "pattern", "find_files": "pattern", "run_command": "command", "run_tests": "command",
           "git_diff": "path", "view_changes": "path"}.get(name)
    detail = ""
    if key and args.get(key):
        detail = str(args[key])
        if name == "read_file" and (args.get("start_line", 1) != 1 or args.get("end_line")):
            detail += f":{args.get('start_line', 1)}-{args.get('end_line') or ''}"
        if name == "search" and args.get("path"):
            detail += f" in {args['path']}"
    elif name == "run_tests":
        detail = "project test command"
    detail = detail.replace("\n", " ")
    return f"{name}({detail[:120] + ('…' if len(detail) > 120 else '')})"


class Renderer:
    def __init__(self, console: Console, *, verbose: bool = False, show_reasoning: bool = False):
        self.c = console
        self.verbose = verbose
        self.show_reasoning = show_reasoning
        self.at_line_start = True
        self.streamed_lines = 0
        self.thinking_shown = False
        self.preview_shown = False
        self.tasks: dict[str, str] = {}  # task id -> short label

    def _label(self, task_id: str) -> str:
        return self.tasks.get(task_id, task_id[-6:])

    def _task_event(self, ev: Event) -> None:
        """Activity of a delegated agent: one compact line per tool call, so parallel agents stay readable."""
        t, d = ev.type, ev.data
        tag = f"  [magenta]{escape(self._label(d['task_id']))}[/]"
        if t == EventType.TOOL_CALL:
            self._newline()
            self.c.print(f"{tag} [dim]●[/] {escape(tool_label(d['name'], d.get('arguments') or {}))}")
        elif t == EventType.TOOL_RESULT and not d.get("ok"):
            first = (d.get("content") or "failed").splitlines()[0]
            self.c.print(f"{tag} [red]⎿ {escape(first[:200])}[/]")
        elif t == EventType.TOOL_RESULT and d.get("name") in ("run_command", "run_tests"):
            self.c.print(f"{tag} [green]⎿ exit 0[/]")
        elif t in (EventType.WARNING, EventType.ERROR, EventType.POLICY_DENIED):
            msg = d.get("message") or d.get("reason") or ""
            self.c.print(f"{tag} [yellow]⚠ {escape(msg)}[/]")
        # Streaming text, plans and the agent's own summary are not echoed: its result arrives as task.updated.

    def _task_status(self, task: dict[str, Any]) -> None:
        tag = f"[magenta]{escape(self._label(task['id']))}[/]"
        st, res = task["status"], task.get("result") or {}
        if st == "running":
            where = "isolated copy" if task.get("isolation") == "worktree" else "your workspace"
            self.c.print(f"{tag} [cyan]▶[/] {escape(task['title'])} [dim]({task['role']}, {where})[/]")
        elif st == "integrating":
            self.c.print(f"{tag} [cyan]⇢[/] merging into your workspace")
        elif st in ("integrated", "completed"):
            files = ", ".join(c["path"] for c in res.get("changed", []))
            self.c.print(f"{tag} [green]✔ {st}[/]" + (f" [dim]{escape(files)}[/]" if files else ""))
        elif st == "conflict":
            paths = ", ".join(c["path"] for c in res.get("conflicts", []))
            self.c.print(f"{tag} [red]✖ conflict[/] in {escape(paths)}: nothing from this task was applied")
        elif st != "pending":
            self.c.print(f"{tag} [yellow]■ {st}[/]" + (f" [dim]{escape(res.get('error') or '')}[/]"))

    def _newline(self) -> None:
        if not self.at_line_start:
            self.c.print()
            self.at_line_start = True

    def __call__(self, ev: Event) -> None:
        t, d = ev.type, ev.data
        if d.get("task_id") and t != EventType.APPROVAL_REQUESTED:
            self._task_event(ev)
            return
        if t == EventType.TASK_GRAPH:
            self._newline()
            lines = []
            for task in d.get("tasks", []):
                self.tasks[task["id"]] = task["key"]
                after = task["spec"].get("depends_on") or []
                lines.append(f"[magenta]{escape(task['key'])}[/]  {escape(task['title'])} [dim]({task['role']}"
                             + (f", after {', '.join(after)}" if after else "") + ")[/]")
            self.c.print(Panel("\n".join(lines), title="Delegated tasks", title_align="left", border_style="magenta",
                               expand=False))
            return
        if t == EventType.TASK_UPDATED:
            self._newline()
            self._task_status(d["task"])
            return
        if t == EventType.TURN_STARTED:
            if d.get("role") not in (None, "orchestrator"):
                self.c.print(f"[magenta]▸ {d['role']}[/]")
            self.thinking_shown = False
        elif t == EventType.MESSAGE_DELTA:
            text = d.get("text", "")
            self.c.out(text, end="", highlight=False)
            self.at_line_start = text.endswith("\n")
        elif t == EventType.REASONING_DELTA:
            if self.show_reasoning:
                self.c.print(Text(d.get("text", ""), style="dim italic"), end="")
                self.at_line_start = False
            elif not self.thinking_shown:
                self._newline()
                self.c.print("[dim italic]thinking…[/]")
                self.thinking_shown = True
        elif t == EventType.MESSAGE_COMPLETED:
            self._newline()
        elif t == EventType.TOOL_CALL:
            self._newline()
            self.streamed_lines = 0
            self.preview_shown = False
            self.c.print(f"[cyan]●[/] [bold]{escape(tool_label(d['name'], d.get('arguments') or {}))}[/]")
        elif t == EventType.TOOL_OUTPUT:
            for line in d.get("chunk", "").splitlines():
                self.streamed_lines += 1
                if self.streamed_lines <= MAX_STREAMED_LINES:
                    self.c.print(Text("  │ " + line[:300], style="dim"))
                elif self.streamed_lines == MAX_STREAMED_LINES + 1:
                    self.c.print(Text("  │ … (more output; full result goes to the agent)", style="dim"))
        elif t == EventType.APPROVAL_REQUESTED:
            self.preview_shown = bool((d.get("details") or {}).get("preview"))
        elif t == EventType.TOOL_RESULT:
            self._render_result(d)
        elif t == EventType.PLAN_UPDATED:
            self._newline()
            lines = []
            for s in d.get("steps", []):
                mark = {"completed": "[green]✔[/]", "in_progress": "[yellow]▶[/]"}.get(s["status"], "[dim]○[/]")
                lines.append(f"{mark} {escape(s['step'])}")
            self.c.print(Panel("\n".join(lines) or "(empty)", title="Plan", title_align="left", border_style="blue",
                               expand=False))
        elif t == EventType.POLICY_DENIED:
            self.c.print(f"  [yellow]⊘ blocked: {escape(d.get('reason', ''))}[/]")
        elif t == EventType.SKILLS_SELECTED:
            names = ", ".join(x["name"] for x in d.get("skills", []))
            if names:
                self.c.print(f"[dim]skills: {escape(names)}[/]")
            if d.get("unknown"):
                self.c.print(f"[yellow]⚠ unknown skill(s): {escape(', '.join(d['unknown']))}[/]")
        elif t == EventType.WARNING:
            if self.verbose or "trimmed" not in d.get("message", ""):
                self.c.print(f"[yellow]⚠ {escape(d.get('message', ''))}[/]")
        elif t == EventType.RETRY:
            self.c.print(f"[yellow]↻ {escape(d.get('message', ''))}[/]")
        elif t == EventType.ERROR:
            self._newline()
            self.c.print(f"[red]✖ {escape(d.get('message', ''))}[/]")
        elif t == EventType.CANCELLED:
            self._newline()
            self.c.print("[yellow]■ cancelled[/]")
        elif t == EventType.MODEL_RESPONSE and self.verbose:
            u = d.get("usage") or {}
            self.c.print(f"[dim]  model {d.get('model')} {d.get('seconds')}s finish={d.get('finish_reason')} "
                         f"tokens={u.get('total_tokens', '?')}[/]")
        elif t == EventType.SUMMARY:
            self._newline()
            self.c.print(render_summary(d))

    def _render_result(self, d: dict[str, Any]) -> None:
        data = d.get("data") or {}
        content: str = d.get("content", "")
        if not d.get("ok"):
            first = content.splitlines()[0] if content else "failed"
            if data.get("cancelled"):
                self.c.print("  [yellow]⎿ cancelled[/]")
            elif data.get("exit_code") is not None or data.get("timed_out"):
                status = "timed out" if data.get("timed_out") else f"exit {data.get('exit_code')}"
                self.c.print(f"  [red]⎿ {status}[/] [dim]({data.get('duration')}s)[/]")
            elif data.get("kind") != "denied":
                self.c.print(f"  [red]⎿ {escape(first[:300])}[/]")
            else:
                self.c.print(f"  [yellow]⎿ {escape(first[:300])}[/]")
            return
        name = d.get("name")
        if name in ("edit_file", "write_file") and data.get("diff"):
            self.c.print(f"  [green]⎿ {escape(content.splitlines()[0])}[/]")
            if self.preview_shown:
                return
            diff = data["diff"]
            lines = diff.splitlines()
            if len(lines) > 40:
                diff = "\n".join(lines[:40]) + f"\n… ({len(lines) - 40} more lines; /diff for all)"
            self.c.print(Syntax(diff, "diff", theme="ansi_dark", background_color="default"), style="")
        elif name in ("run_command", "run_tests"):
            self.c.print(f"  [green]⎿ exit 0[/] [dim]({data.get('duration')}s)[/]")
        elif name == "read_file":
            self.c.print(f"  [dim]⎿ {data.get('lines', '?')} lines[/]")
        elif name in ("search", "find_files", "list_dir"):
            self.c.print(f"  [dim]⎿ {data.get('count', 0)} result(s)[/]")
        elif name == "update_plan":
            pass
        else:
            first = content.splitlines()[0] if content else ""
            self.c.print(f"  [dim]⎿ {escape(first[:200])}[/]")


def render_summary(d: dict[str, Any]) -> Panel:
    status = d.get("status", "?")
    vstatus = d.get("validation_status")
    color = {"completed": "green", "cancelled": "yellow", "plan_rejected": "yellow"}.get(status, "red")
    lines: list[str] = []
    title = f"[{color}]{status}[/]"
    if d.get("error"):
        lines.append(f"[red]{escape(d['error'])}[/]")
    changes = d.get("changes") or []
    if changes:
        lines.append("[bold]Files changed by Kodex[/]")
        for c in changes:
            flag = {"added": "[green]A[/]", "deleted": "[red]D[/]"}.get(c["status"], "[yellow]M[/]")
            extra = []
            if c.get("pre_existing_user_changes"):
                extra.append("had your uncommitted changes (preserved)")
            if c.get("externally_modified"):
                extra.append("modified outside Kodex afterwards")
            lines.append(f"  {flag} {escape(c['path'])} [green]+{c['additions']}[/] [red]-{c['deletions']}[/]"
                         + (f" [dim]({'; '.join(extra)})[/]" if extra else ""))
    if d.get("shell_changed_files"):
        lines.append("[bold]Changed by commands[/] [dim](not tracked for rollback)[/]: "
                     + escape(", ".join(d["shell_changed_files"][:15])))
    vals = d.get("validations") or []
    if vals:
        lines.append("[bold]Validation[/]")
        for v in vals:
            ok = "[green]✔ passed[/]" if v["passed"] else ("[red]✖ timed out[/]" if v.get("timed_out")
                                                           else f"[red]✖ failed (exit {v['exit_code']})[/]")
            lines.append(f"  {ok} {v['kind']}: [dim]{escape(v['command'])}[/]"
                         + (f" — {escape(v['summary'])}" if v.get("summary") else ""))
    elif changes:
        lines.append("[yellow]⚠ Not validated: no tests or builds were run for these changes.[/]")
    if vstatus == "failed" and status == "completed":
        title = "[yellow]completed — validation FAILED[/]"
    if changes:
        lines.append("[dim]Review with /diff (or `kodex diff`), undo with /rollback.[/]")
    return Panel(Group(*[Text.from_markup(l) for l in lines]) if lines else Text("No changes."), title=title,
                 title_align="left", border_style=color if vstatus != "failed" else "yellow", expand=False)


class JsonRenderer:
    def __init__(self, stream=sys.stdout, include_deltas: bool = False):
        self.stream = stream
        self.include_deltas = include_deltas

    def __call__(self, ev: Event) -> None:
        if not self.include_deltas and ev.type in (EventType.MESSAGE_DELTA, EventType.REASONING_DELTA,
                                                   EventType.TOOL_OUTPUT):
            return
        self.stream.write(json.dumps(ev.to_json_dict(), default=str) + "\n")
        self.stream.flush()
