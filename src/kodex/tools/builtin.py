"""Built-in workspace tools."""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Literal

from pydantic import Field

from kodex.context.ignore import is_secret_name
from kodex.context.search import search as lexical_search
from kodex.security.commands import Risk, assess_command
from kodex.security.policy import Action, ActionKind
from kodex.shared.events import EventType
from kodex.tools import git as gitx
from kodex.tools.base import Tool, ToolArgs, ToolContext, ToolResult, Validation
from kodex.tools.shell import (ContainerError, container_argv, container_runtime, kill_container, run_process,
                               scrubbed_env)

# --------------------------------------------------------------------------- read

class ListDir(Tool):
    name = "list_dir"
    description = "List files and directories (ignore-aware) under a workspace path."

    class Args(ToolArgs):
        path: str = Field(".", description="Directory relative to the workspace root")
        depth: int = Field(2, ge=1, le=6, description="How many levels to descend")

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        base = ctx.workspace.resolve(a.path)
        if not base.is_dir():
            return ToolResult.error(f"{a.path} is not a directory")
        rel_base = ctx.workspace.rel(base)
        prefix = "" if rel_base == "." else rel_base + "/"
        files = ctx.scanner.scan()
        tree: dict[str, int] = {}
        listed: list[str] = []
        for rel in files:
            if prefix and not rel.startswith(prefix):
                continue
            sub = rel[len(prefix):]
            parts = sub.split("/")
            if len(parts) <= a.depth:
                listed.append(sub)
            else:
                d = "/".join(parts[: a.depth]) + "/"
                tree[d] = tree.get(d, 0) + 1
        dirs = sorted({"/".join(p.split("/")[:i]) + "/" for p in listed for i in range(1, len(p.split("/")))})
        lines = sorted(set(listed) | set(dirs) | {f"{d} ({n} more files)" for d, n in tree.items()})
        if len(lines) > 500:
            lines = lines[:500] + [f"... {len(lines) - 500} more entries (narrow the path)"]
        if not files:
            return ToolResult(EMPTY_WORKSPACE, data={"count": 0})
        return ToolResult("\n".join(lines) or "(empty or fully ignored)", data={"count": len(listed)})


class ReadFile(Tool):
    name = "read_file"
    description = ("Read a text file with line numbers. Use start_line/end_line for large files. "
                   "You must read a file before editing it.")

    class Args(ToolArgs):
        path: str
        start_line: int = Field(1, ge=1)
        end_line: int | None = Field(None, ge=1, description="Inclusive; default reads up to the line limit")

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        p = ctx.workspace.resolve(a.path)
        rel = ctx.workspace.rel(p)
        if not p.is_file():
            return ToolResult.error(f"File not found: {a.path}")
        reason = ctx.rules.exclusion_reason(p)
        if reason == "sensitive":
            await ctx.authorize(Action(ActionKind.READ_SENSITIVE, self.name, f"Read sensitive file {rel}", target=rel))
        elif reason:
            return ToolResult.error(f"{rel} is excluded from context ({reason}).")
        data = p.read_bytes()
        ctx.tracker.observe(rel, data)
        ctx.files_read.add(rel)
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        limit = ctx.config.context.max_read_lines
        start = a.start_line
        end = min(a.end_line or (start + limit - 1), len(lines), start + limit - 1)
        if start > max(len(lines), 1):
            return ToolResult.error(f"start_line {start} is past the end of {rel} ({len(lines)} lines)")
        width = len(str(end))
        body = "\n".join(f"{i:>{width}}\t{lines[i - 1][:2000]}" for i in range(start, end + 1))
        note = ""
        if end < len(lines):
            note = f"\n[showing lines {start}-{end} of {len(lines)}; use start_line={end + 1} to continue]"
        return ToolResult((body or "(empty file)") + note, data={"path": rel, "lines": len(lines)})


