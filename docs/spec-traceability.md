# Specification traceability

Status of each requirement in the Kodex product specification v1.0. ✅ done and tested · 🟡 partial · ⏳ planned for the phase noted.

## 7.1 LLM provider and model management
| ID | P | Status | Where |
|---|---|---|---|
| LLM-01 | P0 | ✅ | `llm_gateway/openai_chat.py` |
| LLM-02 | P0 | ✅ base URL, model, key env, headers, timeouts, TLS verify/CA bundle | `config/models.py` |
| LLM-03 | P0 | ✅ SSE streaming, non-stream fallback | `openai_chat.py` |
| LLM-04 | P0 | ✅ native, plus text protocol and text-call recovery for weak servers | `text_tools.py` |
| LLM-05 | P0 | ✅ manual config, optional `/v1/models` discovery | `kodex models add/discover` |
| LLM-06 | P0 | ✅ context, output, temperature, top_p, `extra_body` | |
| LLM-07 | P1 | ✅ Responses API adapter: stateless (`store: false`), function calls and outputs as input items, streamed argument deltas, `incomplete` mapped to `length` | `llm_gateway/openai_responses.py`, `tests/unit/test_protocol_adapters.py` |
| LLM-08 | P1 | ✅ Anthropic Messages adapter: top-level `system`, `tool_use`/`tool_result` blocks with merged turns for strict alternation, `input_json_delta` assembly, cache tokens counted in prompt usage, 529 retried | `llm_gateway/anthropic_messages.py`, `test_fix_bug_end_to_end_over_other_protocols` |
| | | Shared HTTP, retry, SSE and text-mode tool-call plumbing; `protocol` is selectable in `kodex models add/discover --protocol`, `POST /api/models` and the desktop model form; the mock server speaks all three protocols | `llm_gateway/base.py`, `testing/mock_server.py` |
| LLM-09 | P1 | ✅ `agent_routes` | `gateway.resolve` |
| LLM-10 | P1 | ✅ retries and `fallback_models` | `gateway.stream_with_fallback` |
| LLM-11 | P1 | ✅ `kodex models test` | `capabilities.py` |
| LLM-12 | P2 | ✅ usage and latency recorded per `model.response`, aggregated per session, model and delegated task; responses without usage data are counted, not guessed; optional `cost_per_1k_input/output` gives a local cost estimate | `sessions/report.py` `usage_summary`, `kodex sessions show`, `GET /api/sessions/{id}`, `tests/unit/test_report.py` |

## 7.2 Repository understanding
| CTX-01–05 | P0 | ✅ | `context/` |
| CTX-06 | P1 | ✅ persistent symbol index of definitions (classes, functions, methods, types, constants): Python via `ast`; TS/JS, C#, Java, Kotlin, Go and Rust via declaration extractors with container tracking. Exact matches rank before prefix and substring, and non-test before test code. The repo map lists key types once an index exists | `context/symbols.py`, `tests/unit/test_symbols.py` |
| CTX-07 | P1 | ✅ optional, off by default: `context.embeddings` names a provider with an OpenAI-compatible `/v1/embeddings` endpoint. Overlapping line windows are redacted and embedded incrementally into a local vector store (vectors and line ranges only); the `semantic_search` tool ranks by cosine similarity, at most 2 windows per file, and falls back to telling the agent to use `search`. Lexical search stays the default | `context/embeddings.py`, `tools/semantic.py`, `tests/unit/test_embeddings.py` |
| CTX-08 | P1 | ✅ incremental: the index is keyed by path, mtime and size in `~/.kodex/index/<repo-hash>.db`. Kodex's own edits are seen at once (through the scanner) and outside edits at the next stat pass; only changed files are re-parsed | `test_symbols.py::test_incremental_refresh_and_persistence`, `test_agent_loop.py::test_symbol_navigation_tools_and_refresh_after_edit` |
| CTX-09 | P1 | ✅ context budgeting | `runtime/budget.py` |
| CTX-10 | P2 | ⏳ | |

