# Local runtime API (for the desktop app)

Start it with `kodex serve [--port 8484]` (or `kodex desktop`, which also serves the built UI at `/` and opens it). The desktop shell adds `--exit-with-stdin`, so the runtime shuts down when the shell's pipe closes. The server writes `~/.kodex/runtime.json` (`{host, port, token, pid}`, mode 0600) and removes it on shutdown. Send the token as `Authorization: Bearer <token>` (or `X-Kodex-Token`). The SSE endpoint also accepts `?token=`, because `EventSource` cannot set headers.

| Method & path | Body / query | Result |
|---|---|---|
| `GET /api/health` | | `{status, version}` (no auth) |
| `GET /api/config` | `project_path?` | models, routes, permission profile, execution, privacy and team settings (no secrets), and `admin_policy` (`{path, policy, notes}` or null) |
| `PATCH /api/config` | `{permission_profile?, trusted_commands?, denied_commands?, plan_approval?, agent_routes?, team?}` | writes the user config. Body rules: `agent_routes` values of null or `""` remove a route; `team` is merged and `team.agents.<role>: null` resets that role's budget. Everything is validated against the full schema before anything is written. Returns the `GET /api/config` body plus `{changed, config_path}`. 400 if a key is not editable, a value is invalid, or the admin policy forbids it |
| `GET /api/logs` | `project_path?`, `limit?` (max 500) | `{checks: [{ok, name, detail}], events: [{id, ts, level: warning\|error\|denied, message, session_id, session_title, project_path, agent}]}`. Checks are the same as `kodex doctor` without contacting models; events are the newest warnings, errors and policy denials |
| `GET /api/skills` | `project_path?` | `{skills: [{name, description, source, path, languages, manifests, keywords, commands, chars, status}], errors, config}`; `status` is `auto`, `always`, `disabled` or `on_request` |
| `GET /api/index` | `project_path` | `{index: {path, files, symbols, languages, updated_at} \| null, lsp_servers: [{id, languages, command, running, error}], embeddings: {enabled, provider, model, stats: {files, chunks, dims, model, updated_at} \| null}}` (404 if the folder does not exist) |
| `POST /api/index/rebuild` | `{project_path, full?, embeddings?}` | updates the symbol index (or with `full`, rebuilds it). With `embeddings: true` and semantic search enabled, also embeds changed files. Returns `{result: {updated, removed, files, seconds, embeddings?: {updated, removed, chunks, files, seconds}}, index, lsp_servers, embeddings}` |
| `GET /api/mcp` | `project_path?` | `{servers: [{id, transport, command, args, url, enabled, trust, tools, disabled_tools, env_allow, env (names only), headers_env, timeout_seconds, status}]}`; `status` (`{running, error, server_info, tools}`) is set once the project's servers have started |
| `POST /api/mcp/{id}/test` | `{project_path?}` | starts the server in a scratch manager, lists its tools, stops it: `{id, running, error, server_info, tools: [{name, tool, description, read_only, auto_allowed}]}` (404 if unknown) |
| `GET /api/agents` | | roles with descriptions, model routes, tool scopes, `delegable`, `writer` and budget `limits` |
| `POST /api/models` | `{base_url, model_name, model_id?, api_key_env?, context_window?, tool_call_mode?, thinking?, make_default?}` | adds the model to the user config, `{id, path}` |
| `POST /api/models/default` | `{id}` | sets the default model |
| `POST /api/models/discover` | `{base_url, api_key_env?}` | `{models}` from the endpoint's `/v1/models` |
| `POST /api/models/{ref}/test` | | capability report |
| `GET /api/projects` | | recently used projects `{path, name, last_used, exists}` |
| `GET /api/projects/info` | `path` | git summary, repo map, detected commands, instruction files |
| `POST /api/cancel-all` | | cancels every running session `{cancelled}` |
| `GET /api/sessions` | `project_path?`, `limit?` | session records (+`running`) |
| `POST /api/sessions` | `{project_path, role?, model?, permission_profile?}` | session record (201) |
| `GET /api/sessions/{id}` | | `{session, usage, running, messages, pending_approvals, last_result, effective{permission_profile, model, role}}` (`usage`: requests, tokens, model seconds, `requests_without_usage`, `estimated_cost`, `by_model`, `by_task`) |
| `GET /api/sessions/{id}/export` | `include_transcript?` (bool) | redacted diagnostic bundle (same as `kodex sessions export`), served as an attachment |
| `PATCH /api/sessions/{id}` | `{permission_profile?, model?, role?, title?, team?}` | per-session settings (409 while running) |
| `DELETE /api/sessions/{id}` | | `{deleted}` |
| `POST /api/sessions/{id}/messages` | `{prompt, role?, plan_first?, team?, skills?, workflow?, workflow_vars?}` | 202; task runs in background (409 if busy). With `workflow`, the template's task graph runs first and the lead agent then reports. The template is resolved before anything starts: 404 for an unknown workflow, 400 for missing or unknown parameters |
| `GET /api/workflows` | `project_path?` | `{workflows: [{name, description, source, path, params: [{name, description, default, required}], roles, task_count, tasks}], errors}` |
| `GET /api/sessions/{id}/events` | | **SSE** live events (`event: <type>`, `data: <Event JSON>`) |
| `GET /api/sessions/{id}/history` | `types?` (comma list) | persisted audit events |
| `GET /api/sessions/{id}/approvals` | | pending approval requests |
| `POST /api/sessions/{id}/approvals/{approval_id}` | `{choice: approve\|approve_session\|deny, message?}` | `{resolved}` |
| `POST /api/sessions/{id}/cancel` | | stops the agent, its child processes and pending approvals |
| `GET /api/sessions/{id}/changes` | | per-file diff, `hunks[]`, status, +/-, `pre_dirty`, `externally_modified`, `review` |
| `POST /api/sessions/{id}/review` | `{path, state: accepted\|pending}` | stores the review mark; it clears itself if the file changes again |
| `POST /api/sessions/{id}/revert-hunk` | `{path, hunk, force?}` | undoes one hunk (409 if the file changed since Kodex wrote it) |
| `POST /api/sessions/{id}/rollback` | `{paths?, force?}` | `{restored, skipped}` |
| `GET /api/sessions/{id}/tasks` | | delegated tasks: `{id, key, role, title, status, depends_on, spec, result, child_session_id, created_at, started_at, finished_at, running}` |
| `POST /api/sessions/{id}/tasks/{task_id}/cancel` | | stops one agent; the others continue (409 if it is not running) |

