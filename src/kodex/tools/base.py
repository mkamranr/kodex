"""Tool contract (spec §7.5): schema, validated arguments, timeout, bounded structured result, audit event."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from kodex.llm_gateway.text_tools import lenient_json
from kodex.llm_gateway.types import ToolCall, ToolSpec
from kodex.runtime.changes import ConflictError
from kodex.security.policy import Action
from kodex.shared.errors import PolicyError, WorkspaceError
from kodex.shared.util import truncate_middle

if TYPE_CHECKING:
    from kodex.config.models import KodexConfig
    from kodex.context.ignore import IgnoreRules
    from kodex.context.scanner import RepoScanner
    from kodex.runtime.changes import ChangeTracker
    from kodex.security.paths import Workspace
    from kodex.security.redaction import Redactor
    from kodex.shared.events import EventType


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class ToolResult:
    content: str
    ok: bool = True
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def error(cls, message: str, **data: Any) -> "ToolResult":
        return cls(f"ERROR: {message}", ok=False, data=data)


class PermissionDenied(PolicyError):
    pass


@dataclass
class Validation:
    kind: str  # test | build | lint
    command: str
    exit_code: int | None
    passed: bool
    duration: float
    timed_out: bool = False
    summary: str = ""


@dataclass
class ToolContext:
    workspace: "Workspace"
    config: "KodexConfig"
    scanner: "RepoScanner"
    rules: "IgnoreRules"
    tracker: "ChangeTracker"
    redact: "Redactor"
    authorize: Callable[[Action], Awaitable[None]]  # raises PermissionDenied
    emit: Callable[["EventType", dict[str, Any]], Awaitable[None]]
    cancel: asyncio.Event
    git: bool = False
    validations: list[Validation] = field(default_factory=list)
    plan: list[dict[str, str]] = field(default_factory=list)
    shell_changed: set[str] = field(default_factory=set)
    files_read: set[str] = field(default_factory=set)
    project_commands: dict[str, str] = field(default_factory=dict)
    # Re-detects project commands now (set by the session): files written during the task, such as a new
    # pyproject.toml or a .venv, change what the test command is.
    commands: Callable[[], dict[str, str]] | None = None
    # Runs a task graph (team mode); set by the session. Returns the tool result for the orchestrator.
    delegate: Callable[[list[dict[str, Any]]], Awaitable["ToolResult"]] | None = None
    # Symbol index (context/symbols.py); created on first use by the navigation tools unless set up front.
    index: Any = None
    # Language servers for this workspace (context/lsp.py LspManager), or None when none are configured.
    lsp: Any = None
    # httpx transport for fetch_url (tests inject an ASGI app); None uses the network.
    http_transport: Any = None
    # Semantic search (context/embeddings.py SemanticSearch) when context.embeddings is enabled, else None.
    embeddings: Any = None

    @property
    def root(self) -> Path:
        return self.workspace.root


class Tool:
    name: ClassVar[str]
    description: ClassVar[str]
    Args: ClassVar[type[ToolArgs]]
    mutating: ClassVar[bool] = False
    timeout: ClassVar[float | None] = 60.0  # None: tool manages its own timeout

    def spec(self) -> ToolSpec:
        schema = _simplify_schema(self.Args.model_json_schema())
        schema.setdefault("properties", {})
        schema["additionalProperties"] = False
        return ToolSpec(self.name, self.description, schema)

    async def run(self, ctx: ToolContext, args: Any) -> ToolResult:  # pragma: no cover - abstract
        raise NotImplementedError


def _simplify_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline $refs, drop titles and collapse Optional unions: local tool parsers prefer flat schemas."""
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(dict(defs[node["$ref"].split("/")[-1]]))
            out = {k: walk(v) for k, v in node.items() if k != "title"}
            any_of = out.get("anyOf")
            if isinstance(any_of, list):
                non_null = [x for x in any_of if x.get("type") != "null"]
                if len(non_null) == 1 and len(any_of) == 2:
                    out.pop("anyOf")
                    out.update(non_null[0])
            return out
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node
    return walk(schema)


class ToolRegistry:
    def __init__(self, tools: list[Tool]):
        self.tools = {t.name: t for t in tools}

    def specs(self, names: list[str] | None = None) -> list[ToolSpec]:
        return [t.spec() for n, t in self.tools.items() if names is None or n in names]

    def subset(self, names: list[str] | None) -> "ToolRegistry":
        return ToolRegistry([t for n, t in self.tools.items() if names is None or n in names])

    async def execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        tool = self.tools.get(call.name)
        if tool is None:
            return ToolResult.error(f"Unknown tool '{call.name}'. Available tools: {', '.join(self.tools)}",
                                    kind="unknown_tool")
        try:
            raw = lenient_json(call.arguments or "{}")
        except (json.JSONDecodeError, ValueError) as e:
            return ToolResult.error(f"Arguments are not valid JSON ({e}). Send a JSON object matching the schema.",
                                    kind="malformed")
        if not isinstance(raw, dict):
            return ToolResult.error("Arguments must be a JSON object.", kind="malformed")
        try:
            args = tool.Args.model_validate(raw)
        except ValidationError as e:
            problems = "; ".join(f"{'.'.join(map(str, x['loc'])) or 'args'}: {x['msg']}" for x in e.errors())
            return ToolResult.error(f"Invalid arguments for {tool.name}: {problems}", kind="malformed")
        start = time.monotonic()
        try:
            if tool.timeout:
                result = await asyncio.wait_for(tool.run(ctx, args), timeout=tool.timeout)
            else:
                result = await tool.run(ctx, args)
        except PermissionDenied as e:
            result = ToolResult.error(f"Permission denied: {e}", kind="denied")
        except WorkspaceError as e:
            result = ToolResult.error(str(e), kind="workspace")
        except ConflictError as e:
            result = ToolResult.error(str(e), kind="conflict")
        except asyncio.TimeoutError:
            result = ToolResult.error(f"{tool.name} timed out after {tool.timeout}s", kind="timeout")
        except (OSError, UnicodeError, ValueError) as e:
            result = ToolResult.error(f"{type(e).__name__}: {e}", kind="exception")
        result.data.setdefault("duration", round(time.monotonic() - start, 3))
        result.content = truncate_middle(ctx.redact(result.content), ctx.config.execution.max_output_chars)
        return result