class Search(Tool):
    name = "search"
    description = "Search file contents across the workspace (ripgrep-style regex). Returns path:line: text."
    timeout = 60

    class Args(ToolArgs):
        pattern: str = Field(..., min_length=1)
        path: str = Field("", description="Limit to this directory or file")
        glob: str | None = Field(None, description="File glob filter, e.g. *.py or src/**/*.ts")
        regex: bool = True
        case_sensitive: bool = False
        max_results: int = Field(100, ge=1, le=500)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if a.path:
            ctx.workspace.resolve(a.path)
        if a.regex:
            try:
                re.compile(a.pattern)
            except re.error as e:
                return ToolResult.error(f"Invalid regex: {e}. Set regex=false for a literal search.")
        import asyncio
        res = await asyncio.to_thread(lexical_search, ctx.scanner, a.pattern, path=a.path, glob=a.glob,
                                      regex=a.regex, case_sensitive=a.case_sensitive, max_results=a.max_results)
        if not res.hits:
            return ToolResult("No matches.", data={"count": 0})
        out = "\n".join(f"{h.path}:{h.line}: {h.text}" for h in res.hits)
        if res.truncated:
            out += f"\n[results truncated at {a.max_results}; refine the pattern or path]"
        return ToolResult(out, data={"count": len(res.hits), "engine": res.engine})


EMPTY_WORKSPACE = ("The workspace is empty: this is a new project. There is nothing to explore; "
                   "create the project's files with write_file.")


class FindFiles(Tool):
    name = "find_files"
    description = "Find files by glob pattern (e.g. **/*.csproj, src/**/test_*.py, *Controller*)."

    class Args(ToolArgs):
        pattern: str
        max_results: int = Field(200, ge=1, le=1000)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        pat = a.pattern
        out = []
        for rel in sorted(ctx.scanner.scan()):
            name = rel.rsplit("/", 1)[-1]
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) or \
                    (pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:])):
                out.append(rel)
                if len(out) >= a.max_results:
                    break
        if not out and not ctx.scanner.scan():
            return ToolResult(EMPTY_WORKSPACE, data={"count": 0})
        return ToolResult("\n".join(out) or "No files matched.", data={"count": len(out)})


class RepoMapTool(Tool):
    name = "repo_map"
    description = "Summarise the repository: languages, manifests, entry points, tests, top-level layout, commands."

    class Args(ToolArgs):
        refresh: bool = False

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if a.refresh:
            ctx.scanner.scan(refresh=True)
        text = ctx.scanner.repo_map().render(40)
        from kodex.context.symbols import index_path
        if ctx.index is not None or index_path(ctx.root).is_file():  # only once an index exists: building one is slow
            from kodex.tools.navigation import get_index
            import asyncio
            idx = await get_index(ctx)
            top = await asyncio.to_thread(idx.top_symbols, 15)
            if top:
                text += "\nKey types: " +", ".join(f"{s.name} ({s.path}:{s.line})" for s in top)
        return ToolResult(text)


# -------------------------------------------------------------------------- write

def _ensure_not_secret(rel: str) -> None:
    if is_secret_name(rel.rsplit("/", 1)[-1]):
        from kodex.tools.base import PermissionDenied
        raise PermissionDenied(f"{rel} looks like a secrets/credentials file; Kodex does not modify those")