## Event types

`turn.started`, `message.delta`, `reasoning.delta`, `message.completed`, `tool.call`, `tool.output` (streamed command output), `tool.result`, `approval.requested`, `approval.decided`, `policy.denied`, `plan.updated`, `file.changed`, `model.request`, `model.response`, `retry`, `warning`, `error`, `cancelled`, `summary`, `skills.selected` (`{skills: [{name, source}], unknown}`), `turn.completed`, `task.graph` (a delegation started: the whole graph), `task.updated` (one task changed status or result).

Events from a delegated agent are published on the parent session's stream with `agent` set to the role and `data.task_id` set. Approval requests from agents carry `details.agent`, `details.task_id` and `details.isolated`. Merging an isolated agent's work asks with `kind: "integration"` and a preview `diff`.

Every event has the shape `{type, session_id, turn_id, agent, data, ts}`. `summary.data` matches `TurnResult.to_dict()`: status, final text, validation status, validations with exit codes, changes, files changed by commands, and plan. The CLI's `--json` mode emits the same events as NDJSON.

## Desktop app connection and security

* The UI is served with `Content-Security-Policy: default-src 'self'` (no inline scripts, no `data:` fonts, no remote hosts), plus `X-Content-Type-Options: nosniff`.
* Browser mode reads the token from the URL fragment once, keeps it in `sessionStorage` and removes it from the address bar. Fragments are never sent to the server.
* The native shell passes `{base_url, token}` through the `runtime_info` IPC command. Its only other capability is the folder picker.
* The UI reads SSE with `fetch`, so the token stays in a header. CORS allows only the Tauri origins and any listed in `KODEX_ALLOWED_ORIGINS`.
* Requests whose `Host` header is not loopback are rejected (DNS-rebinding protection).
* Remote access is opt-in. `kodex serve --host 0.0.0.0 --allow-remote` is refused without TLS: pass `--tls-cert FILE --tls-key FILE` to serve HTTPS, or `--insecure` if a TLS-terminating proxy is in front.
