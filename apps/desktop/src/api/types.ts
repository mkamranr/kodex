// Mirrors the Python runtime's contract (docs/runtime-api.md).

export type EventType =
  | "session.started" | "turn.started" | "turn.completed" | "message.delta" | "message.completed"
  | "reasoning.delta" | "tool.call" | "tool.output" | "tool.result" | "approval.requested"
  | "approval.decided" | "policy.denied" | "plan.updated" | "file.changed" | "model.request"
  | "model.response" | "retry" | "warning" | "error" | "cancelled" | "summary" | "skills.selected"
  | "task.graph" | "task.updated";

export interface KodexEvent {
  type: EventType;
  session_id: string | null;
  turn_id: string | null;
  agent: string | null;
  data: Record<string, any>;
  ts: number;
}

export type Profile = "read-only" | "ask" | "auto";

export interface SessionRecord {
  id: string;
  project_path: string;
  title: string | null;
  status: string;
  model: string | null;
  role: string | null;
  permission_profile: Profile | null;
  base_revision: string | null;
  created_at: number;
  updated_at: number;
  metadata: Record<string, any>;
  running?: boolean;
}

export interface ChatMessage {
  role: "system" | "user" | "assistant" | "tool";
  content: string | null;
  tool_calls?: { id: string; name: string; arguments: string }[];
  tool_call_id?: string;
  name?: string;
}

export interface ApprovalRequest {
  id: string;
  kind: "action" | "plan" | "integration";
  summary: string;
  tool: string | null;
  reason: string;
  risk: string | null;
  details: Record<string, any>;
}

export interface UsageTotals {
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  model_seconds: number;
  requests_without_usage: number;
  estimated_cost?: number | null;
}

export interface UsageSummary extends UsageTotals {
  cost_complete: boolean;
  by_model: Record<string, UsageTotals>;
  by_task: Record<string, UsageTotals>;
}

export interface SessionDetail {
  session: SessionRecord;
  usage?: UsageSummary;
  running: boolean;
  messages: ChatMessage[];
  pending_approvals: ApprovalRequest[];
  last_result: Record<string, any> | null;
  effective: { permission_profile: Profile; model: string; role: string | null; team: boolean };
}

export interface DiffLine { type: "context" | "add" | "del"; text: string; old?: number; new?: number }
export interface Hunk { index: number; header: string; lines: DiffLine[] }

export interface FileChange {
  path: string;
  status: "added" | "modified" | "deleted";
  diff: string;
  additions: number;
  deletions: number;
  pre_dirty: boolean;
  externally_modified: boolean;
  hunks: Hunk[];
  review: "accepted" | "pending";
}

export interface ModelInfo {
  provider: string;
  base_url: string;
  api_key_env: string | null;
  id: string;
  model_name: string;
  context_window: number;
  max_output_tokens: number;
  tool_call_mode: string;
  thinking?: string;
  capabilities: Record<string, boolean>;
}

export interface SkillInfo {
  name: string;
  description: string;
  source: "builtin" | "user" | "project";
  path: string;
  languages: string[];
  manifests: string[];
  keywords: string[];
  commands: Record<string, string>;
  chars: number;
  status: "auto" | "always" | "disabled" | "on_request";
}

export interface SkillsResponse {
  skills: SkillInfo[];
  errors: { path: string; message: string }[];
  config: { auto: boolean; enabled: string[]; disabled: string[]; max_auto: number; project_skills: boolean };
}

export interface McpToolInfo { name: string; tool: string; description: string; read_only: boolean; auto_allowed: boolean }

export interface McpStatus {
  id: string; running: boolean; error: string | null; server_info: { name?: string; version?: string }; tools: McpToolInfo[];
}

export interface McpServerInfo {
  id: string; transport: "stdio" | "http"; command: string | null; args: string[]; url: string | null; enabled: boolean;
  trust: "ask" | "auto_read"; tools: string[] | null; disabled_tools: string[]; env_allow: string[]; env: string[];
  headers_env: Record<string, string>; timeout_seconds: number; status: McpStatus | null;
}

export interface IndexStats {
  path: string; files: number; symbols: number; updated_at: number | null;
  languages: { language: string; files: number; symbols: number }[];
}