## 7.3 Agent runtime
| AGT-01–04 | P0 | ✅ | `runtime/engine.py` |
| AGT-05 | P1 | ✅ lead delegates to implementer, debugger, docs, tester, reviewer, architect, explorer | `agents/roles.py`, `tools/delegate.py` |
| AGT-06 | P1 | ✅ each agent has its own transcript (child session), scoped tools and prompt | `agents/team.py` `ChildAgent` |
| AGT-07 | P1 | ✅ bounded parallelism, dependencies, skip on failed dependency | `TeamRunner`, `test_parallel_limit_and_dependency_context` |
| AGT-08 | P1 | ✅ worktree isolation, three-way merge, conflict detection, overlap serialisation | `agents/worktree.py`, `test_overlapping_edits_are_detected_and_not_applied`, `test_declared_file_overlap_runs_writers_one_after_another` |
| AGT-09 | P1 | ✅ per-role model, tool scope, step/time/token budgets | `team.agents`, `test_agent_step_budget_is_enforced` |
| AGT-10 | P1 | ✅ task graph persisted (`tasks` table), restart marks active tasks interrupted | `sessions/store.py`, `test_tasks_interrupted_by_a_restart_are_recovered` |
| AGT-11 | P2 | ✅ workflow templates: YAML task graphs (roles, objectives, `depends_on`, parameters, `{{prompt}}`). Built-ins: bugfix, feature, test-coverage; user workflows in `~/.kodex/workflows`, repository workflows in `.kodex/workflows`. Templates are validated with the delegate tool's schema and checked for cycles. A run is one `delegate` step on the existing team runner (same roles, budgets, isolation, approvals and policy), after which the lead reviews the results and reports. `kodex workflow list/show`, `--workflow NAME --var k=v`, `/workflow`, `GET /api/workflows`, `workflow` in the message body, desktop composer picker | `workflows/loader.py`, `tests/unit/test_workflows.py` |

## 7.5 Tools
| TOOL-01–07 | P0 | ✅ | `tools/` |
| TOOL-08 | P1 | ✅ read-only `find_symbol`, `outline` and `find_references`. References use a configured language server (`lsp_servers`, user config only) for exact results and fall back to a whole-word search, saying so. `kodex index build/status/clear`, `GET /api/index`, `POST /api/index/rebuild`, desktop Settings → Code index | `tools/navigation.py`, `context/lsp.py`, `test_agent_loop.py::test_find_references_uses_a_language_server` |
| TOOL-09 | P1 | ✅ MCP tool servers over stdio and streamable HTTP, from user config only. Tools are named `mcp__<server>__<tool>` and pass the server's schema through. Calls are `EXTERNAL_TOOL` actions: denied in read-only, asked otherwise (per-tool session grants), except read-only tools on a server the user marked `trust: auto_read`, in auto. Output is labelled untrusted and redacted; credentials are scrubbed from the server environment; cancel kills a hung server. `kodex mcp list/test`, `GET /api/mcp`, desktop Settings → Tool servers | `mcp/`, `tests/unit/test_mcp.py`, `test_agent_loop.py::test_mcp_*`, `test_server_desktop.py::test_mcp_endpoints` |
| TOOL-10 | P1 | ✅ `fetch_url`: off unless `privacy.external_network: ask`, then every request is a `network` action needing approval (per-host session grants), optionally limited to `privacy.allowed_hosts`. Private, loopback and link-local addresses are refused unless the host is listed, redirects are re-checked, bodies are capped at 2 MB, HTML is reduced to text, and output is labelled untrusted | `tools/web.py`, `tests/unit/test_sandbox_network.py` |
| TOOL-11 | P1 | ✅ `execution.sandbox: container` runs every command with `docker`/`podman run --rm`: workspace mounted, network off by default, your uid, optional memory/CPU limits, env names only. On timeout or cancel the container is killed. The command policy is unchanged (isolation never loosens it); `kodex doctor` checks the runtime | `tools/shell.py`, `test_sandbox_network.py` (real Docker with `KODEX_TEST_DOCKER=1`) |
| TOOL-12 | P2 | ⏳ | |

## 7.6–7.9
* Editing and Git: ✅ diff before acceptance, preserves dirty work, external-modification detection, rollback, no commit/push/branch change without approval, agent changes separated from user changes. ✅ team agents work in detached worktrees from unreferenced snapshot commits (no branches created).
* Sessions and memory: ✅ local SQLite, resume, `KODEX.md`, user + repo config precedence, inspect/delete/export history. Secrets are not persisted (events redacted).
* Skills: ✅ `skills/<name>/SKILL.md` packages (frontmatter: `name`, `description`, `languages`, `manifests`, `keywords`, `commands`) from built-in, `~/.kodex/skills` and `<repo>/.kodex/skills` (later overrides earlier). Built-ins: python-development, dotnet-development, react-typescript, code-review, unit-testing. Selected automatically by repo language/manifest and prompt keywords, or explicitly (`--skill`, `/skill`, `skills` in the API message body); `skills.selected` event. Skills are guidance text only: their commands are never trusted and always go through the policy engine, and project config may only disable skills. `kodex skills list/show`, `GET /api/skills`, desktop Settings → Skills. `tests/unit/test_skills.py`, `tests/integration/test_agent_loop.py::test_repository_skill_cannot_change_policy`, `test_server_desktop.py::test_skills_endpoint_and_requested_skills`.
* Session history: ✅ inspect, export and delete from the CLI (`kodex sessions show/export/delete`) and the desktop rail (export and two-step delete).