class WriteFile(Tool):
    name = "write_file"
    description = ("Create a new file, or fully replace an existing file you have already read. "
                   "Prefer edit_file for changes to existing files.")
    mutating = True

    class Args(ToolArgs):
        path: str
        content: str

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        p = ctx.workspace.resolve(a.path, for_write=True)
        rel = ctx.workspace.rel(p)
        _ensure_not_secret(rel)
        if p.is_dir():
            return ToolResult.error(f"{rel} is a directory")
        exists = p.exists()
        ctx.tracker.check_can_modify(rel)
        preview = _preview_new(a.content) if not exists else \
            _preview_diff(p.read_text(encoding="utf-8", errors="replace"), a.content, rel)
        await ctx.authorize(Action(ActionKind.WRITE, self.name, f"{'Overwrite' if exists else 'Create'} {rel}",
                                   target=rel, details={"preview": preview}))
        ctx.tracker.before_write(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        content = _match_newlines(p, a.content) if exists else a.content
        p.write_text(content, encoding="utf-8", newline="")
        ctx.tracker.after_write(rel)
        ctx.scanner.invalidate(rel)
        await ctx.emit(EventType.FILE_CHANGED, {"path": rel, "change": "modified" if exists else "added"})
        n = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        return ToolResult(f"{'Updated' if exists else 'Created'} {rel} ({n} lines).",
                          data={"path": rel, "diff": preview, "created": not exists})


class EditFile(Tool):
    name = "edit_file"
    description = ("Replace an exact snippet in a file you have read. old_text must match the file exactly "
                   "(including indentation) and be unique unless replace_all is true. Include enough surrounding "
                   "lines to make it unique.")
    mutating = True

    class Args(ToolArgs):
        path: str
        old_text: str = Field(..., min_length=1)
        new_text: str
        replace_all: bool = False

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        p = ctx.workspace.resolve(a.path, for_write=True)
        rel = ctx.workspace.rel(p)
        _ensure_not_secret(rel)
        if not p.is_file():
            return ToolResult.error(f"File not found: {rel}. Use write_file to create files.")
        ctx.tracker.check_can_modify(rel)
        raw = p.read_bytes().decode("utf-8", errors="replace")
        crlf = "\r\n" in raw
        text = raw.replace("\r\n", "\n") if crlf else raw
        old = a.old_text.replace("\r\n", "\n")
        new = a.new_text.replace("\r\n", "\n")
        count = text.count(old)
        if count == 0:
            hint = _near_match_hint(text, old)
            return ToolResult.error(f"old_text not found in {rel}.{hint} Re-read the file and copy the text exactly.")
        if count > 1 and not a.replace_all:
            lines = [text[: m.start()].count("\n") + 1 for m in re.finditer(re.escape(old), text)]
            return ToolResult.error(f"old_text occurs {count} times in {rel} (lines {lines[:10]}). Add more context "
                                    "to make it unique or set replace_all=true.")
        updated = text.replace(old, new) if a.replace_all else text.replace(old, new, 1)
        if updated == text:
            return ToolResult.error("new_text is identical to old_text; nothing to change.", kind="noop")
        preview = _preview_diff(text, updated, rel)
        await ctx.authorize(Action(ActionKind.WRITE, self.name, f"Edit {rel}", target=rel, details={"preview": preview}))
        ctx.tracker.before_write(rel)
        p.write_bytes((updated.replace("\n", "\r\n") if crlf else updated).encode("utf-8"))
        ctx.tracker.after_write(rel)
        ctx.scanner.invalidate(rel)
        await ctx.emit(EventType.FILE_CHANGED, {"path": rel, "change": "modified"})
        line = text[: text.find(old)].count("\n") + 1
        return ToolResult(f"Edited {rel} ({count if a.replace_all else 1} replacement(s), starting at line {line}).",
                          data={"path": rel, "diff": preview})


class DeleteFile(Tool):
    name = "delete_file"
    description = "Delete a single file in the workspace (always requires approval; reversible via rollback)."
    mutating = True

    class Args(ToolArgs):
        path: str

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        p = ctx.workspace.resolve(a.path, for_write=True)
        rel = ctx.workspace.rel(p)
        if not p.is_file():
            return ToolResult.error(f"Not a file: {rel}")
        if rel not in ctx.tracker.known:
            ctx.tracker.observe(rel, p.read_bytes())
        ctx.tracker.check_can_modify(rel)
        await ctx.authorize(Action(ActionKind.DELETE, self.name, f"Delete {rel}", target=rel))
        ctx.tracker.before_write(rel)
        p.unlink()
        ctx.tracker.after_write(rel)
        ctx.scanner.invalidate(rel)
        await ctx.emit(EventType.FILE_CHANGED, {"path": rel, "change": "deleted"})
        return ToolResult(f"Deleted {rel}.", data={"path": rel})


# -------------------------------------------------------------------------- shell

VALIDATION_PATTERNS = [
    ("test", re.compile(r"\b(pytest|py\.test|tox|nox|jest|vitest|mocha|phpunit|rspec|ctest)\b|"
                        r"\b(npm|yarn|pnpm|bun)\s+(run\s+)?test\b|\bdotnet\s+test\b|\bgo\s+test\b|\bcargo\s+test\b|"
                        r"\bmvnw?\s+(-\S+\s+)*(test|verify)\b|\bgradlew?\s+(\S+\s+)*test\b|\bmake\s+(test|check)\b|"
                        r"-m\s+(pytest|unittest)\b")),
    ("build", re.compile(r"\bdotnet\s+build\b|\b(npm|yarn|pnpm)\s+(run\s+)?build\b|\bgo\s+build\b|\bcargo\s+(build|check)\b|"
                         r"\btsc\b|\bmsbuild\b|\bmvnw?\s+(-\S+\s+)*(compile|package)\b|\bmake\b|\bgradlew?\s+(\S+\s+)*build\b")),
    ("lint", re.compile(r"\b(ruff|flake8|pylint|mypy|pyright|eslint|golangci-lint|clippy)\b|\b(npm|yarn|pnpm)\s+(run\s+)?lint\b")),
]


def validation_kind(command: str, project: dict[str, str]) -> str | None:
    for kind, cmd in project.items():
        if cmd and command.strip() == cmd.strip():
            return kind
    for kind, rx in VALIDATION_PATTERNS:
        if rx.search(command):
            return kind
    return None


def _snapshot_tree(ctx: ToolContext) -> dict[str, tuple[int, float]]:
    return {rel: (e.size, e.mtime) for rel, e in ctx.scanner.scan(refresh=True).items()}


async def _execute_command(ctx: ToolContext, tool: str, command: str, cwd: str, timeout: float | None,
                           kind_hint: str | None = None) -> ToolResult:
    wd = ctx.workspace.resolve(cwd or ".")
    if not wd.is_dir():
        return ToolResult.error(f"cwd {cwd} is not a directory")
    assessment = assess_command(command)
    ex = ctx.config.execution
    # The command policy is the same in a container: isolation is defence in depth, never a reason to allow more.
    await ctx.authorize(Action(ActionKind.SHELL, tool, f"Run: {command}", command=command, assessment=assessment,
                               details={"cwd": ctx.workspace.rel(wd), "risk": assessment.label,
                                        "reasons": assessment.reasons, "sandbox": ex.sandbox}))
    argv: list[str] | None = None
    prefix: list[str] = []
    name = ""
    env = scrubbed_env(ex.pass_env)
    if ex.sandbox == "container":
        try:
            prefix = container_runtime(ex.container.runtime)
        except ContainerError as e:
            return ToolResult.error(str(e), kind="sandbox")
        import uuid
        name = f"kodex-{uuid.uuid4().hex[:12]}"
        argv = container_argv(prefix, ex.container, ctx.root, wd, command, name, ex.pass_env)
    before = _snapshot_tree(ctx) if assessment.risk > Risk.READ else None
    limit = min(timeout or ctx.config.execution.shell_timeout_seconds, max(ctx.config.execution.shell_timeout_seconds,
                                                                           timeout or 0), 3600)

    async def on_output(chunk: str) -> None:
        await ctx.emit(EventType.TOOL_OUTPUT, {"tool": tool, "chunk": ctx.redact(chunk)})

    res = None
    try:
        res = await run_process(command, wd, timeout=limit, max_output_chars=ex.max_output_chars, shell=ex.shell,
                                env=env, cancel=ctx.cancel, on_output=on_output, argv=argv)
    finally:
        if name and (res is None or res.timed_out or res.cancelled):
            await kill_container(prefix, name, env)
    changed: list[str] = []
    if before is not None:
        after = _snapshot_tree(ctx)
        changed = sorted(r for r in set(before) | set(after) if before.get(r) != after.get(r))
        ctx.shell_changed.update(changed)
    kind = kind_hint or validation_kind(command, ctx.project_commands)
    status = "timed out" if res.timed_out else "cancelled" if res.cancelled else f"exit code {res.exit_code}"
    if kind:
        ctx.validations.append(Validation(kind, command, res.exit_code, res.ok, res.duration, res.timed_out,
                                          _last_meaningful_line(res.output)))
    where = f"; container {ex.container.image}" if name else ""
    header = f"$ {command}\n[{status}; {res.duration}s{where}{'; output truncated' if res.truncated else ''}]"
    footer = f"\n[files changed by this command: {', '.join(changed[:20])}]" if changed else ""
    return ToolResult(f"{header}\n{res.output.rstrip()}{footer}", ok=res.ok,
                      data={"command": command, "exit_code": res.exit_code, "timed_out": res.timed_out,
                            "cancelled": res.cancelled, "duration": res.duration, "risk": assessment.label,
                            "validation": kind, "changed_files": changed, "sandbox": ex.sandbox})


def _last_meaningful_line(output: str) -> str:
    for line in reversed(output.strip().splitlines()):
        if line.strip() and not set(line.strip()) <= set("=-_*"):
            return line.strip()[:200]
    return ""


class RunCommand(Tool):
    name = "run_command"
    description = ("Run a shell command in the workspace (non-interactive; stdin is closed). Commands are subject to "
                   "the permission policy. Use for builds, tests, linters and inspection. Do not use for reading or "
                   "editing files when a dedicated tool exists.")
    timeout = None

    class Args(ToolArgs):
        command: str = Field(..., min_length=1)
        cwd: str = Field(".", description="Working directory relative to the workspace root")
        timeout_seconds: float | None = Field(None, gt=0, le=3600)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        return await _execute_command(ctx, self.name, a.command, a.cwd, a.timeout_seconds)


class RunTests(Tool):
    name = "run_tests"
    description = ("Run the project's test command (from KODEX.md/.kodex config or auto-detected), optionally with "
                   "a narrower command, e.g. 'python -m pytest tests/test_api.py -q'. Results are recorded as "
                   "validation evidence.")
    timeout = None

    class Args(ToolArgs):
        command: str | None = Field(None, description="Override; defaults to the project's test command")
        cwd: str = "."
        timeout_seconds: float | None = Field(None, gt=0, le=3600)

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if ctx.commands is not None:
            ctx.project_commands = ctx.commands()
        cmd = a.command or ctx.project_commands.get("test")
        if not cmd:
            return ToolResult.error("No test command is configured or detected. Pass `command`, or add "
                                    "test_command to .kodex/config.yaml / KODEX.md.")
        return await _execute_command(ctx, self.name, cmd, a.cwd, a.timeout_seconds, kind_hint="test")


# ---------------------------------------------------------------------------- git

class GitStatus(Tool):
    name = "git_status"
    description = "Show git status (branch and changed files)."

    class Args(ToolArgs):
        pass

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if not ctx.git:
            return ToolResult.error("Workspace is not a git repository")
        code, out = gitx.run_git(ctx.root, ["status", "--short", "--branch"])
        return ToolResult(out or "clean", ok=code == 0)


class GitDiff(Tool):
    name = "git_diff"
    description = "Show git diff of the working tree (or staged changes, or against a revision)."

    class Args(ToolArgs):
        path: str | None = None
        staged: bool = False
        revision: str | None = Field(None, description="Compare against this revision, e.g. HEAD~1 or main")
        stat_only: bool = False

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if not ctx.git:
            return ToolResult.error("Workspace is not a git repository")
        args = ["diff", "--no-ext-diff"]
        if a.staged:
            args.append("--cached")
        if a.stat_only:
            args.append("--stat")
        if a.revision:
            if not re.fullmatch(r"[\w./~^@{}-]+", a.revision) or a.revision.startswith("-"):
                return ToolResult.error("Invalid revision")
            args.append(a.revision)
        if a.path:
            args += ["--", ctx.workspace.rel(ctx.workspace.resolve(a.path))]
        code, out = gitx.run_git(ctx.root, args)
        return ToolResult(out or "No differences.", ok=code == 0)


class GitLog(Tool):
    name = "git_log"
    description = "Show recent commits (one line each)."

    class Args(ToolArgs):
        max_count: int = Field(15, ge=1, le=200)
        path: str | None = None

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        if not ctx.git:
            return ToolResult.error("Workspace is not a git repository")
        args = ["log", f"-n{a.max_count}", "--pretty=format:%h %ad %an %s", "--date=short"]
        if a.path:
            args += ["--", ctx.workspace.rel(ctx.workspace.resolve(a.path))]
        code, out = gitx.run_git(ctx.root, args)
        return ToolResult(out or "No commits.", ok=code == 0)


# ------------------------------------------------------------------------ session

class ViewChanges(Tool):
    name = "view_changes"
    description = "Show the unified diff of changes Kodex made in this session (excludes pre-existing user changes)."

    class Args(ToolArgs):
        path: str | None = None

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        paths = [ctx.workspace.rel(ctx.workspace.resolve(a.path))] if a.path else None
        diff = ctx.tracker.unified_diff(paths)
        return ToolResult(diff or "No changes made by Kodex in this session.")


class UpdatePlan(Tool):
    name = "update_plan"
    description = ("Create or update the task plan shown to the user. Send the full list each time; mark exactly one "
                   "step in_progress while working.")

    class Args(ToolArgs):
        steps: list["PlanStep"]
        explanation: str | None = None

    async def run(self, ctx: ToolContext, a: Args) -> ToolResult:
        ctx.plan = [s.model_dump() for s in a.steps]
        await ctx.emit(EventType.PLAN_UPDATED, {"steps": ctx.plan, "explanation": a.explanation})
        return ToolResult("Plan updated.")


class PlanStep(ToolArgs):
    step: str
    status: Literal["pending", "in_progress", "completed"] = "pending"


UpdatePlan.Args.model_rebuild()


# ---------------------------------------------------------------------- helpers

def _preview_new(content: str, max_lines: int = 40) -> str:
    lines = content.splitlines()
    body = "\n".join("+" + l for l in lines[:max_lines])
    return body + (f"\n... ({len(lines) - max_lines} more lines)" if len(lines) > max_lines else "")


def _preview_diff(old: str, new: str, rel: str, max_lines: int = 80) -> str:
    import difflib
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{rel}", f"b/{rel}", n=2, lineterm=""))
    return "\n".join(lines[:max_lines]) + (f"\n... ({len(lines) - max_lines} more diff lines)" if len(lines) > max_lines else "")


def _match_newlines(p, content: str) -> str:
    try:
        if b"\r\n" in p.read_bytes()[:65536] and "\r\n" not in content:
            return content.replace("\n", "\r\n")
    except OSError:
        pass
    return content


def _near_match_hint(text: str, old: str) -> str:
    norm = lambda s: re.sub(r"\s+", " ", s).strip()  # noqa: E731
    target = norm(old)
    first = old.strip().splitlines()[0].strip() if old.strip() else ""
    if target and target in norm(text):
        return " A whitespace-insensitive match exists: check indentation/line breaks."
    if first:
        for i, line in enumerate(text.splitlines(), 1):
            if first in line:
                return f" The first line of old_text appears at line {i}; the following lines differ."
    return ""


def builtin_tools() -> list[Tool]:
    from kodex.tools.navigation import navigation_tools
    from kodex.tools.semantic import SemanticSearchTool
    from kodex.tools.web import FetchUrl
    return [ListDir(), ReadFile(), Search(), FindFiles(), RepoMapTool(), *navigation_tools(), SemanticSearchTool(),
            WriteFile(), EditFile(),
            DeleteFile(), RunCommand(), RunTests(), GitStatus(), GitDiff(), GitLog(), ViewChanges(), UpdatePlan(),
            FetchUrl()]


READ_TOOLS = ["list_dir", "read_file", "search", "find_files", "repo_map", "find_symbol", "outline",
              "find_references", "semantic_search", "git_status", "git_diff", "git_log", "view_changes"]
