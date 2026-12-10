# Command-line reference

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
