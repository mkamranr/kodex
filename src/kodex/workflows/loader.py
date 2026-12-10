"""Workflow templates (spec AGT-11): reusable task graphs for the multi-agent team.

A workflow is a YAML file::

    name: bugfix
    description: Reproduce a bug with a failing test, fix it, then review the fix
    params:                          # optional; {{prompt}} (the user's request) is always available
      area: {description: Package or folder to focus on, default: "."}
    tasks:                           # the same fields as the delegate tool's tasks
      - id: reproduce
        role: tester
        title: Reproduce the bug
        objective: Write a failing test for this problem: {{prompt}}
      - id: fix
        role: implementer
        title: Fix the bug
        objective: Make the failing test pass without breaking others. Problem: {{prompt}}
        depends_on: [reproduce]

Search order (a later source replaces an earlier workflow with the same name): built-in workflows, then
``~/.kodex/workflows``, then ``<repo>/.kodex/workflows``.

Running a workflow runs its graph through the normal delegation path: the same roles, budgets, isolation,
approvals and policy as tasks the lead agent delegates itself. A workflow cannot change permissions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from kodex.shared.util import kodex_home

BUILTIN_DIR = Path(__file__).parent / "builtin"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PARAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
TEXT_FIELDS = ("title", "objective", "expected_output", "context", "completion_criteria")
TASK_FIELDS = {"id", "role", "title", "objective", "expected_output", "context", "files", "completion_criteria",
               "depends_on"}
MAX_FILE_BYTES = 64_000
MAX_TASKS = 32


@dataclass
class Param:
    name: str
    description: str = ""
    default: str | None = None

    @property
    def required(self) -> bool:
        return self.default is None


@dataclass
class Workflow:
    name: str
    description: str
    source: str  # builtin | user | project
    path: Path
    tasks: list[dict[str, Any]]
    params: list[Param] = field(default_factory=list)

    def to_dict(self, *, tasks: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name, "description": self.description, "source": self.source, "path": str(self.path),
            "params": [{"name": p.name, "description": p.description, "default": p.default, "required": p.required}
                       for p in self.params],
            "roles": [t["role"] for t in self.tasks], "task_count": len(self.tasks)}
        if tasks:
            d["tasks"] = self.tasks
        return d


@dataclass
class WorkflowError:
    path: Path
    message: str


def _placeholders(task: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for k in TEXT_FIELDS:
        found |= set(PLACEHOLDER_RE.findall(str(task.get(k) or "")))
    for f in task.get("files") or []:
        found |= set(PLACEHOLDER_RE.findall(str(f)))
    return found


def parse_workflow(path: Path, source: str) -> Workflow:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"invalid YAML: {e}") from None
    if not isinstance(data, dict):
        raise ValueError("expected a mapping with name, description and tasks")
    unknown = sorted(set(data) - {"name", "description", "params", "tasks"})
    if unknown:
        raise ValueError(f"unknown keys: {', '.join(unknown)}")
    name = str(data.get("name") or path.stem)
    if not NAME_RE.match(name):
        raise ValueError(f"invalid name {name!r} (lowercase letters, digits and hyphens)")
    params: list[Param] = []
    raw_params = data.get("params") or {}
    if not isinstance(raw_params, dict):
        raise ValueError("params must be a mapping of name to {description, default}")
    for pname, spec in raw_params.items():
        if not PARAM_RE.match(str(pname)) or pname == "prompt":
            raise ValueError(f"invalid parameter name {pname!r}")
        spec = spec if isinstance(spec, dict) else {"description": str(spec or "")}
        if set(spec) - {"description", "default"}:
            raise ValueError(f"parameter {pname}: only description and default are allowed")
        default = spec.get("default")
        params.append(Param(str(pname), str(spec.get("description") or ""), None if default is None else str(default)))
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("tasks must be a non-empty list")
    if len(tasks) > MAX_TASKS:
        raise ValueError(f"at most {MAX_TASKS} tasks")
    known = {"prompt", *(p.name for p in params)}
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            raise ValueError(f"task {i + 1} must be a mapping")
        bad = sorted(set(t) - TASK_FIELDS)
        if bad:
            raise ValueError(f"task {t.get('id', i + 1)}: unknown keys {', '.join(bad)}")
        missing = [k for k in ("id", "role", "title", "objective") if not t.get(k)]
        if missing:
            raise ValueError(f"task {t.get('id', i + 1)}: missing {', '.join(missing)}")
        undefined = sorted(_placeholders(t) - known)
        if undefined:
            raise ValueError(f"task {t['id']}: undefined placeholder(s) {', '.join(undefined)} "
                             f"(declare them under params)")
    wf = Workflow(name=name, description=str(data.get("description") or "").strip(), source=source, path=path,
                  tasks=[dict(t) for t in tasks], params=params)
    check_graph(render(wf, "x" * 20, {p.name: "x" for p in params}))  # validates the shape with dummy values
    return wf


def check_graph(tasks: list[dict[str, Any]]) -> None:
    """Validate rendered tasks with the delegate tool's own schema and the team's graph rules."""
    from pydantic import ValidationError

    from kodex.tools.delegate import TaskArg
    try:
        specs = [TaskArg.model_validate(t) for t in tasks]
    except ValidationError as e:
        first = e.errors()[0]
        raise ValueError(f"task field {'.'.join(str(x) for x in first['loc'])}: {first['msg']}") from None
    ids = [s.id for s in specs]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids must be unique")
    for s in specs:
        for d in s.depends_on:
            if d not in ids:
                raise ValueError(f"task {s.id} depends on unknown task {d!r}")
    order: list[str] = []
    deps = {s.id: set(s.depends_on) for s in specs}
    while deps:
        ready = [k for k, v in deps.items() if not v - set(order)]
        if not ready:
            raise ValueError(f"dependency cycle among: {', '.join(sorted(deps))}")
        for k in ready:
            order.append(k)
            deps.pop(k)


def render(wf: Workflow, prompt: str, values: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """The workflow's tasks with ``{{prompt}}`` and parameters filled in. Raises ValueError for missing or
    unknown parameters."""
    values = dict(values or {})
    unknown = sorted(set(values) - {p.name for p in wf.params})
    if unknown:
        raise ValueError(f"workflow {wf.name} has no parameter(s) {', '.join(unknown)}")
    for p in wf.params:
        if p.name not in values:
            if p.required:
                raise ValueError(f"workflow {wf.name} needs a value for '{p.name}'"
                                 + (f" ({p.description})" if p.description else ""))
            values[p.name] = p.default or ""
    values["prompt"] = prompt.strip()

    def fill(s: str) -> str:
        return PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), s)

    out = []
    for t in wf.tasks:
        r = {k: v for k, v in t.items()}
        for k in TEXT_FIELDS:
            if isinstance(r.get(k), str):
                r[k] = fill(r[k]).strip()
        if r.get("files"):
            r["files"] = [fill(str(f)) for f in r["files"]]
        r["depends_on"] = list(r.get("depends_on") or [])
        out.append(r)
    return out


def workflow_dirs(workspace: Path | None, *, include_project: bool = True) -> list[tuple[str, Path]]:
    dirs = [("builtin", BUILTIN_DIR), ("user", Path(kodex_home()) / "workflows")]
    if workspace is not None and include_project:
        dirs.append(("project", workspace / ".kodex" / "workflows"))
    return dirs


def discover(workspace: Path | None, *, include_project: bool = True
             ) -> tuple[dict[str, Workflow], list[WorkflowError]]:
    """All workflows by name (later sources override earlier ones) and any files that failed to parse."""
    found: dict[str, Workflow] = {}
    errors: list[WorkflowError] = []
    for source, root in workflow_dirs(workspace, include_project=include_project):
        if not root.is_dir():
            continue
        for p in sorted([*root.glob("*.yaml"), *root.glob("*.yml")]):
            if p.is_symlink():
                errors.append(WorkflowError(p, "symlinked workflows are ignored"))
                continue
            try:
                wf = parse_workflow(p, source)
            except (OSError, ValueError) as e:
                errors.append(WorkflowError(p, str(e)))
                continue
            found[wf.name] = wf
    return found, errors


def resolve(workspace: Path | None, name: str, prompt: str, values: dict[str, str] | None = None, *,
            include_project: bool = True) -> tuple[Workflow, list[dict[str, Any]]]:
    """Find a workflow by name and render it. Raises KeyError (unknown) or ValueError (bad parameters)."""
    found, _ = discover(workspace, include_project=include_project)
    wf = found.get(name)
    if wf is None:
        raise KeyError(f"Unknown workflow {name!r}. Available: {', '.join(sorted(found)) or 'none'}")
    tasks = render(wf, prompt, values)
    check_graph(tasks)
    return wf, tasks
