import type {
  AgentInfo, ApprovalRequest, CapabilityReport, ConfigInfo, ConfigPatch, FileChange, IndexInfo, KodexEvent, ProjectInfo, ProjectSummary,
  McpServerInfo, McpStatus, SessionDetail, SessionRecord, SkillsResponse, TaskView, LogsInfo, WorkflowInfo,
} from "./types";

export interface Connection { baseUrl: string; token: string; native: boolean }

const TOKEN_KEY = "kodex.token";

export function isTauri(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

/** Resolve how to reach the local runtime: from the Tauri shell, or from the URL fragment (browser mode). */
export async function resolveConnection(): Promise<Connection> {
  if (isTauri()) {
    const { invoke } = await import("@tauri-apps/api/core");
    const info = await invoke<{ base_url: string; token: string }>("runtime_info");
    return { baseUrl: info.base_url.replace(/\/$/, ""), token: info.token, native: true };
  }
  const m = window.location.hash.match(/token=([^&]+)/);
  if (m) {
    sessionStorage.setItem(TOKEN_KEY, decodeURIComponent(m[1]));
    // Remove the token from the address bar / history.
    history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  const token = sessionStorage.getItem(TOKEN_KEY);
  if (!token) throw new ConnectionError("missing-token");
  return { baseUrl: window.location.origin, token, native: false };
}

export class ConnectionError extends Error {}

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

export class KodexClient {
  constructor(public conn: Connection) {}

  private async req<T>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await fetch(this.conn.baseUrl + path, {
        method,
        headers: { Authorization: `Bearer ${this.conn.token}`, ...(body !== undefined ? { "Content-Type": "application/json" } : {}) },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      throw new ApiError(0, "Cannot reach the Kodex runtime. Is it still running?");
    }
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch { /* not json */ }
      throw new ApiError(res.status, typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return (await res.json()) as T;
  }

  health() { return this.req<{ status: string; version: string }>("GET", "/api/health"); }
  config(projectPath?: string) {
    return this.req<ConfigInfo>("GET", "/api/config" + (projectPath ? `?project_path=${encodeURIComponent(projectPath)}` : ""));
  }
  agents() { return this.req<AgentInfo[]>("GET", "/api/agents"); }
  skills(projectPath?: string) {
    return this.req<SkillsResponse>("GET", "/api/skills" + (projectPath ? `?project_path=${encodeURIComponent(projectPath)}` : ""));
  }
  mcpServers(projectPath?: string) {
    return this.req<{ servers: McpServerInfo[] }>("GET", "/api/mcp" + (projectPath ? `?project_path=${encodeURIComponent(projectPath)}` : ""));
  }
  testMcpServer(id: string, projectPath?: string) {
    return this.req<McpStatus>("POST", `/api/mcp/${encodeURIComponent(id)}/test`, { project_path: projectPath ?? null });
  }
  indexInfo(projectPath: string) { return this.req<IndexInfo>("GET", `/api/index?project_path=${encodeURIComponent(projectPath)}`); }
  rebuildIndex(projectPath: string, full = false, embeddings = false) {
    return this.req<IndexInfo>("POST", "/api/index/rebuild", { project_path: projectPath, full, embeddings });
  }
  projects() { return this.req<ProjectSummary[]>("GET", "/api/projects"); }
  projectInfo(path: string) { return this.req<ProjectInfo>("GET", `/api/projects/info?path=${encodeURIComponent(path)}`); }
  sessions(projectPath: string) {
    return this.req<SessionRecord[]>("GET", `/api/sessions?project_path=${encodeURIComponent(projectPath)}`);
  }
  createSession(projectPath: string, opts: { role?: string; model?: string; permission_profile?: string } = {}) {
    return this.req<SessionRecord>("POST", "/api/sessions", { project_path: projectPath, ...opts });
  }
  session(id: string) { return this.req<SessionDetail>("GET", `/api/sessions/${id}`); }
  updateSession(id: string, patch: Partial<{ permission_profile: string; model: string; role: string; title: string }>) {
    return this.req<SessionRecord>("PATCH", `/api/sessions/${id}`, patch);
  }
  deleteSession(id: string) { return this.req<{ deleted: boolean }>("DELETE", `/api/sessions/${id}`); }
  exportSession(id: string, includeTranscript = false) {
    return this.req<Record<string, unknown>>("GET", `/api/sessions/${id}/export?include_transcript=${includeTranscript}`);
  }
  history(id: string) { return this.req<KodexEvent[]>("GET", `/api/sessions/${id}/history`); }
  send(id: string, prompt: string, opts: { role?: string; plan_first?: boolean; team?: boolean; workflow?: string;
                                         workflow_vars?: Record<string, string> } = {}) {
    return this.req<{ accepted: boolean }>("POST", `/api/sessions/${id}/messages`, { prompt, ...opts });
  }
  approvals(id: string) { return this.req<ApprovalRequest[]>("GET", `/api/sessions/${id}/approvals`); }
  decide(id: string, approvalId: string, choice: "approve" | "approve_session" | "deny", message?: string) {
    return this.req<{ resolved: boolean }>("POST", `/api/sessions/${id}/approvals/${approvalId}`, { choice, message });
  }
  cancel(id: string) { return this.req<{ cancelling: boolean }>("POST", `/api/sessions/${id}/cancel`); }
  tasks(id: string) { return this.req<TaskView[]>("GET", `/api/sessions/${id}/tasks`); }
  cancelTask(id: string, taskId: string) { return this.req<{ cancelling: boolean }>("POST", `/api/sessions/${id}/tasks/${taskId}/cancel`); }
  cancelAll() { return this.req<{ cancelled: string[] }>("POST", "/api/cancel-all"); }
  changes(id: string) { return this.req<FileChange[]>("GET", `/api/sessions/${id}/changes`); }
  review(id: string, path: string, state: "accepted" | "pending") {
    return this.req("POST", `/api/sessions/${id}/review`, { path, state });
  }
  revertHunk(id: string, path: string, hunk: number) {
    return this.req("POST", `/api/sessions/${id}/revert-hunk`, { path, hunk });
  }
  rollback(id: string, paths?: string[]) {
    return this.req<{ restored: string[]; skipped: string[] }>("POST", `/api/sessions/${id}/rollback`, { paths });
  }
  testModel(ref: string) { return this.req<CapabilityReport>("POST", `/api/models/${encodeURIComponent(ref)}/test`); }
  addModel(body: { base_url: string; model_name: string; id?: string; api_key_env?: string; context_window?: number;
                   tool_call_mode?: string; thinking?: string; protocol?: string; make_default?: boolean }) {
    return this.req<{ id: string; config_path: string }>("POST", "/api/models", body);
  }
  discoverModels(base_url: string, api_key_env?: string, protocol?: string) {
    return this.req<{ models: string[] }>("POST", "/api/models/discover", { base_url, api_key_env, protocol });
  }
  setDefaultModel(id: string) { return this.req("POST", "/api/models/default", { id }); }
  patchConfig(patch: ConfigPatch) {
    return this.req<ConfigInfo & { changed: string[]; config_path: string }>("PATCH", "/api/config", patch);
  }
  workflows(projectPath?: string) {
    return this.req<{ workflows: WorkflowInfo[]; errors: { path: string; message: string }[] }>("GET", "/api/workflows" + (projectPath ? `?project_path=${encodeURIComponent(projectPath)}` : ""));
  }
  logs(projectPath?: string) {
    return this.req<LogsInfo>("GET", "/api/logs" + (projectPath ? `?project_path=${encodeURIComponent(projectPath)}` : ""));
  }

  /**
   * Subscribe to live events over SSE using fetch (keeps the token in a header, not the URL).
   * Reconnects with backoff until `close()` is called.
   */
  subscribe(sessionId: string, onEvent: (e: KodexEvent) => void, onStatus?: (connected: boolean) => void) {
    const ctrl = new AbortController();
    let closed = false;
    const run = async () => {
      let delay = 500;
      while (!closed) {
        try {
          const res = await fetch(`${this.conn.baseUrl}/api/sessions/${sessionId}/events`, {
            headers: { Authorization: `Bearer ${this.conn.token}` }, signal: ctrl.signal,
          });
          if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
          onStatus?.(true);
          delay = 500;
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buf = "";
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            let idx: number;
            while ((idx = buf.indexOf("\n\n")) >= 0) {
              const frame = buf.slice(0, idx);
              buf = buf.slice(idx + 2);
              const data = frame.split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
              if (data) {
                try { onEvent(JSON.parse(data)); } catch { /* ignore malformed frame */ }
              }
            }
          }
        } catch {
          if (closed) return;
        }
        onStatus?.(false);
        if (closed) return;
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 2, 8000);
      }
    };
    void run();
    return { close: () => { closed = true; ctrl.abort(); } };
  }
}
