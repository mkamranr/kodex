# Configuration reference

Files and precedence, lowest to highest:

1. Built-in defaults
2. `~/.kodex/config.yaml` (or `$KODEX_HOME/config.yaml`): **user config**, the only place that can loosen policy
3. `<project>/.kodex/config.yaml`: **project config**, limited keys, tighten-only
4. Environment variables: `KODEX_MODEL`, `KODEX_PERMISSION`, `KODEX_HOME`
5. CLI flags: `--model`, `--permission`, `--max-steps`, …
6. Admin policy: `KODEX_POLICY_FILE`, else `%ProgramData%\kodex\policy.yaml` (Windows) or `/etc/kodex/policy.yaml`. It is applied last and can only tighten (see [Admin policy](#admin-policy)).

Unknown keys are errors. Keys that look like secrets (`api_key`, `token`, `password`, …) with literal values are rejected: use `api_key_env` or `${ENV}` references in `headers`.

## User config

```yaml
default_model: local-coder          # model id (or provider/model)
providers:
  - id: local-vllm
    protocol: openai-chat-completions   # or openai-responses (POST /responses, store: false)
                                        # or anthropic-messages (POST /messages, x-api-key + anthropic-version)
    base_url: http://127.0.0.1:8000/v1
    api_key_env: KODEX_LOCAL_API_KEY
    headers: {X-Tenant: "${TENANT_ID}"}
    timeout_seconds: 180
    connect_timeout_seconds: 10
    verify_tls: true
    ca_bundle: /etc/ssl/internal-ca.pem
    max_retries: 2                  # transient errors (connect, timeout, 408/429/5xx) before any output
    models:
      - id: local-coder
        model_name: Qwen/Qwen3-Coder-30B-A3B-Instruct   # as exposed by the server
        context_window: 65536
        max_output_tokens: 8192
        temperature: 0.2
        top_p: null
        tool_call_mode: auto        # native: OpenAI tools API | text: Kodex text protocol | auto: native + recover text calls
        capabilities:
          streaming: true
          tools: true               # false forces text protocol
          parallel_tool_calls: true
          json_mode: false
          system_role: true         # false merges system prompt into the first user message
        thinking: default           # reasoning models: default | off | low | medium | high (see below)
        extra_body:                 # merged into every request (server-specific options; overrides `thinking`)
          top_k: 20
        cost_per_1k_input: 0.0      # optional; only for the local cost estimate in usage summaries
        cost_per_1k_output: 0.0

agent_routes:                       # role -> model id; unset roles use default_model
  reviewer: second-model
fallback_models:                    # used when a model fails transiently before producing output
  local-coder: [backup-coder]

execution:
  permission_profile: ask           # read-only | ask | auto
  workspace_only: true
  shell: null                       # bash | sh | pwsh | powershell | cmd (default: bash/sh, pwsh/powershell on Windows)
  shell_timeout_seconds: 120
  max_output_chars: 30000
  max_steps: 40
  max_consecutive_tool_errors: 5
  trusted_commands: ["npm test", "dotnet build"]   # token-prefix match, every pipeline segment must match
  denied_commands: ["make deploy"]
  allow_root: false
  plan_approval: false              # always plan → approve → implement
  pass_env: []                      # env vars to expose to commands despite scrubbing
  max_parallel_agents: 2            # team mode: agents running at once
  sandbox: native                   # native | container (see "Container execution" below)
  container:
    runtime: auto                   # auto (docker, then podman) | docker | podman | path
    image: ""                       # required for sandbox: container, e.g. mcr.microsoft.com/dotnet/sdk:8.0
    network: none                   # none | bridge
    extra_mounts: []                # host:container[:ro], e.g. ~/.cache/pip:/root/.cache/pip
    memory: null                    # e.g. 4g
    cpus: null
    user: null                      # default on Linux/macOS: your uid:gid
    workdir: /work

context:
  max_file_bytes: 1000000
  max_read_lines: 2000
  extra_ignore: ["*.generated.cs"]
  output_reserve_ratio: 0.1         # safety margin of the context window

privacy:
  telemetry: false                  # cannot be enabled
  external_network: disabled        # disabled | ask (enables fetch_url; every request asks)
  allowed_hosts: []                 # e.g. ["docs.python.org", "*.microsoft.com"]; empty = any public host

skills:                             # guidance packages (spec §7.8), see "Skills" below
  auto: true                        # pick skills by repo language/manifest and prompt keywords
  enabled: []                       # always include these
  disabled: []                      # never include these (wins over everything)
  max_auto: 3                       # cap on automatically selected skills
  project_skills: true              # load <repo>/.kodex/skills

lsp_servers:                        # optional language servers for exact references (user config only)
  - id: pyright
    command: pyright-langserver
    args: ["--stdio"]
    languages: [Python]

mcp_servers:                        # MCP tool servers (user config only), see "MCP servers" below
  - id: github
    command: npx
    args: ["-y", "@modelcontextprotocol/server-github"]
    env_allow: [GITHUB_PERSONAL_ACCESS_TOKEN]

team:                               # multi-agent mode (see architecture.md, "Multi-agent team mode")
  enabled: false                    # default for new tasks; --team / /team / the desktop toggle override it
  max_tasks_per_delegation: 8       # 1-32
  agent_timeout_seconds: 1800       # per delegated agent
  isolation: worktree               # worktree | shared (shared is also used outside git)
  agents:                           # per-role budgets; unset values use the defaults above
    implementer: {max_steps: 30, timeout_seconds: 900, max_tokens: 200000}
    reviewer: {max_steps: 15}
```

`max_tokens` counts prompt and completion tokens across an agent's requests. It is only enforced when the server reports usage. Team settings live only in the user config. A project's `.kodex/config.yaml` cannot set them.

### Thinking models

Reasoning models (Qwen3, gpt-oss and similar) can spend minutes thinking before each action, and on a slow server a single step can use the whole `max_output_tokens` budget without doing anything. `thinking` controls this per model:

| Value | Sent to the server |
|---|---|
| `default` | nothing; the server decides |
| `off` | `chat_template_kwargs: {enable_thinking: false}` (Responses API: `reasoning.effort: minimal`) |
| `low`, `medium`, `high` | `reasoning_effort: <value>` (Responses API: `reasoning.effort`) |

`extra_body` is applied afterwards and wins. The Anthropic Messages adapter ignores `thinking`.

When a step ends at the output limit with only reasoning, Kodex keeps the reasoning as notes, tells the model to act, and runs the retry with thinking off (for models whose `thinking` is set to something other than `default`). If that happens twice in a row the task stops with an explanation. Choose `off` when the server is slow (a few tokens per second).

## Project config (`.kodex/config.yaml`)

```yaml
test_command: dotnet test MySolution.sln
build_command: dotnet build MySolution.sln
lint_command: null
ignore: ["legacy/vendor/**"]
denied_commands: ["dotnet ef database update"]
permission_profile: read-only       # only applied if stricter than the user's
disabled_skills: ["react-typescript"]  # a project may disable skills, never enable them
```

Project commands are used as the default for `run_tests`. They are **not** pre-approved: a repository cannot trust its own commands, so in `ask` they still require approval unless they match your user-level `trusted_commands`. If none are set, Kodex detects defaults from manifests (pyproject, package.json, *.sln/*.csproj, go.mod, Cargo.toml, pom.xml, Gradle, Makefile).

## Skills

A skill is a folder containing `SKILL.md`: YAML frontmatter followed by Markdown guidance.

```markdown
---
name: house-style                 # lowercase letters, digits, dashes; defaults to the folder name
description: Our API conventions
languages: [Python]               # auto-select when the repo uses these languages
manifests: [pyproject]            # ... or has these manifest kinds
keywords: [endpoint, api]         # ... or the prompt contains these words
commands: {test: "pytest -q"}     # suggestions shown to the model; never pre-approved
---
Use FastAPI routers per resource ...
```

Search path, later overriding earlier: built-in skills, `~/.kodex/skills/`, `<repo>/.kodex/skills/`. Invalid skills are reported by `kodex skills list` and skipped. Explicit requests (`kodex --skill NAME`, `/skill NAME` in the REPL, `skills` in the API message body) come first, then `skills.enabled`, then keyword and repository matches up to `max_auto`. Selected skills are added to the system prompt with a size cap and announced with a `skills.selected` event.

Skills never change permissions. Their commands are not trusted commands and go through the policy engine like any other; repository skills are treated as untrusted content.

## Workflow templates

A workflow is a reusable task graph for the agent team: `kodex --workflow bugfix "login fails on empty passwords"`, `/workflow bugfix ...` in a session, or the workflow picker in the desktop composer. Kodex ships `bugfix` (tester, then debugger, then reviewer), `feature` (planner, then implementer, then tester and docs, then reviewer) and `test-coverage` (analyst, then tester, then reviewer). Add your own as YAML files in `~/.kodex/workflows/` or `<repo>/.kodex/workflows/`. A file in a later location replaces one with the same name; repository workflows follow `skills.project_skills`.

```yaml
name: api-change
description: Change an API endpoint, update its clients, and review
params:
  endpoint: {description: The endpoint to change}          # required (no default)
  service: {description: Service folder, default: services/api}
tasks:                                                     # same fields as the delegate tool
  - id: server
    role: implementer
    title: Change the endpoint
    objective: "In {{service}}, change {{endpoint}} as requested: {{prompt}}"
    files: ["{{service}}/routes.py"]
  - id: clients
    role: implementer
    title: Update the clients
    objective: "Update every caller of {{endpoint}} for this change: {{prompt}}"
    depends_on: [server]
  - id: review
    role: reviewer
    title: Review
    objective: Review the endpoint change and its callers for compatibility problems.
    depends_on: [clients]
```

Pass parameters with `--var endpoint=/orders` or `/workflow api-change endpoint=/orders <task>`. `kodex workflow list` shows the templates and any file that failed validation. A template is validated before anything starts: roles must be known, ids unique, dependencies acyclic and placeholders declared. A workflow runs through the normal delegation path, with the same roles, budgets, worktree isolation, approvals and policy as tasks the lead delegates itself. It cannot change permissions; in read-only mode, writer roles are rejected. Once the graph finishes, the lead agent checks the outcome and writes the final report.

## Container execution

With `execution.sandbox: container`, `run_command` and `run_tests` run inside a fresh container instead of on your machine:

```yaml
execution:
  sandbox: container
  container:
    image: python:3.12-slim
    extra_mounts: ["~/.cache/pip:/root/.cache/pip"]
```

The workspace is mounted at `/work` and the command's working directory maps under it. The network is off unless `network: bridge`. Kodex checks the runtime with `kodex doctor`. Approvals work exactly as in native mode. Only the user config can choose the sandbox.

## Web pages (`fetch_url`)

`fetch_url` is offered to the agent only with `privacy.external_network: ask`. Every request then asks for approval ("for this session" approves one host), and `privacy.allowed_hosts` can restrict it further. It refuses private and local addresses unless the host is listed, returns readable text rather than HTML, and caps responses. Nothing else in Kodex uses the network.

## Code index and language servers

The agent's `find_symbol`, `outline` and `find_references` tools use a local index of definitions. It is kept in `~/.kodex/index/<hash>.db`, one file per repository, and nothing leaves the machine. It is built the first time a tool needs it, or ahead of time with `kodex index build`, and updates itself incrementally as files change. `kodex index status` shows what it holds; `kodex index clear` deletes it. Ignored paths, files over 1 MB and secret-looking files are never indexed.

Python is parsed exactly with the standard library. TypeScript/JavaScript, C#, Java, Kotlin, Go and Rust use declaration patterns, which are good for navigation but not a compiler. For exact references, add a language server:

```yaml
lsp_servers:
  - id: tsserver
    command: typescript-language-server
    args: ["--stdio"]
    languages: [TypeScript, JavaScript]  # names as shown by `kodex index status`
    env_allow: []                        # credentials are scrubbed from its environment unless listed
    initialization_options: {}
    timeout_seconds: 30
    startup_timeout_seconds: 60
```

Language servers start on first use, run in the workspace, and stop when Kodex exits. Kodex only asks them for references; it never applies their edits. If a server is missing or fails, `find_references` falls back to a whole-word search and says so. Delegated team agents use the index (in memory, for their temporary worktree) but not language servers.

### Semantic search (optional)

By default the agent finds code with exact-text `search` and the symbol index. To also let it search by meaning, point Kodex at an OpenAI-compatible `/v1/embeddings` endpoint, normally a local one (vLLM, llama.cpp, Ollama, TEI):

```yaml
context:
  embeddings:
    enabled: true
    provider: local        # id of an entry in `providers`; its base_url, key and TLS settings are used
    model: bge-small-en    # the embedding model name the endpoint expects
    chunk_lines: 60        # lines per window
    overlap_lines: 10
    batch_size: 32
    max_files: 5000
    max_file_bytes: 200000
```

The agent then gets a `semantic_search` tool. Files are split into overlapping line windows and embedded incrementally (only changed files are re-sent; changing `model` re-embeds everything). The vectors go in `~/.kodex/index/<hash>.vec.db` together with paths and line ranges. No source text is stored there: snippets are read from the workspace when a search runs. Ignored, secret-looking and binary files are skipped, and each window is redacted before it is sent. `kodex index build` embeds ahead of time (`--no-embeddings` skips it), `kodex index status` reports it, and `kodex index clear` deletes it. If the endpoint fails, the tool says so and the agent falls back to `search`. Installing `numpy` makes ranking faster on large repositories; it works without it. An admin policy whose `allowed_model_hosts` excludes the embeddings provider turns semantic search off.

## MCP servers

Kodex can use tools from [Model Context Protocol](https://modelcontextprotocol.io) servers. Only your user config can declare servers, so a repository cannot start processes.

```yaml
mcp_servers:
  - id: docs                        # lowercase; tools appear as mcp__docs__<tool>
    command: my-docs-server         # stdio transport: started in the workspace, stopped when Kodex exits
    args: ["--index", "/srv/docs"]
    env_allow: [DOCS_TOKEN]         # credentials are scrubbed from the environment unless listed here
    env: {LOG_LEVEL: warn}          # extra non-secret variables
    trust: ask                      # ask (default) | auto_read
    tools: null                     # only expose these tools (default: all)
    disabled_tools: [delete_page]
    timeout_seconds: 60             # per call
    startup_timeout_seconds: 30
  - id: tracker
    url: https://mcp.example.com/mcp  # streamable HTTP transport
    headers_env: {Authorization: TRACKER_AUTH}   # header -> environment variable holding its value
    enabled: false
```

Every call is checked by the permission profile:

| Profile | MCP tool calls |
|---|---|
| read-only | Denied, and the tools are not offered |
| ask | Ask for each call, or approve one tool for the rest of the session |
| auto | Same as ask, except that read-only tools run without asking on a server with `trust: auto_read` |

`auto_read` relies on the server's own read-only annotation, so set it only for servers you trust. Use `kodex mcp test` to start the servers and see their tools and annotations. A server that fails to start produces a warning and the task continues without its tools. Delegated team agents don't get MCP tools.

## Admin policy

Administrators can install a machine-wide policy. Every rule removes capabilities. None can add them, and the policy is applied after user, project, environment and CLI settings.

```yaml
# /etc/kodex/policy.yaml  or  %ProgramData%\kodex\policy.yaml
max_permission_profile: ask          # nobody may use auto; sessions and the desktop app are capped too
denied_commands: ["curl", "wget"]    # added to everyone's denied commands
allow_trusted_commands: false        # ignore users' trusted_commands
forbid_root: true                    # ignore execution.allow_root
require_container: true              # every command runs in a container...
container_image: python:3.12-slim    # ...using this image when the user has none
external_network: disabled           # fetch_url off (or: allowed_hosts: ["docs.internal.example"])
allowed_mcp_servers: [jira]          # other MCP servers are removed ([] removes all)
allowed_lsp_servers: [pyright]
allowed_model_hosts: ["*.corp.example", "localhost"]   # providers elsewhere are removed, with their routes
disabled_skills: [code-review]
project_skills: false                # repositories cannot supply skills
```

`kodex config show`, `kodex doctor`, `GET /api/config` (`admin_policy`) and the desktop Security settings show where the policy came from and what it changed. Kodex fails closed: if the policy file is unreadable, or has invalid or unknown keys, it stops with an error instead of running without the policy. In the desktop app, settings the policy forbids are disabled. `PATCH /api/config` refuses them rather than saving a value that would be overridden anyway.

## Shared model settings (`kodex config sync`)

```bash
kodex config sync --from https://config.corp.example/kodex/team.yaml --dry-run   # show what would change
kodex config sync --from team.yaml            # asks before writing; --yes to skip, --override-default to adopt its default model
```

A bundle may contain only `providers`, `agent_routes`, `fallback_models` and `default_model`. Keys follow the user-config schema, with no inline secrets: providers name an `api_key_env`. Bundles are read from a file or an `https://` URL (1 MB limit, no redirects). Providers are merged by id and routes by role. Your default model is kept unless you pass `--override-default`. The previous file is saved as `config.yaml.bak`. Nothing syncs automatically.

## Settings editable from the desktop app

Settings → Agents and Settings → Security write the user config through `PATCH /api/config`. The editable settings are:
- the permission profile, trusted and denied commands, and plan approval;
- `agent_routes`;
- team mode, isolation and tasks per delegation;
- per-role budgets (`team.agents.<role>`: `max_steps`, `timeout_seconds`, `max_tokens`).

Everything else stays a file edit. Changes apply to new sessions.

## KODEX.md

Free-form project instructions sent to the agent: overview, build and test commands, conventions, files to leave alone. `kodex init` creates a template. `~/.kodex/KODEX.md` holds personal instructions for all projects. These instructions never change permissions.