## 13. Observability and diagnostics
* ✅ `kodex diagnostics export -o FILE.zip`: environment checks, the redacted effective config, and recent session audit trails with usage. Prompts and model output are omitted unless `--include-transcript` is passed, every member is redacted, and the command lists what it wrote. Nothing is uploaded. `tests/e2e/test_cli_e2e.py::test_sessions_and_diagnostics_export`.
* ✅ `GET /api/sessions/{id}/export` serves the same per-session bundle to the desktop app.
* CLI/desktop parity: ✅ one runtime and one SQLite store. The desktop app uses `kodex serve` (docs/runtime-api.md).

## 17. Acceptance criteria
| # | Criterion | Status / evidence |
|---|---|---|
| 1 | Configure local vLLM endpoint without account | ✅ `kodex models add` |
| 2 | Stream and process tool calls | ✅ `tests/unit/test_gateway.py`, e2e |
| 3 | Inspect unfamiliar repo, find relevant files | ✅ tools + repo map (quality depends on model) |
| 4 | Bounded change with accurate diff | ✅ `test_fix_bug_end_to_end`, `kodex diff` |
| 5 | Run test command, report real exit code | ✅ `test_failed_validation_is_reported`, exit code 3 |
| 6 | Never overwrite pre-existing user changes | ✅ `test_preserves_preexisting_user_changes_and_rollback`, `test_edit_requires_fresh_read` |
| 7 | Out-of-policy command blocked or approval-gated | ✅ policy tests, `test_read_only_profile_blocks_mutation` |
| 8 | Cancel task and child processes | ✅ `test_cancel_long_command`, API cancel test |
| 9 | Resume after restart | ✅ `test_model_failure_keeps_session_consistent_and_resume` |
| 10 | CLI and desktop share state | ✅ same runtime and DB; `apps/desktop/e2e/run.mjs` drives the UI against `kodex serve` |
| 11 | Runs without internet | ✅ verified: offline bundle installed and agent task run inside a network namespace with no connectivity |
| 12 | Logs and exports redact secrets | ✅ `test_secret_file_and_redaction`, `sessions export`, `diagnostics export`, `test_diagnostics_bundle_is_redacted_zip` |
| 13 | Unsupported capabilities reported | ✅ capability probe; tool-call failure cap explains |
| 14 | Failed/absent validation distinguished | ✅ summary `validation_status`, "Not validated" banner |

## Phase 2: desktop app
| Spec item | Status / evidence |
|---|---|
| Project picker and recent projects | ✅ `Welcome.tsx`, `GET /api/projects` |
| Session list with status, multiple sessions per project | ✅ `Rail.tsx` |
| Chat or task timeline with tool activity and live command output | ✅ `Timeline.tsx`, `state/timeline.ts` (unit tested) |
| Approvals for edits, commands and plans | ✅ `ApprovalDock.tsx`, e2e |
| Diff review: per-file and per-hunk revert, comments, reviewed state | ✅ `ReviewPane.tsx`, `test_server_desktop.py`, e2e |
| Plan, terminal and test panels | ✅ `ReviewPane.tsx`, e2e |
| Model management: add, discover, test, default | ✅ `ModelForm.tsx`, `Settings.tsx`, `test_server_desktop.py` |
| Per-session permission profile and model | ✅ `PATCH /api/sessions/{id}`, topbar |
| Emergency stop for all agents | ✅ `POST /api/cancel-all`, rail |
| Native shell on Linux, Windows, macOS | ✅ Tauri 2 shell built and run on Linux (Xvfb). 🟡 Windows and macOS builds need those hosts. |
| Runtime never outlives the app | ✅ `--exit-with-stdin`, `test_serve_lifecycle.py`. Verified with SIGTERM and SIGKILL of the shell. |
| Visual task graph for multi-agent work | ✅ `TaskGraph.tsx`, `AgentsPane.tsx`, `e2e/team.mjs` |

