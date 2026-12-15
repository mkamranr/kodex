"""Local runtime API (spec §8.2): the desktop app's only way into the runtime.

- Binds to loopback by default; every /api request (except health) needs the
  bearer token. The token reaches the UI via the Tauri shell (in memory) or the
  URL fragment `#token=` (never sent to the server, never logged).
- Host-header allowlist defends against DNS rebinding; CORS is limited to the
  Tauri webview origins (+ explicit KODEX_ALLOWED_ORIGINS).
- Uses exactly the same Session runtime as the CLI.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from kodex import __version__
from kodex.agents.roles import ROLES
from kodex.config.loader import add_model_to_user_config, cap_profile, load_config, set_default_model
from kodex.config.models import PermissionProfile, ProtocolName, ThinkingLevel
from kodex.runtime.approvals import ApprovalChoice, ApprovalDecision, PendingApprovals
from kodex.runtime.changes import ConflictError
from kodex.runtime.engine import KodexRuntime, Session
from kodex.sessions.report import session_bundle, usage_summary
from kodex.sessions.store import SessionStore
from kodex.shared.errors import ConfigError, KodexError
from kodex.shared.events import Event, EventType
from kodex.shared.util import kodex_home, sha256_bytes

UI_DIR = Path(__file__).parent / "ui"
TAURI_ORIGINS = ["tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"]
CSP = ("default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")


class CreateSession(BaseModel):
    project_path: str
    role: str = "orchestrator"
    model: str | None = None
    permission_profile: str | None = None


class UpdateSession(BaseModel):
    permission_profile: str | None = None
    model: str | None = None
    role: str | None = None
    title: str | None = None
    team: bool | None = None


class SendMessage(BaseModel):
    prompt: str = Field(min_length=1)
    role: str | None = None
    plan_first: bool | None = None
    team: bool | None = None
    skills: list[str] | None = None  # explicit skills for this task (guidance only)
    workflow: str | None = None  # run this workflow template's task graph for the prompt
    workflow_vars: dict[str, str] | None = None


class ApprovalBody(BaseModel):
    choice: Literal["approve", "approve_session", "deny"]
    message: str | None = None


class RollbackBody(BaseModel):
    paths: list[str] | None = None
    force: bool = False


class HunkBody(BaseModel):
    path: str
    hunk: int
    force: bool = False


class ReviewBody(BaseModel):
    path: str
    state: Literal["accepted", "pending"]


class AddModelBody(BaseModel):
    base_url: str
    model_name: str
    id: str | None = None
    api_key_env: str | None = None
    context_window: int = 32768
    max_output_tokens: int | None = None
    tool_call_mode: Literal["auto", "native", "text"] = "auto"
    thinking: ThinkingLevel = "default"
    protocol: ProtocolName = "openai-chat-completions"
    make_default: bool = True


class DefaultModelBody(BaseModel):
    id: str


class McpTestBody(BaseModel):
    project_path: str | None = None


class IndexBody(BaseModel):
    project_path: str
    full: bool = False
    embeddings: bool = False  # also refresh the semantic-search vectors (when context.embeddings is enabled)


class ServerState:
    def __init__(self, token: str, store: SessionStore, config_loader=load_config, gateway_factory=None):
        self.token = token
        self.store = store
        self.config_loader = config_loader
        self.gateway_factory = gateway_factory
        self.runtimes: dict[str, KodexRuntime] = {}
        self.approvers: dict[str, PendingApprovals] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.results: dict[str, dict[str, Any]] = {}
        self.mcp_http_transport: Any = None  # tests inject an ASGI transport for HTTP MCP servers

    def runtime_for(self, project: Path) -> KodexRuntime:
        key = str(project)
        if key not in self.runtimes:
            cfg = self.config_loader(project)
            gw = self.gateway_factory(cfg) if self.gateway_factory else None
            self.runtimes[key] = KodexRuntime(cfg, self.store, gw)
            self.runtimes[key].mcp_http_transport = self.mcp_http_transport
        return self.runtimes[key]

    def reload_config(self) -> None:
        """Pick up user-config changes (e.g. a newly added model) in every project runtime."""
        from kodex.llm_gateway.gateway import ModelGateway
        for key, rt in self.runtimes.items():
            cfg = self.config_loader(Path(key))
            if cfg.mcp_servers != rt.config.mcp_servers and rt.mcp:
                # Restart MCP servers lazily with the new settings (idle sessions only notice on their next turn).
                managers, rt.mcp = list(rt.mcp.values()), {}
                for m in managers:
                    asyncio.get_running_loop().create_task(m.aclose())
            rt.config = cfg
            rt.gateway = self.gateway_factory(cfg) if self.gateway_factory else ModelGateway(cfg)

    def session(self, sid: str) -> Session:
        rec = self.store.get_session(sid)
        if rec is None:
            raise HTTPException(404, "session not found")
        rt = self.runtime_for(Path(rec.project_path))
        fresh = rec.id not in rt.sessions
        approver = self.approvers.setdefault(rec.id, PendingApprovals())
        s = rt.open_session(rec.project_path, session_id=rec.id, approver=approver)
        if fresh and rec.permission_profile:
            s.config.execution.permission_profile = cap_profile(s.config, PermissionProfile.parse(rec.permission_profile))
        return s

    def running(self, sid: str) -> bool:
        t = self.tasks.get(sid)
        return bool(t and not t.done())


def _git_summary(path: Path) -> dict[str, Any]:
    from kodex.tools import git as gitx
    if not gitx.is_git_repo(path):
        return {"is_repo": False}
    return {"is_repo": True, "branch": gitx.current_branch(path), "head": gitx.head_revision(path),
            "dirty": sorted(gitx.dirty_paths(path))[:200]}


def create_app(state: ServerState, allowed_hosts: set[str] | None = None, *, ui_dir: Path | None = None,
               extra_origins: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="Kodex runtime API", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    hosts = allowed_hosts or {"127.0.0.1", "localhost", "[::1]", "testserver"}
    origins = TAURI_ORIGINS + [o for o in os.environ.get("KODEX_ALLOWED_ORIGINS", "").split(",") if o] + \
        list(extra_origins or [])
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PATCH", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "X-Kodex-Token"], max_age=600)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        raw = request.headers.get("host") or ""
        host = raw.split("]")[0] + "]" if raw.startswith("[") else raw.rsplit(":", 1)[0]
        if host not in hosts:
            return JSONResponse({"detail": "host not allowed"}, status_code=403)
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers["Content-Security-Policy"] = CSP
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def auth(request: Request) -> None:
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip() or \
            request.headers.get("x-kodex-token") or request.query_params.get("token") or ""
        if not secrets.compare_digest(supplied, state.token):
            raise HTTPException(401, "missing or invalid token")

    def bad(e: Exception, code: int = 400) -> HTTPException:
        return HTTPException(code, str(e))

    A = [Depends(auth)]

    # ------------------------------------------------------------------ general
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/config", dependencies=A)
    async def config(project_path: str | None = None) -> dict[str, Any]:
        try:
            cfg = state.config_loader(Path(project_path) if project_path else None)
        except ConfigError as e:
            raise bad(e) from None
        return {"default_model": cfg.default_model, "agent_routes": cfg.agent_routes,
                "fallback_models": cfg.fallback_models,
                "permission_profile": cfg.execution.permission_profile.value,
                "execution": cfg.execution.model_dump(mode="json"),
                "privacy": cfg.privacy.model_dump(mode="json"),
                "team": cfg.team.model_dump(mode="json"),
                "admin_policy": cfg.admin,
                "models": [{"provider": p.id, "base_url": p.base_url, "api_key_env": p.api_key_env,
                            **m.model_dump(mode="json")} for p, m in cfg.all_models()]}

    @app.patch("/api/config", dependencies=A)
    async def patch_config(body: dict[str, Any], project_path: str | None = None) -> dict[str, Any]:
        """Edit user settings: permission profile, trusted/denied commands, plan approval, agent routes and
        team budgets. Validated before writing; refused when the admin policy forbids the change. Running
        sessions keep their current profile; new sessions use the new settings."""
        from kodex.config.loader import update_user_config
        try:
            path, changed = update_user_config(body)
        except (ConfigError, ValueError) as e:
            raise bad(e) from None
        except KeyError as e:
            raise bad(ValueError(e.args[0] if e.args else str(e))) from None
        state.reload_config()
        return {"config_path": str(path), "changed": changed, **(await config(project_path))}

    @app.get("/api/logs", dependencies=A)
    async def logs(project_path: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Environment checks (as `kodex doctor`, without contacting model servers) and the newest warnings,
        errors and policy denials recorded across sessions."""
        from kodex.diagnostics import environment_checks
        root = Path(project_path).resolve() if project_path else None
        checks, _ = await asyncio.to_thread(environment_checks, root, state.config_loader)
        rows = state.store.recent_events([EventType.WARNING.value, EventType.ERROR.value,
                                          EventType.POLICY_DENIED.value],
                                         project_path=str(root) if root else None, limit=max(1, min(limit, 500)))
        events = [{"id": r["id"], "ts": r["ts"], "level": "error" if r["type"] == EventType.ERROR.value else
                   "denied" if r["type"] == EventType.POLICY_DENIED.value else "warning",
                   "message": r["data"].get("message") or (f"{r['data'].get('summary')}: {r['data'].get('reason')}"
                                                           if r["type"] == EventType.POLICY_DENIED.value else ""),
                   "session_id": r["session_id"], "session_title": r["title"], "project_path": r["project_path"],
                   "agent": r["agent"]} for r in rows]
        return {"checks": checks, "events": events}

    @app.get("/api/workflows", dependencies=A)
    async def workflows(project_path: str | None = None) -> dict[str, Any]:
        """Workflow templates (reusable task graphs) from Kodex, the user and the repository."""
        from kodex.workflows.loader import discover
        root = Path(project_path).resolve() if project_path else None
        try:
            cfg = state.config_loader(root)
        except ConfigError as e:
            raise bad(e) from None
        found, errors = discover(root, include_project=cfg.skills.project_skills)
        return {"workflows": [w.to_dict(tasks=True) for w in found.values()],
                "errors": [{"path": str(e.path), "message": e.message} for e in errors]}

    @app.get("/api/skills", dependencies=A)
    async def skills(project_path: str | None = None) -> dict[str, Any]:
        """Available skills with their effective status. Skills are prompt guidance and never change policy."""
        from kodex.skills.loader import discover
        root = Path(project_path).resolve() if project_path else None
        cfg = state.config_loader(root)
        found, errors = discover(root, include_project=cfg.skills.project_skills)
        def status(name: str) -> str:
            if name in cfg.skills.disabled:
                return "disabled"
            if name in cfg.skills.enabled:
                return "always"
            return "auto" if cfg.skills.auto else "on_request"
        return {"skills": [{**sk.to_dict(), "status": status(sk.name)} for sk in found.values()],
                "errors": [{"path": str(e.path), "message": e.message} for e in errors],
                "config": cfg.skills.model_dump(mode="json")}

    def _project_dir(path: str) -> Path:
        root = Path(path).resolve()
        if not root.is_dir():
            raise HTTPException(404, "project not found")
        return root

    def _index_info(root: Path, cfg) -> dict[str, Any]:
        from kodex.context.symbols import index_path, open_index
        stats = None
        if index_path(root).is_file():
            idx = open_index(root, cfg)
            try:
                stats = idx.stats()
            finally:
                idx.close()
        rt = state.runtimes.get(str(root))
        live = rt.lsp.get(str(root)) if rt else None
        lsp = live.status() if live else [{"id": s.id, "languages": s.languages, "command": " ".join([s.command, *s.args]),
                                           "running": False, "error": None} for s in cfg.lsp_servers if s.enabled]
        return {"index": stats, "lsp_servers": lsp, "embeddings": _embedding_info(root, cfg)}

    def _embedding_info(root: Path, cfg) -> dict[str, Any]:
        from kodex.context.embeddings import VectorIndex, vector_path
        emb = cfg.context.embeddings
        info: dict[str, Any] = {"enabled": cfg.embeddings_provider() is not None, "provider": emb.provider,
                                "model": emb.model, "stats": None}
        if vector_path(root).is_file():
            from kodex.context.ignore import IgnoreRules
            from kodex.context.scanner import RepoScanner
            vi = VectorIndex(root, RepoScanner(root, IgnoreRules(root, cfg.context.extra_ignore)), emb)
            try:
                info["stats"] = vi.stats()
            finally:
                vi.close()
        return info

    @app.get("/api/index", dependencies=A)
    async def index_info(project_path: str) -> dict[str, Any]:
        """Symbol index statistics for a project (null if not built yet) and its language servers."""
        root = _project_dir(project_path)
        return await asyncio.to_thread(_index_info, root, state.config_loader(root))

    @app.post("/api/index/rebuild", dependencies=A)
    async def index_rebuild(body: IndexBody) -> dict[str, Any]:
        """Update (or with ``full``, rebuild) the project's symbol index."""
        from kodex.context.symbols import open_index
        root = _project_dir(body.project_path)
        cfg = state.config_loader(root)

        def work() -> dict[str, Any]:
            idx = open_index(root, cfg)
            try:
                if body.full:
                    idx.clear()
                return idx.refresh(rescan=True)
            finally:
                idx.close()
        result = await asyncio.to_thread(work)
        if body.embeddings and cfg.embeddings_provider() is not None:
            from kodex.context.embeddings import open_semantic
            gw = state.gateway_factory(cfg) if state.gateway_factory else None
            sem = open_semantic(root, cfg, transport=getattr(gw, "_transport", None))
            try:
                if body.full:
                    sem.index.clear()
                result["embeddings"] = await sem.refresh(rescan=True)
            except KodexError as e:
                raise bad(e) from None
            finally:
                sem.close()
        return {"result": result, **await asyncio.to_thread(_index_info, root, cfg)}

    @app.get("/api/mcp", dependencies=A)
    async def mcp(project_path: str | None = None) -> dict[str, Any]:
        """Configured MCP servers (no secret values) and, if a project's servers are running, their tools."""
        from kodex.mcp.manager import describe_server
        root = Path(project_path).resolve() if project_path else None
        cfg = state.config_loader(root)
        live: dict[str, Any] = {}
        rt = state.runtimes.get(str(root)) if root else None
        if rt and (m := rt.mcp.get(str(root))):
            live = {st["id"]: st for st in m.status()}
        return {"servers": [{**describe_server(s), "status": live.get(s.id)} for s in cfg.mcp_servers]}

    @app.post("/api/mcp/{server_id}/test", dependencies=A)
    async def mcp_test(server_id: str, body: McpTestBody) -> dict[str, Any]:
        """Start one server in a scratch manager, list its tools and stop it. No tool is called."""
        from kodex.mcp.manager import McpManager
        root = Path(body.project_path).resolve() if body.project_path else Path.home()
        cfg = state.config_loader(root if body.project_path else None)
        server = next((s for s in cfg.mcp_servers if s.id == server_id), None)
        if server is None:
            raise HTTPException(404, f"no MCP server '{server_id}'")
        manager = McpManager([server.model_copy(update={"enabled": True})], root, pass_env=cfg.execution.pass_env,
                             http_transport=state.mcp_http_transport)
        try:
            await manager.tools()
            return manager.status()[0]
        finally:
            await manager.aclose()

    @app.get("/api/agents", dependencies=A)
    async def agents() -> list[dict[str, Any]]:
        cfg = state.config_loader(None)
        from kodex.tools.builtin import builtin_tools
        all_tools = [t.name for t in builtin_tools()]
        from kodex.agents.roles import WRITER_ROLES
        out = []
        for r in ROLES.values():
            lim = cfg.team.agents.get(r.name)
            out.append({"name": r.name, "title": r.title, "description": r.description, "read_only": r.read_only,
                        "tools": r.tools or all_tools, "model": cfg.model_for_role(r.name),
                        "delegable": r.name != "orchestrator", "writer": r.name in WRITER_ROLES,
                        "limits": {"max_steps": (lim.max_steps if lim and lim.max_steps else cfg.execution.max_steps),
                                   "timeout_seconds": (lim.timeout_seconds if lim and lim.timeout_seconds
                                                       else cfg.team.agent_timeout_seconds),
                                   "max_tokens": lim.max_tokens if lim else None}})
        return out

    @app.post("/api/cancel-all", dependencies=A)
    async def cancel_all() -> dict[str, Any]:
        """Emergency stop: cancel every running task and its child processes."""
        stopped = []
        for rt in state.runtimes.values():
            for s in rt.sessions.values():
                if s.busy:
                    s.cancel()
                    stopped.append(s.id)
        return {"cancelled": stopped}

    # ------------------------------------------------------------------- models
    @app.post("/api/models", dependencies=A, status_code=201)
    async def add_model(body: AddModelBody) -> dict[str, Any]:
        try:
            mid, path = add_model_to_user_config(
                base_url=body.base_url, model_name=body.model_name, model_id=body.id, api_key_env=body.api_key_env,
                context_window=body.context_window, max_output_tokens=body.max_output_tokens,
                tool_call_mode=body.tool_call_mode, make_default=body.make_default, protocol=body.protocol,
                thinking=body.thinking)
        except (ConfigError, ValueError) as e:
            raise bad(e) from None
        state.reload_config()
        return {"id": mid, "config_path": str(path)}

    @app.post("/api/models/default", dependencies=A)
    async def default_model(body: DefaultModelBody) -> dict[str, Any]:
        try:
            set_default_model(body.id)
        except (KeyError, ConfigError, ValueError) as e:
            raise bad(e) from None
        state.reload_config()
        return {"default_model": body.id}

    @app.post("/api/models/discover", dependencies=A)
    async def discover(body: dict[str, Any]) -> dict[str, Any]:
        from kodex.config.models import ModelConfig, ProviderConfig
        from kodex.llm_gateway.gateway import adapter_for
        try:
            p = ProviderConfig(id="probe", base_url=str(body.get("base_url", "")), api_key_env=body.get("api_key_env"),
                               protocol=body.get("protocol") or "openai-chat-completions")
            return {"models": await adapter_for(p, ModelConfig(id="x", model_name="x")).list_models()}  # type: ignore[attr-defined]
        except (KodexError, ValueError) as e:
            raise bad(e) from None

    @app.post("/api/models/{ref:path}/test", dependencies=A)
    async def test_model(ref: str) -> dict[str, Any]:
        from kodex.llm_gateway.capabilities import probe
        from kodex.llm_gateway.gateway import ModelGateway
        cfg = state.config_loader(None)
        gw = state.gateway_factory(cfg) if state.gateway_factory else ModelGateway(cfg)
        try:
            return (await probe(gw.adapter(ref))).to_dict()
        except KodexError as e:
            raise bad(e) from None

    # ----------------------------------------------------------------- projects
    @app.get("/api/projects", dependencies=A)
    async def projects() -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for r in state.store.list_sessions(None, limit=500):
            p = seen.setdefault(r.project_path, {"path": r.project_path, "name": Path(r.project_path).name,
                                                 "last_used": r.updated_at, "sessions": 0,
                                                 "exists": Path(r.project_path).is_dir()})
            p["sessions"] += 1
            p["last_used"] = max(p["last_used"], r.updated_at)
        return sorted(seen.values(), key=lambda p: -p["last_used"])

    @app.get("/api/projects/info", dependencies=A)
    async def project_info(path: str) -> dict[str, Any]:
        from kodex.context.ignore import IgnoreRules
        from kodex.context.instructions import load_instructions
        from kodex.context.scanner import RepoScanner
        root = Path(path).expanduser()
        if not root.is_dir():
            raise HTTPException(404, f"not a directory: {root}")
        root = root.resolve()
        try:
            cfg = state.config_loader(root)
        except ConfigError as e:
            raise bad(e) from None

        def scan() -> dict[str, Any]:
            m = RepoScanner(root, IgnoreRules(root, cfg.context.extra_ignore)).repo_map()
            return {"files": m.files, "languages": m.languages[:10], "manifests": m.manifests[:30],
                    "entry_points": m.entry_points[:20], "tests": m.test_locations[:20],
                    "commands": {**m.suggested_commands, **{k: v for k, v in (
                        ("test", cfg.project.test_command), ("build", cfg.project.build_command),
                        ("lint", cfg.project.lint_command)) if v}},
                    "summary": m.render()}
        repo = await asyncio.to_thread(scan)
        return {"path": str(root), "name": root.name, "git": await asyncio.to_thread(_git_summary, root),
                "repo": repo, "instructions": [src for src, _ in load_instructions(root)],
                "permission_profile": cfg.execution.permission_profile.value}

    # ----------------------------------------------------------------- sessions
    @app.get("/api/sessions", dependencies=A)
    async def list_sessions(project_path: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        p = str(Path(project_path).expanduser().resolve()) if project_path else None
        return [r.to_dict() | {"running": state.running(r.id)} for r in state.store.list_sessions(p, limit)]

    @app.post("/api/sessions", dependencies=A, status_code=201)
    async def create_session(body: CreateSession) -> dict[str, Any]:
        project = Path(body.project_path).expanduser()
        if not project.is_dir():
            raise HTTPException(400, f"not a directory: {project}")
        try:
            rt = state.runtime_for(project.resolve())
            approver = PendingApprovals()
            s = rt.open_session(project, role=body.role, model=body.model, approver=approver)
            if body.permission_profile:
                s.set_permission_profile(PermissionProfile.parse(body.permission_profile))
        except (KodexError, ValueError) as e:
            raise bad(e) from None
        state.approvers[s.id] = approver
        return state.store.get_session(s.id).to_dict()  # type: ignore[union-attr]

    @app.get("/api/sessions/{sid}", dependencies=A)
    async def get_session(sid: str) -> dict[str, Any]:
        s = state.session(sid)
        usage = usage_summary(state.store.load_events(s.id, types=[EventType.MODEL_RESPONSE.value]), s.config)
        return {"session": state.store.get_session(s.id).to_dict(),  # type: ignore[union-attr]
                "usage": usage,
                "running": s.busy, "messages": [m.to_dict() for m in state.store.load_messages(s.id)],
                "pending_approvals": [r.to_dict() for r, _ in state.approvers[s.id].pending.values()],
                "last_result": state.results.get(s.id),
                "effective": {"permission_profile": s.config.execution.permission_profile.value,
                              "model": s.model_override or s.runtime.gateway.resolve(s.record.role or "orchestrator"),
                              "role": s.record.role, "team": s.team}}

    @app.patch("/api/sessions/{sid}", dependencies=A)
    async def update_session(sid: str, body: UpdateSession) -> dict[str, Any]:
        s = state.session(sid)
        try:
            if body.permission_profile:
                s.set_permission_profile(PermissionProfile.parse(body.permission_profile))
            if body.model:
                s.set_model(body.model)
            if body.role:
                if body.role not in ROLES:
                    raise ValueError(f"unknown role {body.role}")
                state.store.update_session(s.id, role=body.role)
                s.record.role = body.role
            if body.title is not None:
                state.store.update_session(s.id, title=body.title)
                s.record.title = body.title
            if body.team is not None:
                s.set_team(body.team)
        except (KodexError, ValueError) as e:
            raise bad(e) from None
        return state.store.get_session(s.id).to_dict()  # type: ignore[union-attr]

    @app.get("/api/sessions/{sid}/export", dependencies=A)
    async def export_session(sid: str, include_transcript: bool = False) -> JSONResponse:
        """Redacted diagnostic bundle (same content as `kodex sessions export`). Served, never uploaded."""
        s = state.session(sid)
        rec = state.store.get_session(s.id)
        bundle = session_bundle(state.store, rec, s.config, include_transcript=include_transcript)  # type: ignore[arg-type]
        body = s.redact(json.dumps(bundle, indent=2, default=str))
        return JSONResponse(json.loads(body), headers={
            "Content-Disposition": f'attachment; filename="kodex-session-{s.id}.json"'})

    @app.delete("/api/sessions/{sid}", dependencies=A)
    async def delete_session(sid: str) -> dict[str, Any]:
        if state.running(sid):
            raise HTTPException(409, "session is running; cancel it first")
        for rt in state.runtimes.values():
            rt.sessions.pop(sid, None)
        return {"deleted": state.store.delete_session(sid)}

    @app.post("/api/sessions/{sid}/messages", dependencies=A, status_code=202)
    async def send_message(sid: str, body: SendMessage) -> dict[str, Any]:
        s = state.session(sid)
        if s.busy or state.running(s.id):
            raise HTTPException(409, "session is already running a task")
        if body.workflow:
            try:
                s.resolve_workflow(body.workflow, body.prompt, body.workflow_vars)
            except KeyError as e:
                raise HTTPException(404, str(e.args[0] if e.args else e)) from None
            except ValueError as e:
                raise bad(e) from None

        async def runner() -> None:
            try:
                r = await s.run(body.prompt, role=body.role, plan_first=body.plan_first, team=body.team,
                                skills=body.skills, workflow=body.workflow, workflow_vars=body.workflow_vars)
                state.results[s.id] = r.to_dict()
            except Exception as e:  # noqa: BLE001
                await s.emit(EventType.ERROR, {"message": f"{type(e).__name__}: {e}"})
                await s.emit(EventType.TURN_COMPLETED, {"status": "failed"})
                state.results[s.id] = {"status": "failed", "error": str(e)}
        state.tasks[s.id] = asyncio.create_task(runner())
        await asyncio.sleep(0)
        return {"accepted": True, "session_id": s.id}

    @app.get("/api/sessions/{sid}/events", dependencies=A)
    async def events(sid: str, request: Request) -> StreamingResponse:
        s = state.session(sid)
        q, unsubscribe = s.bus.queue()

        async def stream():
            try:
                yield ": connected\n\n"
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        ev: Event = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    yield f"event: {ev.type.value}\ndata: {json.dumps(ev.to_json_dict(), default=str)}\n\n"
            finally:
                unsubscribe()
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/sessions/{sid}/history", dependencies=A)
    async def history(sid: str, types: str | None = None) -> list[dict[str, Any]]:
        return state.store.load_events(sid, types.split(",") if types else None)

    @app.get("/api/sessions/{sid}/approvals", dependencies=A)
    async def approvals(sid: str) -> list[dict[str, Any]]:
        state.session(sid)
        return [r.to_dict() for r, _ in state.approvers[sid].pending.values()]

    @app.post("/api/sessions/{sid}/approvals/{aid}", dependencies=A)
    async def decide(sid: str, aid: str, body: ApprovalBody) -> dict[str, Any]:
        state.session(sid)
        ok = state.approvers[sid].resolve(aid, ApprovalDecision(ApprovalChoice(body.choice), body.message))
        if not ok:
            raise HTTPException(404, "no such pending approval")
        return {"resolved": True}

    @app.get("/api/sessions/{sid}/tasks", dependencies=A)
    async def tasks(sid: str) -> list[dict[str, Any]]:
        """Delegated tasks (the task graph) of this session, oldest first, with results and patches."""
        s = state.session(sid)
        out = []
        for t in state.store.list_tasks(s.id):
            t.pop("worktree", None)
            t["running"] = t["id"] in s.children
            out.append(t)
        return out

    @app.post("/api/sessions/{sid}/tasks/{tid}/cancel", dependencies=A)
    async def cancel_task(sid: str, tid: str) -> dict[str, Any]:
        s = state.session(sid)
        if not s.cancel_task(tid):
            raise HTTPException(409, "that task is not running")
        return {"cancelling": True}

    @app.post("/api/sessions/{sid}/cancel", dependencies=A)
    async def cancel(sid: str) -> dict[str, Any]:
        s = state.session(sid)
        s.cancel()
        return {"cancelling": s.busy}

    # ------------------------------------------------------------------ review
    def _review_state(s: Session) -> dict[str, Any]:
        return dict((state.store.get_session(s.id).metadata or {}).get("review", {}))  # type: ignore[union-attr]

    @app.get("/api/sessions/{sid}/changes", dependencies=A)
    async def changes(sid: str) -> list[dict[str, Any]]:
        s = state.session(sid)
        review = _review_state(s)
        out = []
        for c in s.tracker.changes():
            try:
                hunks = s.tracker.hunks(c.path)
            except ConflictError:
                hunks = []
            cur = s.workspace.root / c.path
            cur_hash = sha256_bytes(cur.read_bytes()) if cur.is_file() else None
            r = review.get(c.path)
            accepted = bool(r and r.get("state") == "accepted" and r.get("hash") == cur_hash)
            out.append({**c.__dict__, "hunks": hunks, "review": "accepted" if accepted else "pending"})
        return out

    @app.post("/api/sessions/{sid}/review", dependencies=A)
    async def review(sid: str, body: ReviewBody) -> dict[str, Any]:
        s = state.session(sid)
        rec = state.store.get_session(s.id)
        meta = dict(rec.metadata or {})  # type: ignore[union-attr]
        rv = dict(meta.get("review", {}))
        cur = s.workspace.resolve(body.path)
        rv[body.path] = {"state": body.state, "ts": time.time(),
                         "hash": sha256_bytes(cur.read_bytes()) if cur.is_file() else None}
        meta["review"] = rv
        state.store.update_session(s.id, metadata=meta)
        s.record.metadata = meta
        return {"path": body.path, "state": body.state}

    @app.post("/api/sessions/{sid}/revert-hunk", dependencies=A)
    async def revert_hunk(sid: str, body: HunkBody) -> dict[str, Any]:
        s = state.session(sid)
        if s.busy:
            raise HTTPException(409, "session is running")
        rel = s.workspace.rel(s.workspace.resolve(body.path))
        try:
            s.tracker.revert_hunk(rel, body.hunk, force=body.force)
        except ConflictError as e:
            raise bad(e, 409) from None
        s.scanner.invalidate(rel)
        await s.emit(EventType.FILE_CHANGED, {"path": rel, "change": "hunk_reverted", "hunk": body.hunk})
        return {"reverted": True}

    @app.post("/api/sessions/{sid}/rollback", dependencies=A)
    async def rollback(sid: str, body: RollbackBody) -> dict[str, Any]:
        s = state.session(sid)
        if s.busy:
            raise HTTPException(409, "session is running")
        restored, skipped = await s.rollback(body.paths, force=body.force)
        return {"restored": restored, "skipped": skipped}

    # ----------------------------------------------------------------- web UI
    ui = ui_dir if ui_dir is not None else UI_DIR
    if (ui / "index.html").is_file():
        root = ui.resolve()

        @app.get("/{path:path}", include_in_schema=False)
        async def static(path: str):
            if path.startswith("api/"):
                raise HTTPException(404)
            target = (root / path).resolve()
            if path and target.is_file() and target.is_relative_to(root):
                return FileResponse(target)
            return FileResponse(root / "index.html")  # SPA fallback

    return app


def write_runtime_file(host: str, port: int, token: str) -> Path:
    path = Path(kodex_home()) / "runtime.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"host": host, "port": port, "token": token, "pid": os.getpid(), "version": __version__}, f)
    return path


LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}


