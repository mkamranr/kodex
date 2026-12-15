"""`kodex` command-line interface."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from kodex import __version__
from kodex.agents.roles import ROLES
from kodex.config.loader import SAMPLE_CONFIG, load_config, project_config_path, save_user_config, user_config_path
from kodex.config.models import KodexConfig
from kodex.shared.errors import ConfigError, KodexError

app = typer.Typer(add_completion=False, no_args_is_help=False, rich_markup_mode="rich",
                  help=("Kodex — local-first AI coding agent for your own model endpoints.\n\n"
                        "[bold]kodex[/] [PATH] [PROMPT] starts a session (interactive by default). Options: "
                        "-p/--print (non-interactive), --json, -m/--model, --permission read-only|ask|auto, "
                        "--plan, --role, -r/--resume, -s/--session ID, -C/--cwd. See [bold]kodex run --help[/]."))
models_app = typer.Typer(help="Manage model providers and test endpoints.")
config_app = typer.Typer(help="Show, create and validate configuration.")
sessions_app = typer.Typer(help="List, inspect, export and delete local sessions.")
app.add_typer(models_app, name="models")
app.add_typer(config_app, name="config")
app.add_typer(sessions_app, name="sessions")
diagnostics_app = typer.Typer(help="Build a local, redacted diagnostic bundle you can inspect before sharing.")
app.add_typer(diagnostics_app, name="diagnostics")
metrics_app = typer.Typer(help="Aggregate usage counters (no code or prompts) for team reporting; never uploaded.")
app.add_typer(metrics_app, name="metrics")
skills_app = typer.Typer(help="List and inspect skills (reusable guidance; they never change permissions).")
app.add_typer(skills_app, name="skills")
workflow_app = typer.Typer(help="Workflow templates: reusable task graphs for the agent team (run with --workflow).")
app.add_typer(workflow_app, name="workflow")
index_app = typer.Typer(help="Symbol index used by find_symbol, outline and find_references (stored locally).")
app.add_typer(index_app, name="index")
mcp_app = typer.Typer(help="MCP tool servers configured in your user config (calls always go through policy).")
app.add_typer(mcp_app, name="mcp")

def _unicode_safe_streams() -> None:
    """Windows pipes default to the ANSI code page (cp1252), which cannot encode ✔/✖ and crashes Rich.
    Piped output becomes UTF-8 (what the desktop app and scripts read); a legacy console substitutes instead."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc == "utf8" or not hasattr(stream, "reconfigure"):
            continue
        try:
            if stream.isatty():
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


_unicode_safe_streams()
console = Console(highlight=False)
err = Console(stderr=True, highlight=False)

EXIT_OK, EXIT_FAILED, EXIT_VALIDATION_FAILED, EXIT_CANCELLED = 0, 1, 3, 130


def _fail(msg: str, code: int = 1) -> None:
    err.print(f"[red]✖[/] {msg}")
    raise typer.Exit(code)


def _workspace(cwd: Optional[Path]) -> Path:
    ws = (cwd or Path.cwd()).resolve()
    if not ws.is_dir():
        _fail(f"Not a directory: {ws}")
    return ws


def _config(ws: Optional[Path], model: str | None = None, permission: str | None = None) -> KodexConfig:
    try:
        return load_config(ws, model=model, permission=permission)
    except ConfigError as e:
        _fail(str(e))
        raise


async def _closing(rt, coro):
    """Run ``coro``, then stop the runtime's MCP servers before ``asyncio.run`` closes the loop."""
    try:
        return await coro
    finally:
        await rt.aclose()


def _runtime(cfg: KodexConfig):
    from kodex.runtime.engine import KodexRuntime
    return KodexRuntime(cfg)


def _require_models(cfg: KodexConfig) -> None:
    if not cfg.all_models():
        _fail("No model endpoint configured yet.\n  Run [bold]kodex models add[/] to connect a local or private "
              "OpenAI-compatible server (vLLM, Ollama, LM Studio, …),\n  or create "
              f"{user_config_path()} with [bold]kodex config init[/].")


# ----------------------------------------------------------------------------- run

