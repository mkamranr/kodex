export function relTime(ts: number): string {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  if (s < 86400 * 7) return `${Math.floor(s / 86400)} d ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

export const TOOL_ARG: Record<string, string> = {
  read_file: "path", write_file: "path", edit_file: "path", delete_file: "path", list_dir: "path",
  search: "pattern", find_files: "pattern", run_command: "command", run_tests: "command",
  git_diff: "path", view_changes: "path", git_log: "path",
};

export const TOOL_VERB: Record<string, string> = {
  read_file: "Read", write_file: "Write", edit_file: "Edit", delete_file: "Delete", list_dir: "List",
  search: "Search", find_files: "Find", run_command: "Run", run_tests: "Test", git_status: "Git status",
  git_diff: "Git diff", git_log: "Git log", view_changes: "View changes", update_plan: "Update plan", repo_map: "Map repository",
};

export function toolArg(name: string, args: Record<string, any>): string {
  const k = TOOL_ARG[name];
  let v = k && args?.[k] ? String(args[k]) : name === "run_tests" ? "project test command" : name === "list_dir" ? "." : "";
  if (name === "read_file" && (args.start_line > 1 || args.end_line)) v += `:${args.start_line ?? 1}-${args.end_line ?? ""}`;
  if (name === "search" && args.path) v += `  in ${args.path}`;
  return v.replace(/\s+/g, " ");
}

export const PROFILE_LABEL: Record<string, string> = {
  "read-only": "Read only", ask: "Ask before actions", auto: "Controlled autonomous",
};

export const STATUS_LABEL: Record<string, string> = {
  completed: "Completed", failed: "Failed", cancelled: "Cancelled", incomplete: "Stopped at step limit",
  plan_rejected: "Plan rejected", running: "Running", idle: "Not started",
};

export const TASK_STATUS_LABEL: Record<string, string> = {
  pending: "Waiting to start", running: "Working", integrating: "Merging", integrated: "Merged", completed: "Done",
  conflict: "Conflict, not applied", rejected: "Not applied", failed: "Failed", cancelled: "Stopped",
  timed_out: "Timed out", skipped: "Skipped", interrupted: "Interrupted",
};

/** Visual state for a task mark: active, ok, bad, muted or (when the user must answer) signal. */
export function taskTone(status: string, waitingForUser: boolean): string {
  if (waitingForUser) return "signal";
  if (status === "running" || status === "integrating") return "active";
  if (status === "integrated" || status === "completed") return "ok";
  if (["conflict", "failed", "timed_out"].includes(status)) return "bad";
  return "muted";
}

export const ROLE_NAME: Record<string, string> = {
  analyst: "Analyst", planner: "Planner", implementer: "Implementer", tester: "Tester", debugger: "Debugger",
  reviewer: "Reviewer", docs: "Docs", orchestrator: "Lead",
};

export function duration(start: number | null, end: number | null): string | null {
  if (!start) return null;
  const s = Math.max(0, Math.round((end ?? Date.now() / 1000) - start));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}
