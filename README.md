# Kodex

Kodex is a local-first AI coding agent. It connects only to model endpoints you control, such as vLLM, Ollama, LM Studio, llama.cpp or any OpenAI-compatible `/v1/chat/completions` server. Servers that speak the OpenAI Responses API or the Anthropic Messages API work too (`protocol:` in the provider config). You describe a task. Kodex inspects the repository, plans, edits files, runs tests, diagnoses failures and shows a diff for your review. A policy engine outside the model governs every consequential action.

Kodex has no telemetry, needs no cloud accounts and makes no outbound traffic beyond your configured model endpoint. It installs and runs in air-gapped environments.

> Status: **Phases 0–4** from the product specification are done:
> - the runtime, the CLI, the desktop app and multi-agent team mode;
> - enterprise and extensibility: more model protocols, skills, MCP tool servers, a symbol index with language servers, container execution, admin policy and signed distribution.
>
> Both front ends share one runtime and one session store. See [docs/spec-traceability.md](docs/spec-traceability.md).

## Quick start

```bash
# 1. Install (developer install; see "Offline installation" for air-gapped machines)
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'

# 2. Connect a model endpoint (discovers models via /v1/models when available)
kodex models add --base-url http://127.0.0.1:8000/v1
kodex models test            # checks chat, streaming, tool calling, JSON output

# 3. Work on a repository
cd ~/src/my-project
kodex                                        # interactive session
kodex "Fix the failing customer repository tests"
kodex -p "Explain the request flow" --permission read-only   # one-shot, non-interactive
kodex --plan "Add pagination to the customer search API"     # plan → approve → implement
kodex review --base main                     # read-only code review of a branch
```

To serve a model with vLLM and native tool calling (parser names depend on the model):

```bash
vllm serve Qwen/Qwen3-Coder-30B-A3B-Instruct --enable-auto-tool-choice --tool-call-parser qwen3_coder
```

If your server has no tool parser, Kodex still works. With `tool_call_mode: auto` (the default) it recovers tool calls the model writes as text. With `tool_call_mode: text` it drives the model entirely through a text protocol.

## Commands

| Command | Purpose |
|---|---|
| `kodex [PATH] [PROMPT]` | Interactive session (or start with a prompt). `-p` runs non-interactively, `--json` writes NDJSON events, `-r` resumes the latest session, `-s ID` resumes a specific one, `--plan` plans first, `--team` lets the lead agent delegate to a team, `--role`, `--model`, `--permission` |
| `kodex models [list\|add\|test\|discover]` | Manage and probe endpoints |
| `kodex config [show\|init\|validate\|path]` | Effective configuration (user, then project, then env, then flags, then the admin policy) |
| `kodex config sync --from FILE\|URL` | Merge a shared bundle of providers and agent routes into your config (shows changes, asks first) |
| `kodex metrics export [-o FILE] [--days N]` | Aggregate counters for team reporting: outcomes, approvals, denials, tool failures, tokens. No code or prompts |
| `kodex diagnostics export -o FILE.zip` | Redacted support bundle: checks, effective config, recent session audit trails |
| `kodex agents` | Roles, model routes, tool scopes |
| `kodex skills [list\|show]` | Skills: reusable guidance added to the prompt (never permissions) |
| `kodex workflow [list\|show]` | Workflow templates: reusable task graphs for the agent team. Run one with `kodex --workflow bugfix "..."` (`--var key=value` for parameters) |
| `kodex index [build\|status\|clear]` | Local symbol index behind `find_symbol`, `outline` and `find_references`; also embeds files for `semantic_search` when `context.embeddings` is enabled (`--no-embeddings` skips that) |
| `kodex mcp [list\|test]` | MCP tool servers from your user config; `test` starts them and lists their tools |
| `kodex review [--base REV] [--staged]` | Read-only review of a diff |
| `kodex diff [--raw]` / `kodex rollback` | Review or undo the changes Kodex made in a session |
| `kodex sessions [list\|show\|export\|delete]` | Local history, including redacted diagnostic export |
| `kodex init` | Create `KODEX.md` project instructions |
| `kodex doctor` | Check the installation, tools, configuration and endpoints |
| `kodex desktop` | Open the desktop UI in your browser, served by a local runtime (no native install needed) |
| `kodex serve` | Local runtime API (loopback and token only) for the desktop app. Remote access needs `--allow-remote` and `--tls-cert/--tls-key` (or `--insecure` behind a TLS proxy) |