## Phase 3: multi-agent
Exit criterion: "A task with at least two independent subtasks can be delegated, integrated, tested, and reviewed safely." ✅ `tests/integration/test_team.py::test_two_independent_subtasks_delegated_integrated_tested_and_reviewed`: two implementers run in parallel in separate worktrees, both patches merge, the tester runs the suite in the workspace (`validation_status: passed`), the reviewer sees the merged diff, no branches or worktrees are left behind, and rollback restores everything. The same flow is driven through the API with integration approvals (`test_server_team.py`) and through the desktop UI (`e2e/team.mjs`).

| Spec item | Status / evidence |
|---|---|
| Orchestrator delegation | ✅ `delegate` tool, `TEAM_LEAD` prompt |
| Independent specialist agents, including Debugger and Documentation (§7.4) | ✅ `roles.py` |
| Coordination rules (§9.2): one writer per file, the tester sees integrated code, the reviewer is read-only | ✅ overlap serialisation, tester in the shared workspace, READ_ONLY profile |
| Model routing per role (§9.3) | ✅ `agent_routes` applies to delegated agents |
| Cancel one agent or all of them | ✅ `test_cancel_stops_every_child_agent_and_cleans_up`, `test_cancel_one_task_keeps_the_others` |

## Phase 4: enterprise and distribution

| Spec item | Status / evidence |
|---|---|
| Policy administration (§16 Phase 4, §10) | ✅ machine policy at `KODEX_POLICY_FILE`, `%ProgramData%\kodex\policy.yaml` or `/etc/kodex/policy.yaml`, applied after every other source. It can only tighten: profile cap (sessions and API included), denied commands, trusted commands off, no root, forced container, network off or host list, MCP/LSP/model-host allow-lists, skills. It fails closed when invalid, and is shown in `config show`, `doctor`, `GET /api/config` and desktop Security. `config/loader.py::apply_admin_policy`, `tests/unit/test_enterprise.py::test_admin_policy_*`, `test_session_cannot_exceed_admin_cap` |
| Centralized configuration | ✅ `kodex config sync --from FILE\|https-URL` merges providers, routes, fallbacks and the default model. The changes are shown first, nothing syncs automatically, there are no secrets and no policy keys, and a backup is written. `test_read_bundle_*`, `test_merge_bundle_keeps_user_choices`, `test_config_sync_cli` |
| Team observability (§13, §20) | ✅ `kodex metrics export` writes counters only: completion rate, validation, approvals, denials, tool failure rate and tokens. No prompts, code, paths or project names. `test_metrics_summary_counts_without_content`, `test_metrics_export_cli` |
| Signed offline distribution | ✅ `build_bundle.sh/.ps1 --sign-key` writes `SHA256SUMS.sig` (OpenSSH `-Y sign`). `install.sh --pubkey` / `install.ps1 -PubKey` verify the signature, then the checksums, then that every wheel is listed. `test_install_sh_rejects_tampered_or_unsigned_bundle` (tampered wheel, re-summed bundle, unlisted wheel, unsigned) |
| Desktop installers | ✅ `packaging/desktop/build.ps1` builds MSI/NSIS with Authenticode hooks; `build.sh` builds a dmg (codesign and notarize via `APPLE_*`) and AppImage/deb. Both write signed `SHA256SUMS`. CI matrix in `packaging/desktop/ci-matrix.example.yml` (not enabled: signing identities belong to the publisher) |
| Remote runtime API | ✅ `serve --allow-remote` requires `--tls-cert/--tls-key`, or `--insecure` behind a TLS proxy. `test_serve_options_require_tls_for_remote` |
| Desktop settings (§12.1) | ✅ editable Agents (routes, team mode, per-role budgets) and Security (profile, command lists, plan approval) through `PATCH /api/config`, which validates and respects the admin policy. Logs panel (`GET /api/logs`: doctor checks plus recent warnings, errors and denials). Keyboard shortcuts (`components/shortcuts.ts`). `test_update_user_config_validates_and_respects_policy`, `test_patch_config_endpoint`, `test_logs_endpoint`, `shortcuts.test.ts` |

Not yet done: a real vLLM integration run. CI uses the deterministic mock server. Run `kodex models test` and a benchmark task against your target model before relying on it.
