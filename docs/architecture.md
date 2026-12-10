# Architecture

```
 CLI (Typer/Rich) ──────┐            Desktop app (Tauri+React)
  interactive / -p / --json          │ HTTP + SSE, loopback, bearer token
                        │            ▼
                        │      server/app.py  (FastAPI local runtime API)
                        ▼            │
             runtime/engine.py — KodexRuntime / Session  ◄── the only agent loop
               │  agent loop · plan→approve→implement · cancellation · summaries
               │
   ┌───────────┼──────────────┬───────────────┬──────────────┬─────────────┐
   ▼           ▼              ▼               ▼              ▼             ▼
llm_gateway  tools/        security/       context/       sessions/    runtime/
 adapters    registry +    policy engine,  ignore rules,  SQLite store changes.py (snapshots,
 routing,    built-ins,    command risk,   scanner,       (sessions,   diff, rollback)
 fallback,   shell runner, path bounds,    repo map,      messages,    budget.py (context fit)
 capability  git helpers   redaction       search,        events,      bus.py (events/audit)
 probe                                     KODEX.md       snapshots)   approvals.py
```

## Package responsibilities

| Package | Responsibility |
|---|---|
| `config` | Typed configuration (Pydantic, unknown keys rejected). Precedence: defaults < user < project (restricted, tighten-only) < env < flags < admin policy (tighten-only, fails closed). Inline secrets rejected. Also: `config sync` bundles, and `update_user_config` behind `PATCH /api/config`. |
| `diagnostics` | Offline environment checks shared by `kodex doctor`, `diagnostics export` and `GET /api/logs`. |
| `llm_gateway` | Provider-neutral types. `openai_chat.py` normalises server differences: tool-call deltas with or without index or id, arguments as string or object, `reasoning_content`, servers that ignore `stream`, missing `system` role support. It retries transient failures before any output and recovers text-emitted tool calls. `gateway.py` handles role routing and fallback models. `capabilities.py` runs a live probe. |
| `context` | `.gitignore` (nested), `.kodexignore` and built-in excludes, binary, oversized and secret detection, incremental scanner, repository map, ripgrep or Python search, `KODEX.md` loading. |
| `security` | `paths.py`: workspace boundary (symlink-safe, `.git` protected). `commands.py`: shell risk classification across POSIX, cmd and PowerShell, including pipelines, substitutions and inline `bash -c`/`pwsh -Command`. `policy.py`: allow/ask/deny per profile. `redaction.py`. |
| `tools` | Tool contract: JSON schema from Pydantic (flattened for local tool parsers), validated arguments, timeout, bounded and redacted output, audit events. Built-ins: `list_dir`, `read_file`, `search`, `find_files`, `repo_map`, `write_file`, `edit_file`, `delete_file`, `run_command`, `run_tests`, `git_status`, `git_diff`, `git_log`, `view_changes`, `update_plan`. |
| `runtime` | `engine.py`: sessions and the agent loop. `changes.py`: snapshots and rollback. `budget.py`: context fitting. `bus.py`: event fan-out and audit persistence. `approvals.py`: pluggable approvers (terminal, HTTP futures, deny-all). |
| `sessions` | SQLite (WAL) persistence: sessions, transcript, audit events, file snapshots. |
| `agents` | Role definitions over the shared runtime: orchestrator, analyst, planner, implementer, tester, reviewer. |
| `server` | Local runtime API for the desktop app. |
| `cli` | Terminal UI, approval prompts, Ctrl+C handling, NDJSON output. |

## Agent loop (one turn)

1. Persist the user message. Rebuild the system prompt from role, environment, live repository map, git state, project commands and `KODEX.md`.
2. Fit history to `context_window - max_output - tool schemas - margin`. Elide old tool outputs first, then drop the oldest whole steps (tool results stay paired with their calls), then truncate.
3. Stream from the model, racing the cancel signal. Text deltas go out as events.
4. If there are no tool calls, the turn is complete. An empty response gets one nudge and then fails.
5. Execute tool calls in order: validate, apply policy (allow, ask the approver, or deny), run, then bound and redact the output.
6. Commit the assistant message and all of its tool results in one SQLite transaction. A crash never leaves a half-written step, and `repair_transcript` closes calls left unanswered by an interruption.
7. Guards: step limit, a cap on consecutive failed tool steps (catches models with broken tool calling), repeated-call detection.
8. Finish: the runtime-computed summary covers changes, files changed by commands, and validations with real exit codes.

`--plan` (or `execution.plan_approval`) runs the read-only **planner** role first, asks for plan approval, then continues in the same session as the **implementer**.

## Multi-agent team mode

* Roles are pure configuration (prompt and tool scope) over one runtime, and `agent_routes` routes roles to models.
* The lead's `delegate` tool (`tools/delegate.py`) hands tasks to `TeamRunner` (`agents/team.py`). Each task runs as a `ChildAgent` with its own transcript, role, model route and budget, with bounded parallelism and dependencies.
* Writers run in detached worktrees (`agents/worktree.py`), and their patches are merged three-way with conflict detection. The tester runs in the shared workspace, and the reviewer is read-only.
* Events carry `agent`, `turn_id` and `task_id`, so the timeline and task graph can show delegation. The task graph is persisted in the `tasks` table.

## Usage and diagnostics

`sessions/report.py` builds everything from the local audit trail. `usage_summary` aggregates `model.response` events. `session_bundle` and `diagnostics_bundle` produce the redacted exports behind `kodex sessions export`, `kodex diagnostics export` and `GET /api/sessions/{id}/export`.