Interactive slash commands: `/diff`, `/rollback`, `/plan`, `/role`, `/model`, `/permission`, `/team`, `/tasks`, `/skill`, `/workflow`, `/status`, `/sessions`, `/new`, `/help`, `/exit`. **Ctrl+C** cancels the running task and kills its child processes. A second Ctrl+C forces cancellation.

Exit codes for `-p`/`--json`: `0` completed, `1` failed or incomplete, `3` completed but validation failed, `130` cancelled.

## Permission profiles

| | read-only | ask (default) | auto (controlled autonomous) |
|---|---|---|---|
| Read and search the workspace | ✔ | ✔ | ✔ |
| Read-only shell commands (`ls`, `git diff`, `rg`) | ✔ | ✔ | ✔ |
| Edit or create files | ✖ | ask | ✔ |
| Build/test/project commands | ✖ | ask (✔ if trusted) | ✔ |
| Delete files, destructive commands, git mutations, network, package installs, system changes, unknown commands | ✖ | ask | ask |
| Privilege escalation (`sudo`, `runas`) | ✖ | ask | ask |
| Paths outside the workspace, `.git/` writes, secrets files | ✖ | ✖ | ✖ |

In non-interactive mode, any action that would ask is denied. Use `execution.trusted_commands` to pre-approve commands such as `npm test`. A repository's `.kodex/config.yaml` and `KODEX.md` can only tighten policy, never loosen it.

## Safety properties

* **Your work is never overwritten.** Before Kodex first edits a file, it snapshots the file, including any uncommitted edits of yours. Diffs show only Kodex's changes. Kodex refuses to edit a file that changed since the agent last read it. Rollback never clobbers a file you edited after Kodex did.
* **Honest results.** The final summary comes from the runtime, not the model. It lists the files changed, the files changed by commands, and each test or build command with its real exit code. When nothing was validated, the summary says "Not validated".
* **Untrusted content.** File contents, command output and tool results are data. The policy is enforced outside the model.
* **Secrets.** Credential-looking files need approval to read and are never edited. Child processes get a scrubbed environment. Secrets are redacted from tool output, logs and exports. API keys come from environment variables, and config files that contain inline secrets are rejected.
* **Root/Administrator.** Shell tools are disabled when Kodex runs elevated, unless `execution.allow_root: true` is set.

See [docs/security.md](docs/security.md).

## Team mode (multi-agent)

Turn it on per task with `--team`, `/team`, the desktop toggle "Use a team of agents", or `team.enabled: true`. The lead agent then gets a `delegate` tool. It splits work into a task graph of specialist agents: implementer, debugger, docs, tester, reviewer, architect and explorer. Each agent has its own transcript, tool scope, model route and budget.