export interface IndexInfo {
  index: IndexStats | null;
  lsp_servers: { id: string; languages: string[]; command: string; running: boolean; error: string | null }[];
  result?: { updated: number; removed: number; files: number; seconds: number;
             embeddings?: { updated: number; removed: number; chunks: number; files: number; seconds: number } };
  embeddings?: { enabled: boolean; provider: string | null; model: string | null;
                 stats: { files: number; chunks: number; dims: number | null; model: string | null; updated_at: number | null } | null };
}

export interface ConfigInfo {
  default_model: string | null;
  agent_routes: Record<string, string>;
  permission_profile: Profile;
  execution: Record<string, any>;
  privacy: Record<string, any>;
  team: { enabled: boolean; isolation: "worktree" | "shared"; max_tasks_per_delegation: number; agent_timeout_seconds: number;
          agents: Record<string, AgentLimitsPatch> };
  admin_policy: { path: string; policy: Record<string, any>; notes: string[] } | null;
  models: ModelInfo[];
}

export interface ProjectSummary { path: string; name: string; last_used: number; sessions: number; exists: boolean }

export interface ProjectInfo {
  path: string;
  name: string;
  git: { is_repo: boolean; branch?: string; head?: string; dirty?: string[] };
  repo: { files: number; languages: [string, number][]; manifests: [string, string][]; entry_points: string[];
          tests: string[]; commands: Record<string, string>; summary: string };
  instructions: string[];
  permission_profile: Profile;
}

export interface AgentInfo {
  name: string; title: string; description: string; read_only: boolean; tools: string[]; model: string | null;
  delegable: boolean; writer: boolean;
  limits: { max_steps: number; timeout_seconds: number; max_tokens: number | null };
}

export type TaskStatus = "pending" | "running" | "integrating" | "integrated" | "completed" | "conflict" | "rejected"
  | "failed" | "cancelled" | "timed_out" | "skipped" | "interrupted";

export interface TaskSpec {
  key: string; role: string; title: string; objective: string; expected_output: string; context: string;
  files: string[]; completion_criteria: string; depends_on: string[];
}

export interface TaskResult {
  report?: string | null; error?: string | null; steps?: number; tokens?: number; seconds?: number;
  validations?: { kind: string; command: string; exit_code: number | null; passed: boolean; duration: number; timed_out?: boolean }[];
  changed?: { path: string; status: string; adds?: number; dels?: number }[];
  conflicts?: { path: string; reason: string }[];
  out_of_scope?: string[]; applied?: string[]; note?: string;
}

/** A delegated task (one node of the task graph), as events and GET /tasks describe it. */
export interface TaskView {
  id: string; key: string; graph_id: string; role: string; title: string; status: TaskStatus; spec: TaskSpec;
  isolation: "worktree" | "shared" | null; child_session_id: string | null;
  started_at: number | null; finished_at: number | null; result: TaskResult; patch: string | null;
}

export interface CapabilityReport {
  model: string;
  usable_for_agent: boolean;
  checks: { name: string; ok: boolean | null; detail: string; seconds: number }[];
}

export interface AgentLimitsPatch { max_steps?: number | null; timeout_seconds?: number | null; max_tokens?: number | null }

/** Body of PATCH /api/config: only these settings are editable from the app. */
export interface ConfigPatch {
  permission_profile?: Profile;
  trusted_commands?: string[];
  denied_commands?: string[];
  plan_approval?: boolean;
  agent_routes?: Record<string, string | null>;
  team?: { enabled?: boolean; isolation?: "worktree" | "shared"; max_tasks_per_delegation?: number;
          agent_timeout_seconds?: number; agents?: Record<string, AgentLimitsPatch | null> };
}

export interface WorkflowInfo {
  name: string; description: string; source: string; path: string;
  params: { name: string; description: string; default: string | null; required: boolean }[];
  roles: string[]; task_count: number;
  tasks: { id: string; role: string; title: string; depends_on?: string[] }[];
}

export interface LogsInfo {
  checks: { ok: boolean | null; name: string; detail: string }[];
  events: { id: number; ts: number; level: "warning" | "error" | "denied"; message: string; session_id: string;
            session_title: string | null; project_path: string; agent: string | null }[];
}