def _workflow_vars(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in pairs:
        k, sep, v = item.partition("=")
        if not sep or not k.strip():
            _fail(f"--var expects key=value, got {item!r}")
        out[k.strip()] = v
    return out


@app.command("run", hidden=True)
def run_cmd(
    target: list[str] = typer.Argument(None, help="Optional project directory, then the task prompt"),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Model id or provider/model"),
    permission: Optional[str] = typer.Option(None, "--permission", help="read-only | ask | auto"),
    role: str = typer.Option("orchestrator", "--role", help="Agent role"),
    plan: bool = typer.Option(False, "--plan", help="Plan first and ask for approval before implementing"),
    team: Optional[bool] = typer.Option(None, "--team/--no-team", help="Let the lead agent delegate subtasks to "
                                        "specialist agents (multi-agent mode)"),
    resume: bool = typer.Option(False, "--resume", "-r", help="Resume the most recent session for this project"),
    session_id: Optional[str] = typer.Option(None, "--session", "-s", help="Resume a specific session"),
    print_mode: bool = typer.Option(False, "--print", "-p", help="Non-interactive: run the prompt and exit"),
    json_out: bool = typer.Option(False, "--json", help="Emit newline-delimited JSON events (implies --print)"),
    cwd: Optional[Path] = typer.Option(None, "--cwd", "-C", help="Project directory (default: current directory)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    show_reasoning: bool = typer.Option(False, "--show-reasoning", help="Print model reasoning tokens"),
    max_steps: Optional[int] = typer.Option(None, "--max-steps", help="Override the agent step limit"),
    skill: list[str] = typer.Option([], "--skill", help="Use this skill (repeatable); see `kodex skills`"),
    workflow: Optional[str] = typer.Option(None, "--workflow", "-w", help="Run a workflow template for the prompt; "
                                           "see `kodex workflow`"),
    var: list[str] = typer.Option([], "--var", help="Workflow parameter as key=value (repeatable)"),
) -> None:
    """Start Kodex (interactive), or run one task with -p."""
    from kodex.cli.render import JsonRenderer, Renderer

    words = list(target or [])
    if words and Path(words[0]).is_dir() and cwd is None and (len(words) > 1 or not " " in words[0]):
        cwd = Path(words.pop(0))
    prompt = " ".join(words).strip() or None
    ws = _workspace(cwd)
    cfg = _config(ws, model, permission)
    _require_models(cfg)
    if max_steps:
        cfg.execution.max_steps = max_steps
    if role not in ROLES:
        _fail(f"Unknown role '{role}'. Available: {', '.join(ROLES)}")
    non_interactive = print_mode or json_out or not sys.stdin.isatty()
    if non_interactive and prompt is None and not sys.stdin.isatty():
        prompt = sys.stdin.read().strip() or None
    values = _workflow_vars(var)
    if workflow and not prompt:
        _fail("--workflow needs a task prompt")
    rt = _runtime(cfg)
    sid = session_id
    if resume and not sid:
        recent = rt.store.list_sessions(str(ws), limit=1)
        if not recent:
            _fail("No previous session for this project")
        sid = recent[0].id

    if non_interactive:
        if not prompt:
            _fail("A prompt is required in non-interactive mode (argument or stdin)")
        from kodex.runtime.approvals import deny_all
        session = rt.open_session(ws, session_id=sid, role=role, model=model, approver=deny_all)
        out_console = Console(stderr=True, highlight=False) if not json_out else None
        session.bus.subscribe(JsonRenderer() if json_out else Renderer(out_console, verbose=verbose,
                                                                       show_reasoning=show_reasoning))
        from kodex.cli.interactive import run_turn
        try:
            if workflow:
                session.resolve_workflow(workflow, prompt, values)  # fail fast on unknown names or values
            result = asyncio.run(_closing(rt, run_turn(session, prompt, err, role=role, plan_first=plan, team=team,
                                                       skills=skill, workflow=workflow, workflow_vars=values)))
        except (KeyError, ValueError) as e:
            _fail(str(e.args[0] if e.args else e))
            return
        except KodexError as e:
            _fail(str(e))
            return
        if not json_out:
            # Final answer on stdout (pipeable); progress went to stderr.
            sys.stdout.write((result.text or "").rstrip() + "\n")
        raise typer.Exit(_exit_code(result))

    from kodex.cli.interactive import repl
    try:
        code = asyncio.run(_closing(rt, repl(rt, ws, console, session_id=sid, role=role, model=model,
                                             initial_prompt=prompt, plan_first=plan, team=team, skills=skill,
                                             workflow=workflow, workflow_vars=values,
                                             renderer=Renderer(console, verbose=verbose,
                                                               show_reasoning=show_reasoning))))
    except KodexError as e:
        _fail(str(e))
        return
    raise typer.Exit(code)


def _exit_code(result) -> int:
    if result.status == "cancelled":
        return EXIT_CANCELLED
    if result.status != "completed":
        return EXIT_FAILED
    return EXIT_VALIDATION_FAILED if result.validation_status == "failed" else EXIT_OK


# -------------------------------------------------------------------------- review

@app.command()
def review(
    base: Optional[str] = typer.Option(None, "--base", "-b", help="Review changes since this revision (e.g. main)"),
    staged: bool = typer.Option(False, "--staged", help="Review only staged changes"),
    model: Optional[str] = typer.Option(None, "--model", "-m"),
    cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
    json_out: bool = typer.Option(False, "--json"),
    focus: Optional[str] = typer.Option(None, "--focus", help="Extra focus, e.g. 'security'"),
) -> None:
    """Review the working-tree diff (or a branch) for bugs, security issues and missing tests. Read-only."""
    from kodex.cli.interactive import run_turn
    from kodex.cli.render import JsonRenderer, Renderer
    from kodex.runtime.approvals import deny_all
    from kodex.tools import git as gitx

    ws = _workspace(cwd)
    if not gitx.is_git_repo(ws):
        _fail("`kodex review` needs a git repository")
    cfg = _config(ws, model, "read-only")
    _require_models(cfg)
    args = ["diff", "--stat"] + (["--cached"] if staged else []) + ([base] if base else [])
    code, stat = gitx.run_git(ws, args)
    if code != 0:
        _fail(stat)
    if not stat.strip():
        console.print("Nothing to review: no changes" + (f" since {base}" if base else " in the working tree") + ".")
        raise typer.Exit(0)
    what = f"changes since `{base}`" if base else ("staged changes" if staged else "uncommitted working-tree changes")
    prompt = (f"Review the {what}. Use git_diff with " + (f"revision='{base}'" if base else "staged=true" if staged
                                                         else "default arguments")
              + " and read the surrounding code as needed.\nDiff stat:\n" + stat
              + (f"\nPay particular attention to: {focus}" if focus else ""))
    rt = _runtime(cfg)
    session = rt.open_session(ws, role="reviewer", model=model, approver=deny_all)
    session.bus.subscribe(JsonRenderer() if json_out else Renderer(err))
    result = asyncio.run(_closing(rt, run_turn(session, prompt, err, role="reviewer")))
    if not json_out:
        sys.stdout.write((result.text or "").rstrip() + "\n")
    raise typer.Exit(0 if result.status == "completed" else 1)


# ------------------------------------------------------------------------- models

@models_app.callback(invoke_without_command=True)
def models_default(ctx: typer.Context) -> None:
    """List configured models (default)."""
    if ctx.invoked_subcommand is None:
        models_list()


@models_app.command("list")
def models_list() -> None:
    """List configured providers, models and agent routes."""
    cfg = _config(None)
    if not cfg.all_models():
        console.print("No models configured. Run [bold]kodex models add[/].")
        return
    t = Table("model", "provider", "server model name", "context", "tools", "thinking", "stream", "default")
    for p, m in cfg.all_models():
        t.add_row(m.id, f"{p.id} [dim]{p.base_url}[/]", m.model_name, str(m.context_window),
                  m.tool_call_mode.value if m.capabilities.tools else "text", m.thinking,
                  "✔" if m.capabilities.streaming else "✖",
                  "★" if cfg.default_model == m.id else "")
    console.print(t)
    if cfg.agent_routes:
        console.print("Routes: " + ", ".join(f"{k} → {v}" for k, v in cfg.agent_routes.items()))


@models_app.command("test")
def models_test(ref: Optional[str] = typer.Argument(None, help="Model to test (default: default model)"),
                json_out: bool = typer.Option(False, "--json")) -> None:
    """Probe an endpoint: connectivity, chat, streaming, tool calling, JSON output."""
    from kodex.llm_gateway.capabilities import probe
    from kodex.llm_gateway.gateway import ModelGateway
    cfg = _config(None)
    _require_models(cfg)
    gw = ModelGateway(cfg)
    try:
        adapter = gw.adapter(ref or gw.resolve())
    except KodexError as e:
        _fail(str(e))
        return
    if not json_out:
        console.print(f"Testing [bold]{adapter.provider.id}/{adapter.model.id}[/] at {adapter.provider.base_url} …")
    report = asyncio.run(probe(adapter))
    if json_out:
        console.print_json(json.dumps(report.to_dict()))
    else:
        for c in report.checks:
            mark = "[green]✔[/]" if c.ok else ("[dim]–[/]" if c.ok is None else "[red]✖[/]")
            console.print(f" {mark} {c.name:<16} [dim]{c.seconds:>5}s[/]  {escape(c.detail)}")
        console.print("[green]Usable for agent tasks.[/]" if report.usable_for_agent else
                      "[yellow]Not ready for agent tasks: chat and tool calling must both work. "
                      "For servers without a tool parser try tool_call_mode: text.[/]")
    raise typer.Exit(0 if report.usable_for_agent else 1)


@models_app.command("discover")
def models_discover(base_url: str = typer.Option(..., "--base-url"),
                    api_key_env: Optional[str] = typer.Option(None, "--api-key-env"),
                    protocol: str = typer.Option("openai-chat-completions", "--protocol",
                                                 help="Selects auth headers (e.g. anthropic-messages uses x-api-key)")
                    ) -> None:
    """List the model IDs a server exposes at /v1/models."""
    from kodex.config.models import ModelConfig, ProviderConfig
    from kodex.llm_gateway.gateway import adapter_for
    try:
        p = ProviderConfig(id="probe", base_url=base_url, api_key_env=api_key_env, protocol=protocol)  # type: ignore[arg-type]
        ids = asyncio.run(adapter_for(p, ModelConfig(id="x", model_name="x")).list_models())  # type: ignore[attr-defined]
    except ValueError as e:
        _fail(str(e))
        return
    except KodexError as e:
        _fail(f"{e}\nDiscovery is optional: you can still add the model manually with --model-name.")
        return
    for i in ids:
        console.print(i)


@models_app.command("add")
def models_add(
    base_url: Optional[str] = typer.Option(None, "--base-url", help="e.g. http://127.0.0.1:8000/v1"),
    model_name: Optional[str] = typer.Option(None, "--model-name", help="Model ID as exposed by the server"),
    model_id: Optional[str] = typer.Option(None, "--id", help="Short local name (default: derived)"),
    provider_id: Optional[str] = typer.Option(None, "--provider", help="Provider id (default: derived from host)"),
    api_key_env: Optional[str] = typer.Option(None, "--api-key-env", help="Env var that holds the API key"),
    context_window: Optional[int] = typer.Option(None, "--context-window"),
    max_output: Optional[int] = typer.Option(None, "--max-output-tokens"),
    tool_mode: str = typer.Option("auto", "--tool-call-mode", help="native | text | auto"),
    thinking: str = typer.Option("default", "--thinking",
                                 help="default | off | low | medium | high (reasoning control for thinking models)"),
    protocol: str = typer.Option("openai-chat-completions", "--protocol",
                                 help="openai-chat-completions | openai-responses | anthropic-messages"),
    make_default: bool = typer.Option(True, "--default/--no-default"),
    test: bool = typer.Option(True, "--test/--no-test", help="Run a capability test after adding"),
) -> None:
    """Add a model endpoint to the user config (interactive if options are omitted)."""
    from kodex.config.models import PROTOCOLS, ModelConfig, ProviderConfig
    from kodex.llm_gateway.gateway import adapter_for

    if protocol not in PROTOCOLS:
        _fail(f"Unknown --protocol {protocol!r}; use one of: {', '.join(PROTOCOLS)}")

    interactive = sys.stdin.isatty()
    if not base_url:
        if not interactive:
            _fail("--base-url is required")
        base_url = typer.prompt("Base URL", default="http://127.0.0.1:8000/v1")
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/v1") and interactive and typer.confirm(f"Append /v1 to {base_url}?", default=True):
        base_url += "/v1"
    if api_key_env is None and interactive:
        api_key_env = typer.prompt("Env var holding the API key (blank for none)", default="", show_default=False) or None
    if not model_name:
        ids: list[str] = []
        try:
            probe_p = ProviderConfig(id="probe", base_url=base_url, api_key_env=api_key_env, protocol=protocol)
            ids = asyncio.run(adapter_for(probe_p, ModelConfig(id="x", model_name="x")).list_models())  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            console.print(f"[yellow]Model discovery unavailable ({escape(str(e)[:150])}); enter the model name manually.[/]")
        if ids:
            console.print("Server models: " + ", ".join(ids))
        if not interactive:
            if len(ids) != 1:
                _fail("--model-name is required")
            model_name = ids[0]
        else:
            model_name = typer.prompt("Model name", default=ids[0] if ids else None)
    if context_window is None:
        context_window = typer.prompt("Context window (tokens)", default=32768, type=int) if interactive else 32768
    from kodex.config.loader import add_model_to_user_config
    try:
        model_id, path = add_model_to_user_config(
            base_url=base_url, model_name=model_name, model_id=model_id, provider_id=provider_id,
            api_key_env=api_key_env, context_window=context_window, max_output_tokens=max_output,
            tool_call_mode=tool_mode, make_default=make_default, protocol=protocol, thinking=thinking)
    except (ConfigError, ValueError) as e:
        _fail(f"Could not save configuration: {e}")
        return
    console.print(f"[green]✔[/] Added [bold]{model_id}[/] ({model_name}) to {path}")
    if test:
        models_test(model_id, json_out=False)


# ------------------------------------------------------------------------- config

@config_app.callback(invoke_without_command=True)
def config_default(ctx: typer.Context) -> None:
    """Show effective configuration (default)."""
    if ctx.invoked_subcommand is None:
        config_show(None)


@config_app.command("show")
def config_show(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Print the effective configuration (user + project + environment). Contains no secrets."""
    import yaml
    ws = _workspace(cwd)
    cfg = _config(ws)
    console.print(f"[dim]# user config: {user_config_path()} ({'found' if user_config_path().exists() else 'missing'})[/]")
    pp = project_config_path(ws)
    console.print(f"[dim]# project config: {pp} ({'found' if pp.exists() else 'none'})[/]")
    if cfg.admin:
        console.print(f"[dim]# admin policy: {cfg.admin['path']} (applied last; can only tighten)[/]")
        for note in cfg.admin["notes"]:
            console.print(f"[dim]#   enforced: {escape(note)}[/]")
    else:
        console.print("[dim]# admin policy: none[/]")
    console.print(yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False))


@config_app.command("path")
def config_path() -> None:
    """Print the user configuration path."""
    console.print(str(user_config_path()))


@config_app.command("sync")
def config_sync(source: str = typer.Option(..., "--from", help="Bundle file, or https URL, with shared model settings"),
                yes: bool = typer.Option(False, "--yes", "-y", help="Apply without asking"),
                dry_run: bool = typer.Option(False, "--dry-run", help="Only show what would change"),
                override_default: bool = typer.Option(False, "--override-default",
                                                      help="Also replace your default model")) -> None:
    """Merge a shared bundle of providers and agent routes into your user config. Never runs automatically."""
    import shutil as _shutil
    import yaml
    from kodex.config.loader import _read_yaml, merge_bundle, read_bundle
    try:
        bundle = read_bundle(source)
        upath = user_config_path()
        current = _read_yaml(upath) if upath.exists() else {}
        merged, changes = merge_bundle(current, bundle, override_default=override_default)
    except (ConfigError, ValueError) as e:
        _fail(str(e))
        return
    if not changes:
        console.print("Already up to date.")
        return
    console.print(f"Changes to {upath}:")
    for c in changes:
        console.print(f"  • {escape(c)}")
    if dry_run:
        return
    if not yes and not typer.confirm("Apply these changes?", default=False):
        raise typer.Exit(1)
    upath.parent.mkdir(parents=True, exist_ok=True)
    if upath.exists():
        _shutil.copy2(upath, upath.with_suffix(".yaml.bak"))
    upath.write_text(yaml.safe_dump(merged, sort_keys=False), encoding="utf-8")
    console.print(f"[green]✔[/] Updated {upath}" + (" (previous version saved as config.yaml.bak)" if
                                                       upath.with_suffix(".yaml.bak").exists() else ""))


@config_app.command("init")
def config_init(force: bool = typer.Option(False, "--force")) -> None:
    """Write a commented sample user configuration."""
    p = user_config_path()
    if p.exists() and not force:
        _fail(f"{p} already exists (use --force to overwrite)")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(SAMPLE_CONFIG, encoding="utf-8")
    console.print(f"[green]✔[/] Wrote {p}. Edit base_url/model_name, then run [bold]kodex models test[/].")


@config_app.command("validate")
def config_validate(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Validate user and project configuration."""
    cfg = _config(_workspace(cwd))
    console.print(f"[green]✔[/] Configuration valid: {len(cfg.all_models())} model(s), "
                  f"permission profile '{cfg.execution.permission_profile.value}'")


# ------------------------------------------------------------------------- agents

@app.command()
def agents() -> None:
    """List agent roles, their model routes and tool scopes."""
    cfg = _config(None)
    t = Table("role", "description", "model", "tools")
    for r in ROLES.values():
        model = cfg.model_for_role(r.name) or "[dim](none configured)[/]"
        t.add_row(r.name, r.description, model, "all" if r.tools is None else f"{len(r.tools)} (read-only)"
                  if r.read_only else str(len(r.tools)))
    console.print(t)


# ----------------------------------------------------------------------- sessions

@sessions_app.callback(invoke_without_command=True)
def sessions_default(ctx: typer.Context) -> None:
    """List sessions for the current project (default)."""
    if ctx.invoked_subcommand is None:
        sessions_list(all_projects=False, cwd=None)


@sessions_app.command("list")
def sessions_list(all_projects: bool = typer.Option(False, "--all"),
                  cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """List recent sessions."""
    from datetime import datetime
    from kodex.sessions.store import SessionStore
    store = SessionStore()
    rows = store.list_sessions(None if all_projects else str(_workspace(cwd)), limit=50)
    if not rows:
        console.print("No sessions." + ("" if all_projects else " (use --all for every project)"))
        return
    t = Table("session", "updated", "status", "title", *(["project"] if all_projects else []))
    for r in rows:
        t.add_row(r.id, datetime.fromtimestamp(r.updated_at).strftime("%Y-%m-%d %H:%M"), r.status,
                  escape((r.title or "-")[:60]), *([r.project_path] if all_projects else []))
    console.print(t)


@sessions_app.command("show")
def sessions_show(session_id: str) -> None:
    """Show a session transcript (messages and tool calls)."""
    from kodex.sessions.store import SessionStore
    store = SessionStore()
    rec = store.get_session(session_id)
    if not rec:
        _fail("Session not found")
        return
    from kodex.sessions.report import usage_summary
    console.print(f"[bold]{rec.id}[/] {rec.project_path} [{rec.status}] model={rec.model}")
    try:
        cfg: KodexConfig | None = load_config(None)
    except ConfigError:
        cfg = None
    console.print(f"[dim]usage: {_usage_line(usage_summary(store.load_events(rec.id), cfg))}[/]")
    for m in store.load_messages(rec.id):
        if m.role == "user":
            console.print(f"\n[bold cyan]user[/] {escape(m.content or '')}")
        elif m.role == "assistant":
            if m.content:
                console.print(f"[bold]assistant[/] {escape(m.content)}")
            for c in m.tool_calls:
                console.print(f"  [cyan]●[/] {c.name} {escape(c.arguments[:200])}")
        else:
            first = (m.content or "").splitlines()[0] if m.content else ""
            console.print(f"    [dim]⎿ {escape(first[:150])}[/]")


@sessions_app.command("delete")
def sessions_delete(session_id: str, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Delete a session and its history (does not touch your files)."""
    from kodex.sessions.store import SessionStore
    store = SessionStore()
    rec = store.get_session(session_id)
    if not rec:
        _fail("Session not found")
        return
    if not yes and not typer.confirm(f"Delete session {rec.id} ({rec.title})?"):
        raise typer.Exit(1)
    store.delete_session(rec.id)
    console.print(f"Deleted {rec.id}")


@sessions_app.command("export")
def sessions_export(session_id: str, output: Path = typer.Option(..., "--output", "-o"),
                    include_transcript: bool = typer.Option(False, "--include-transcript",
                                                            help="Include prompts and model output (may contain code)")
                    ) -> None:
    """Export a redacted diagnostic bundle for a session. Review it before sharing."""
    from kodex.config.loader import secret_values
    from kodex.security.redaction import Redactor
    from kodex.sessions.store import SessionStore
    store = SessionStore()
    rec = store.get_session(session_id)
    if not rec:
        _fail("Session not found")
        return
    from kodex.sessions.report import session_bundle
    cfg = _config(None)
    redact = Redactor(secret_values(cfg))
    bundle = session_bundle(store, rec, cfg, include_transcript=include_transcript)
    output.write_text(redact(json.dumps(bundle, indent=2, default=str)), encoding="utf-8")
    console.print(f"[green]✔[/] Wrote {output}. Nothing was uploaded; inspect the file before sharing it.")


def _usage_line(usage: dict) -> str:
    if not usage["requests"]:
        return "no model requests"
    parts = [f"{usage['requests']} request(s)", f"{usage['total_tokens']:,} tokens "
             f"({usage['prompt_tokens']:,} in / {usage['completion_tokens']:,} out)", f"{usage['model_seconds']}s model time"]
    if usage["requests_without_usage"]:
        parts.append(f"{usage['requests_without_usage']} without usage data")
    if usage["estimated_cost"] is not None:
        parts.append(f"≈{usage['estimated_cost']:.4f} est. cost" + ("" if usage["cost_complete"] else " (partial)"))
    return ", ".join(parts)


# -------------------------------------------------------------------------- index

def _print_index_stats(st: dict) -> None:
    import datetime
    when = datetime.datetime.fromtimestamp(st["updated_at"]).strftime("%Y-%m-%d %H:%M") if st["updated_at"] else "never"
    console.print(f"{st['files']:,} files, {st['symbols']:,} symbols; updated {when}\n[dim]{st['path']}[/]")
    if st["languages"]:
        t = Table("language", "files", "symbols")
        for row in st["languages"]:
            t.add_row(row["language"], f"{row['files']:,}", f"{row['symbols']:,}")
        console.print(t)


@index_app.callback(invoke_without_command=True)
def index_default(ctx: typer.Context) -> None:
    """Show index status (default)."""
    if ctx.invoked_subcommand is None:
        index_status(cwd=None)


@index_app.command("build")
def index_build(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
                full: bool = typer.Option(False, "--full", help="Discard the index and rebuild it from scratch"),
                embeddings: bool = typer.Option(True, "--embeddings/--no-embeddings",
                                                help="Also embed changed files for semantic search (when enabled)")
                ) -> None:
    """Build or update the symbol index (and semantic-search vectors). Only changed files are re-read unless --full."""
    from kodex.context.symbols import open_index
    ws = _workspace(cwd)
    cfg = _config(ws)
    idx = open_index(ws, cfg)
    try:
        if full:
            idx.clear()
        with console.status("Indexing…"):
            r = idx.refresh(rescan=True)
        console.print(f"[green]✔[/] {r['updated']} file(s) indexed, {r['removed']} removed in {r['seconds']}s")
        _print_index_stats(idx.stats())
    finally:
        idx.close()
    if embeddings and cfg.embeddings_provider() is not None:
        _embed(ws, cfg, full)


def _embed(ws: Path, cfg: KodexConfig, full: bool) -> None:
    from kodex.context.embeddings import open_semantic
    sem = open_semantic(ws, cfg)
    try:
        if full:
            sem.index.clear()
        with console.status("Embedding for semantic search…") as status:
            def progress(done: int, total: int) -> None:
                status.update(f"Embedding for semantic search… {done}/{total} files")
            r = asyncio.run(sem.refresh(rescan=True, progress=progress))
        console.print(f"[green]✔[/] {r['updated']} file(s) embedded ({r['chunks']} chunks), {r['removed']} removed "
                      f"in {r['seconds']}s via {cfg.context.embeddings.model}")
    except KodexError as e:
        _fail(f"Embedding failed: {e}")
    finally:
        sem.close()


@index_app.command("status")
def index_status(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Show what the index holds, and the configured language servers."""
    from kodex.context.symbols import index_path, open_index
    ws = _workspace(cwd)
    cfg = _config(ws)
    if not index_path(ws).is_file():
        console.print("No index yet. It is built on first use by the agent, or now with `kodex index build`.")
    else:
        idx = open_index(ws, cfg)
        try:
            _print_index_stats(idx.stats())
        finally:
            idx.close()
    from kodex.context.embeddings import VectorIndex, vector_path
    emb = cfg.context.embeddings
    if cfg.embeddings_provider() is None:
        console.print("Semantic search: off (set context.embeddings to enable it; lexical search always works)")
    elif not vector_path(ws).is_file():
        console.print(f"Semantic search: on ({emb.model} via {emb.provider}); nothing embedded yet")
    else:
        from kodex.context.ignore import IgnoreRules
        from kodex.context.scanner import RepoScanner
        vi = VectorIndex(ws, RepoScanner(ws, IgnoreRules(ws, cfg.context.extra_ignore)), emb)
        try:
            st = vi.stats()
        finally:
            vi.close()
        console.print(f"Semantic search: on ({emb.model} via {emb.provider}); {st['files']} file(s), "
                      f"{st['chunks']} chunk(s), {st['dims'] or '?'} dimensions")
    for s in cfg.lsp_servers:
        console.print(f"Language server [bold]{s.id}[/] ({', '.join(s.languages)}): {escape(' '.join([s.command, *s.args]))}"
                      + ("" if s.enabled else " [dim](disabled)[/]"))


@index_app.command("clear")
def index_clear(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Delete this repository's index files (symbols and semantic-search vectors)."""
    from kodex.context.embeddings import vector_path
    from kodex.context.symbols import index_path
    ws = _workspace(cwd)
    removed = []
    for p in (index_path(ws), vector_path(ws)):
        for x in (p, p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
            if x.exists():
                x.unlink()
                removed.append(x)
    console.print("[green]✔[/] Removed " + ", ".join(str(x) for x in removed) if removed else "No index to remove.")


# ---------------------------------------------------------------------------- mcp

@mcp_app.callback(invoke_without_command=True)
def mcp_default(ctx: typer.Context) -> None:
    """List configured MCP servers (default)."""
    if ctx.invoked_subcommand is None:
        mcp_list(cwd=None)


@mcp_app.command("list")
def mcp_list(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """List configured MCP servers without starting them."""
    from kodex.mcp.manager import describe_server
    cfg = _config(_workspace(cwd))
    if not cfg.mcp_servers:
        console.print("No MCP servers configured. Add `mcp_servers:` to ~/.kodex/config.yaml "
                      "(docs/configuration.md, \"MCP servers\").")
        return
    t = Table("server", "transport", "target", "enabled", "trust", "tools")
    for s in cfg.mcp_servers:
        d = describe_server(s)
        target = d["url"] or " ".join([d["command"] or "", *d["args"]])
        tools = ", ".join(s.tools) if s.tools is not None else "all" + (
            f" except {', '.join(s.disabled_tools)}" if s.disabled_tools else "")
        t.add_row(s.id, d["transport"], escape(target[:60]), "yes" if s.enabled else "no", s.trust, escape(tools))
    console.print(t)


@mcp_app.command("test")
def mcp_test(server: Optional[str] = typer.Argument(None, help="Server id (default: every enabled server)"),
             cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Start MCP servers, list their tools, then stop them. No tool is called."""
    from kodex.mcp.manager import McpManager
    ws = _workspace(cwd)
    cfg = _config(ws)
    servers = [s for s in cfg.mcp_servers if s.enabled and (server is None or s.id == server)]
    if not servers:
        _fail(f"No enabled MCP server named {server!r}" if server else "No enabled MCP servers configured")
        return
    manager = McpManager(servers, ws, pass_env=cfg.execution.pass_env)

    async def probe():
        try:
            await manager.tools()
            return manager.status()
        finally:
            await manager.aclose()

    failed = False
    for st in asyncio.run(probe()):
        if st["error"]:
            failed = True
            err.print(f"[red]✘[/] {st['id']}: {escape(st['error'])}")
            continue
        info = st["server_info"]
        console.print(f"[green]✔[/] {st['id']}: {escape(str(info.get('name', '?')))} {escape(str(info.get('version', '')))}"
                      f" — {len(st['tools'])} tool(s)")
        t = Table("tool", "read-only", "runs without asking (auto profile)", "description")
        for tool in st["tools"]:
            t.add_row(tool["name"], "yes" if tool["read_only"] else "no", "yes" if tool["auto_allowed"] else "no",
                      escape(tool["description"][:70]))
        console.print(t)
    if failed:
        raise typer.Exit(1)


# ------------------------------------------------------------------------- skills

@skills_app.callback(invoke_without_command=True)
def skills_default(ctx: typer.Context) -> None:
    """List skills (default)."""
    if ctx.invoked_subcommand is None:
        skills_list(cwd=None)


@skills_app.command("list")
def skills_list(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """List available skills and whether they are enabled, disabled or chosen automatically."""
    from kodex.skills.loader import discover, skill_dirs
    ws = _workspace(cwd)
    cfg = _config(ws)
    found, errors = discover(ws, include_project=cfg.skills.project_skills)
    t = Table("skill", "source", "status", "selected when", "description")
    for s in found.values():
        status = ("disabled" if s.name in cfg.skills.disabled else "always" if s.name in cfg.skills.enabled
                  else "auto" if cfg.skills.auto else "on request")
        when = ", ".join(list(dict.fromkeys([*s.languages, *s.manifests, *s.keywords]))[:6]) or "-"
        t.add_row(s.name, s.source, status, escape(when), escape(s.description[:70]))
    console.print(t)
    for e in errors:
        err.print(f"[yellow]![/] {e.path}: {escape(e.message)}")
    console.print("[dim]Search path: " + ", ".join(str(p) for _, p in skill_dirs(
        ws, include_project=cfg.skills.project_skills)) + "[/]")


@workflow_app.callback(invoke_without_command=True)
def workflow_default(ctx: typer.Context) -> None:
    """List workflow templates (default)."""
    if ctx.invoked_subcommand is None:
        workflow_list(cwd=None)


@workflow_app.command("list")
def workflow_list(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """List workflow templates from Kodex, ~/.kodex/workflows and the repository's .kodex/workflows."""
    from kodex.workflows.loader import discover, workflow_dirs
    ws = _workspace(cwd)
    cfg = _config(ws)
    found, errors = discover(ws, include_project=cfg.skills.project_skills)
    t = Table("workflow", "source", "agents", "parameters", "description")
    for wf in found.values():
        t.add_row(wf.name, wf.source, " > ".join(dict.fromkeys(x["role"] for x in wf.tasks)),
                  ", ".join(p.name + ("" if p.required else "?") for p in wf.params) or "-", escape(wf.description))
    console.print(t)
    for e in errors:
        console.print(f"[red]✖[/] {escape(str(e.path))}: {escape(e.message)}")
    console.print("[dim]Run: kodex -p --workflow NAME [--var key=value] \"TASK\". Search path: " + ", ".join(
        str(p) for _, p in workflow_dirs(ws, include_project=cfg.skills.project_skills)) + "[/]")


@workflow_app.command("show")
def workflow_show(name: str, cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Print a workflow's task graph."""
    from kodex.workflows.loader import discover
    ws = _workspace(cwd)
    found, _ = discover(ws, include_project=_config(ws).skills.project_skills)
    wf = found.get(name)
    if not wf:
        _fail(f"Unknown workflow {name!r}. Run `kodex workflow` to list them.")
        return
    console.print(f"[bold]{wf.name}[/] ({wf.source}) {wf.path}")
    if wf.description:
        console.print(escape(wf.description))
    for p in wf.params:
        console.print(f"  parameter [bold]{p.name}[/]" + (" (required)" if p.required else f" (default: {escape(p.default or '')})")
                      + (f": {escape(p.description)}" if p.description else ""))
    for task in wf.tasks:
        after = f" [dim]after {', '.join(task.get('depends_on') or [])}[/]" if task.get("depends_on") else ""
        console.print()
        console.print(f"[bold cyan]{task['id']}[/] [dim]{task['role']}[/] {escape(task['title'])}{after}")
        console.print(escape(str(task["objective"]).strip()), highlight=False)


@skills_app.command("show")
def skills_show(name: str, cwd: Optional[Path] = typer.Option(None, "--cwd", "-C")) -> None:
    """Print a skill's instructions exactly as the agent receives them."""
    from kodex.skills.loader import discover
    ws = _workspace(cwd)
    found, _ = discover(ws, include_project=_config(ws).skills.project_skills)
    s = found.get(name)
    if not s:
        _fail(f"Unknown skill {name!r}. Run `kodex skills` to list them.")
        return
    console.print(f"[bold]{s.name}[/] ({s.source}) {s.path}")
    if s.description:
        console.print(escape(s.description))
    if s.commands:
        console.print("Suggested commands (still subject to approval): " +
                      "; ".join(f"{k}: {escape(v)}" for k, v in s.commands.items()))
    console.print()
    console.out(s.body, highlight=False)


# ------------------------------------------------------------------ diff/rollback

def _session_for(ws: Path, session_id: Optional[str]):
    cfg = _config(ws)
    rt = _runtime(cfg)
    sid = session_id
    if not sid:
        recent = rt.store.list_sessions(str(ws), limit=1)
        if not recent:
            _fail("No sessions for this project")
        sid = recent[0].id
    return rt.open_session(ws, session_id=sid)


@app.command()
def diff(session_id: Optional[str] = typer.Option(None, "--session", "-s"),
         cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
         raw: bool = typer.Option(False, "--raw", help="Plain unified diff (for piping / patch)")) -> None:
    """Show the changes Kodex made in a session (default: latest for this project)."""
    from kodex.cli.interactive import show_diff
    s = _session_for(_workspace(cwd), session_id)
    if raw:
        sys.stdout.write(s.diff())
    else:
        show_diff(s, console)


@app.command()
def rollback(paths: list[str] = typer.Argument(None), session_id: Optional[str] = typer.Option(None, "--session", "-s"),
             cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
             force: bool = typer.Option(False, "--force", help="Also overwrite files edited after Kodex"),
             yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Undo Kodex's changes from a session, restoring the original file contents."""
    s = _session_for(_workspace(cwd), session_id)
    changes = s.tracker.changes(paths or None)
    if not changes:
        console.print("Nothing to roll back.")
        return
    for c in changes:
        console.print(f"  {c.status:<8} {c.path}" + ("  [yellow](edited after Kodex)[/]" if c.externally_modified else ""))
    if not yes and not typer.confirm("Restore these files to their state before Kodex changed them?"):
        raise typer.Exit(1)
    restored, skipped = asyncio.run(s.rollback(paths or None, force=force))
    console.print(f"[green]Restored:[/] {', '.join(restored) or 'nothing'}")
    if skipped:
        console.print(f"[yellow]Skipped (changed after Kodex; use --force):[/] {', '.join(skipped)}")


# --------------------------------------------------------------------------- init

@app.command()
def init(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"), force: bool = typer.Option(False, "--force")) -> None:
    """Create a KODEX.md with project instructions (build/test commands are pre-filled when detected)."""
    from kodex.context.ignore import IgnoreRules
    from kodex.context.instructions import KODEX_MD_TEMPLATE
    from kodex.context.scanner import RepoScanner
    ws = _workspace(cwd)
    target = ws / "KODEX.md"
    if target.exists() and not force:
        _fail(f"{target} already exists (use --force)")
    cmds = RepoScanner(ws, IgnoreRules(ws)).repo_map().suggested_commands
    target.write_text(KODEX_MD_TEMPLATE.format(build=cmds.get("build", "<build command>"),
                                               test=cmds.get("test", "<test command>")), encoding="utf-8")
    console.print(f"[green]✔[/] Created {target}. Edit it to describe conventions and commands.")


# ------------------------------------------------------------------------- doctor

def _environment_checks(ws: Path) -> tuple[list[dict], KodexConfig | None]:
    """Local, offline checks shared by `doctor`, `diagnostics export` and GET /api/logs."""
    from kodex.diagnostics import environment_checks
    return environment_checks(ws, load_config)


@app.command()
def doctor(cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
           skip_models: bool = typer.Option(False, "--skip-models")) -> None:
    """Check the installation, configuration, tools and model endpoints."""
    ok = True

    def line(good: bool | None, name: str, detail: str = "") -> None:
        nonlocal ok
        mark = "[green]✔[/]" if good else ("[yellow]![/]" if good is None else "[red]✖[/]")
        ok = ok and good is not False
        console.print(f" {mark} {name:<22} {escape(detail)}")

    checks, cfg = _environment_checks(_workspace(cwd))
    for c in checks:
        line(c["ok"], c["name"], c["detail"])
    if cfg is None:
        raise typer.Exit(1)
    if not cfg.all_models():
        line(False, "models", "none configured — run `kodex models add`")
    elif not skip_models:
        from kodex.llm_gateway.gateway import ModelGateway
        gw = ModelGateway(cfg)
        for p, m in cfg.all_models():
            try:
                ids = asyncio.run(gw.adapter(f"{p.id}/{m.id}").list_models())  # type: ignore[attr-defined]
                line(m.model_name in ids or None, f"model {m.id}", f"{p.base_url} reachable" +
                     ("" if m.model_name in ids else f"; '{m.model_name}' not in /models list"))
            except KodexError as e:
                line(False, f"model {m.id}", str(e)[:160])
    raise typer.Exit(0 if ok else 1)


@metrics_app.command("export")
def metrics_export(output: Optional[Path] = typer.Option(None, "--output", "-o", help="Write JSON here (default stdout)"),
                   days: Optional[float] = typer.Option(None, "--days", help="Only the last N days")) -> None:
    """Counters only: task outcomes, validation, approvals, denials, tool failure rate, model usage.

    Contains no source code, prompts, model output, file paths or project names."""
    import time as _time
    from kodex.sessions.report import metrics_summary
    from kodex.sessions.store import SessionStore
    store = SessionStore()
    try:
        data = metrics_summary(store, since=_time.time() - days * 86400 if days else None)
    finally:
        store.close()
    text = json.dumps(data, indent=2)
    if output:
        output.write_text(text + "\n", encoding="utf-8")
        err.print(f"[green]✔[/] Wrote {output} ({data['sessions']} session(s)). Nothing was sent anywhere.")
    else:
        sys.stdout.write(text + "\n")


@diagnostics_app.command("export")
def diagnostics_export(output: Path = typer.Option(..., "--output", "-o", help="Zip file to write"),
                       cwd: Optional[Path] = typer.Option(None, "--cwd", "-C"),
                       sessions: int = typer.Option(5, "--sessions", min=0, help="Recent sessions to include"),
                       all_projects: bool = typer.Option(False, "--all", help="Sessions from every project"),
                       include_transcript: bool = typer.Option(False, "--include-transcript",
                                                               help="Include prompts and model output (may contain code)")
                       ) -> None:
    """Write environment checks, the redacted config and recent session audit trails to a zip. Nothing is uploaded."""
    from kodex.config.loader import secret_values
    from kodex.security.redaction import Redactor
    from kodex.sessions.report import diagnostics_bundle
    from kodex.sessions.store import SessionStore
    ws = _workspace(cwd)
    checks, cfg = _environment_checks(ws)
    if cfg is None:
        _fail(next(c["detail"] for c in checks if c["name"] == "config"))
        return
    names = diagnostics_bundle(output, cfg=cfg, store=SessionStore(), redact=Redactor(secret_values(cfg)),
                               checks=checks, project=None if all_projects else str(ws), sessions=sessions,
                               include_transcript=include_transcript)
    console.print(f"[green]✔[/] Wrote {output}:")
    for n in names:
        console.print(f"   {n}")
    console.print("Secrets were redacted" + ("" if include_transcript else " and prompts/model output omitted") +
                  ". Nothing was uploaded; inspect the file before sharing it.")


# -------------------------------------------------------------------------- serve

@app.command()
def serve(host: str = typer.Option("127.0.0.1", "--host"), port: int = typer.Option(8484, "--port"),
          allow_remote: bool = typer.Option(False, "--allow-remote", help="Permit binding a non-loopback address"),
          tls_cert: Optional[Path] = typer.Option(None, "--tls-cert", help="PEM certificate (required for remote access)"),
          tls_key: Optional[Path] = typer.Option(None, "--tls-key", help="PEM private key for --tls-cert"),
          insecure: bool = typer.Option(False, "--insecure", help="Allow remote access without TLS (behind a TLS proxy)"),
          exit_with_stdin: bool = typer.Option(False, "--exit-with-stdin", hidden=True,
                                               help="Shut down when stdin closes (used by the desktop shell)")) -> None:
    """Run the local runtime API used by the desktop app (loopback only, token-authenticated)."""
    from kodex.server.app import check_serve_options, serve as run_server
    problem = check_serve_options(host, allow_remote=allow_remote, tls_cert=tls_cert, tls_key=tls_key, insecure=insecure)
    if problem:
        _fail(problem)
    if host not in ("127.0.0.1", "localhost", "::1") and not tls_cert:
        err.print("[yellow]![/] Serving without TLS: the bearer token travels in clear text unless a proxy adds TLS.")
    run_server(host, port, exit_with_stdin=exit_with_stdin, tls_cert=tls_cert, tls_key=tls_key)


@app.command()
def desktop(port: int = typer.Option(0, "--port", help="0 = pick a free port"),
            no_browser: bool = typer.Option(False, "--no-browser", help="Print the URL instead of opening it")) -> None:
    """Open the Kodex desktop UI in your browser (same runtime as the native app; loopback only)."""
    from kodex.server.app import UI_DIR, serve as run_server
    if not (UI_DIR / "index.html").is_file():
        _fail("The desktop UI assets are not installed. Build them with `npm run build` in apps/desktop "
              "(this copies them into the Python package), or install the native desktop app.")
    if port == 0:
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    run_server("127.0.0.1", port, open_browser=not no_browser)


@app.command("mock-server", hidden=True)
def mock_server(script: Optional[Path] = typer.Option(None, "--script"), port: int = typer.Option(8765, "--port")) -> None:
    """Run the deterministic mock OpenAI-compatible server (tests/demos)."""
    from kodex.testing.mock_server import run
    run(str(script) if script else None, port=port)


@app.command()
def version() -> None:
    """Print the Kodex version."""
    console.print(__version__)


# ---------------------------------------------------------------------- dispatch

def main() -> None:
    """`kodex [PATH] [PROMPT]` runs the agent; `kodex <command>` runs a subcommand."""
    commands = {c.name or c.callback.__name__ for c in app.registered_commands} | \
               {g.name for g in app.registered_groups} | {"--help", "-h", "--version"}
    argv = sys.argv[1:]
    if argv and argv[0] == "--version":
        print(__version__)
        return
    if not argv or argv[0] not in commands:
        sys.argv.insert(1, "run")
    try:
        app()
    except KodexError as e:
        err.print(f"[red]✖[/] {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