* **Isolation.** In a git project, writing agents work in a disposable worktree created from a snapshot of your current files, uncommitted edits included. Your index, branches and stash are never touched. The tester works in your real workspace, so it tests the merged result. Read-only agents get read-only tools. Outside git, or with `team.isolation: shared`, writing agents take turns in the workspace.
* **Integration.** When an agent finishes, its patch is three-way merged into your workspace through the same change tracker as single-agent edits, so diff review, hunk revert and rollback all still work. With the `ask` profile you approve each merge after seeing its diff. If the patch overlaps edits made since the agent started, nothing is applied. The task is marked "conflict", its patch is kept for review, and the lead is told.
* **Scheduling.** Up to `execution.max_parallel_agents` agents run at once. Dependents wait, and get the reports of the tasks they depend on. If a dependency fails, its dependents are skipped. Writers that declare overlapping files are serialised automatically.
* **Control.** You can stop one agent (`POST /api/sessions/{id}/tasks/{task}/cancel`, or the desktop's Agents tab) or everything (Ctrl+C or "Stop all agents"). Tasks still running when Kodex exits are marked "interrupted" at the next start, and their worktrees are removed.

## Configuration

`~/.kodex/config.yaml` (`kodex config init` writes a commented sample):

```yaml
default_model: local-coder
providers:
  - id: local-vllm
    base_url: http://127.0.0.1:8000/v1
    api_key_env: KODEX_LOCAL_API_KEY      # optional, never the key itself
    models:
      - id: local-coder
        model_name: Qwen/Qwen3-Coder-30B-A3B-Instruct
        context_window: 65536
        max_output_tokens: 8192
        tool_call_mode: auto               # native | text | auto
agent_routes: {reviewer: local-coder}
fallback_models: {local-coder: [backup-model]}
execution:
  permission_profile: ask
  trusted_commands: ["npm test", "dotnet build"]
  max_parallel_agents: 2
team:
  enabled: false                       # default for new tasks
  agents: {implementer: {max_steps: 30, timeout_seconds: 900}}
```

Per project, `KODEX.md` holds instructions and conventions, and `.kodex/config.yaml` holds `test_command`, `build_command`, `lint_command`, `ignore`, `denied_commands`, and an optional stricter `permission_profile`. Full reference: [docs/configuration.md](docs/configuration.md).

## Desktop app

The desktop app (`apps/desktop`, Tauri + React + TypeScript) is a front end for the same runtime as the CLI.
It covers the workflows that are clearer visually than in a terminal:

* a timeline of what the agent read, ran and changed, with live command output
* an approval dock for edits, commands and plans: allow once, allow for this session, or deny with a message
* a diff review with per-hunk revert, line comments sent back as revision requests, and a per-file "reviewed" state
* plan, terminal and test panels, per-session model and permission switches, and an emergency "Stop all agents"
* model onboarding (connect an endpoint, find its models, run the capability test)
* editable agent settings (model routes, team mode, per-role budgets) and security settings (profile, trusted and denied commands), within any admin policy
* a Logs panel (health checks plus recent warnings, errors and blocked actions) and keyboard shortcuts (Settings → Shortcuts, or Ctrl/⌘+/)

Two ways to run it:

```bash
kodex desktop                                  # browser mode: serves the built UI on a loopback port and opens it
cd apps/desktop && npm ci && npm run tauri build   # native app (needs Rust; on Linux, libwebkit2gtk-4.1-dev)
```

Signed Windows, macOS and Linux installers are built with `packaging/desktop/build.ps1` and `build.sh`; see
[packaging/desktop/README.md](packaging/desktop/README.md) for code signing and the CI matrix.

The native shell finds `kodex` (via `KODEX_BIN`, next to its executable, in `~/.kodex/venv`, or on `PATH`). It starts `kodex serve` on
a free loopback port with a fresh random token and passes the token to the UI over IPC, never in a URL. The
runtime exits when the shell does, even if the shell crashes. Before exiting, the shell cancels running work.

Front-end development: `kodex serve --port 8484`, then `npm run dev` in `apps/desktop`. `npm test` runs the
unit tests. `npm run e2e` drives the built UI in Chromium against a real runtime and the mock model: onboarding,
a task with approvals, diff review, hunk revert, the panels, reload, and narrow windows.

## Offline installation

```bash
packaging/offline/build_bundle.sh python3.12     # on a connected machine (same OS/arch/Python as targets)
# transfer kodex-offline-*.tar.gz, then on the target:
./install.sh                                      # pip --no-index from bundled wheels, checksums verified
```

`build_bundle.ps1` and `install.ps1` do the same on Windows.

To sign a bundle, pass `--sign-key KEY` to `build_bundle.sh` (`-SignKey` to the PowerShell script); `KEY` is an OpenSSH private key. The build writes `SHA256SUMS.sig`. On the target, run `./install.sh --pubkey kodex-signing.pub` (`install.ps1 -PubKey ...`). The installer checks the signature, then the checksums, and refuses any wheel not listed in `SHA256SUMS`. Get the public key through a separate channel from the bundle.

## Development

```bash
.venv/bin/python -m pytest -q          # unit, integration and end-to-end tests (deterministic mock model)
kodex mock-server --script s.json      # scripted OpenAI-compatible server for demos and evaluation
```

Architecture: [docs/architecture.md](docs/architecture.md). Desktop and runtime API: [docs/runtime-api.md](docs/runtime-api.md).