def check_serve_options(host: str, *, allow_remote: bool, tls_cert: Path | None, tls_key: Path | None,
                        insecure: bool) -> str | None:
    """Why these options are refused, or None. Remote access needs --allow-remote and TLS (or --insecure)."""
    if bool(tls_cert) != bool(tls_key):
        return "--tls-cert and --tls-key must be given together"
    for p in (tls_cert, tls_key):
        if p is not None and not p.is_file():
            return f"TLS file not found: {p}"
    if host not in LOOPBACK:
        if not allow_remote:
            return "Refusing to bind a non-loopback address without --allow-remote."
        if not tls_cert and not insecure:
            return ("Refusing to serve a non-loopback address without TLS: pass --tls-cert and --tls-key, or --insecure "
                    "if a TLS-terminating proxy sits in front of it.")
    return None


def serve(host: str = "127.0.0.1", port: int = 8484, *, open_browser: bool = False, on_ready=None,
          exit_with_stdin: bool = False, tls_cert: Path | None = None, tls_key: Path | None = None) -> None:
    """Run the runtime API. With ``exit_with_stdin`` the server shuts down (cancelling every running agent)
    when its stdin closes: a supervising process (the desktop shell) holds the pipe open, so the runtime
    never outlives it, even if the shell is killed or crashes."""
    import threading

    import uvicorn
    token = os.environ.get("KODEX_API_TOKEN") or secrets.token_urlsafe(32)
    path = write_runtime_file(host, port, token)
    state = ServerState(token, SessionStore())
    scheme = "https" if tls_cert else "http"
    hosts = {"127.0.0.1", "localhost", "[::1]"} | ({host} if host not in ("0.0.0.0", "::") else set())
    app = create_app(state, hosts)

    async def cleanup() -> None:
        for s in [s for rt in state.runtimes.values() for s in rt.sessions.values()]:
            s.cancel()  # stop agents and their child processes
        for rt in state.runtimes.values():
            await rt.aclose()  # stop MCP servers
        try:
            path.unlink()
        except OSError:
            pass

    async def started() -> None:
        url = f"{scheme}://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/"
        if (UI_DIR / "index.html").is_file():
            print(f"Kodex desktop UI: {url}#token={token}", flush=True)
            if open_browser:
                import webbrowser
                webbrowser.open(f"{url}#token={token}")
        if on_ready:
            on_ready(url, token)
    app.router.on_startup.append(started)
    app.router.on_shutdown.append(cleanup)
    print(f"Kodex runtime API on {scheme}://{host}:{port}  (token in {path})", flush=True)
    tls = {"ssl_certfile": str(tls_cert), "ssl_keyfile": str(tls_key)} if tls_cert and tls_key else {}
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", **tls))
    if exit_with_stdin:
        def watch_stdin() -> None:
            try:
                while sys.stdin.buffer.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            server.should_exit = True
        threading.Thread(target=watch_stdin, name="kodex-parent-watch", daemon=True).start()
    try:
        server.run()
    finally:
        try:  # the shutdown hook normally removed it already; this covers a failed startup
            path.unlink()
        except OSError:
            pass
