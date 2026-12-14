import type { ApprovalRequest, KodexEvent, TaskView } from "../api/types";

export interface PlanStep { step: string; status: "pending" | "in_progress" | "completed" }

export interface Validation {
  kind: string; command: string; exit_code: number | null; passed: boolean; duration: number;
  timed_out?: boolean; summary?: string; turn_id?: string | null; ts?: number;
}

export type ToolStatus = "running" | "ok" | "error" | "denied" | "interrupted";

export type Item =
  | { kind: "user"; key: string; text: string; role: string | null; ts: number }
  | { kind: "assistant"; key: string; text: string; streaming: boolean; agent: string | null; turn: string | null }
  | { kind: "tool"; key: string; id: string; name: string; args: Record<string, any>; status: ToolStatus;
      output: string; content?: string; data?: Record<string, any>; agent: string | null }
  | { kind: "approval"; key: string; request: ApprovalRequest; decision?: { choice: string; message?: string | null };
      expired?: boolean }
  | { kind: "notice"; key: string; level: "info" | "warning" | "error" | "cancel"; text: string }
  | { kind: "summary"; key: string; data: Record<string, any> }
  | { kind: "delegation"; key: string; graphId: string; taskIds: string[]; notes: string[] };

/** One delegated agent: its task record and its own timeline, built from events tagged with its task id. */
export interface TaskLane { task: TaskView; lane: TimelineState }

export interface CommandRun {
  id: string; command: string; cwd?: string; status: ToolStatus; exitCode?: number | null; duration?: number;
  output: string; validation?: string | null; ts: number;
}

export interface TimelineState {
  items: Item[];
  running: boolean;
  thinking: boolean;
  /** Reasoning streamed during the current model step (tail only), and when that step started (epoch s). */
  reasoning: string;
  stepStartedAt: number;
  plan: PlanStep[];
  planExplanation?: string | null;
  commands: CommandRun[];
  validations: Validation[];
  lastSummary?: Record<string, any>;
  changeTick: number;
  lastTs: number;
  tasks: Record<string, TaskLane>;
  taskOrder: string[];
}

export const emptyTimeline = (): TimelineState => ({
  items: [], running: false, thinking: false, reasoning: "", stepStartedAt: 0, plan: [], commands: [], validations: [], changeTick: 0, lastTs: 0,
  tasks: {}, taskOrder: [],
});

export const TASK_ACTIVE = new Set(["pending", "running", "integrating"]);

let seq = 0;
const key = (p: string) => `${p}-${++seq}`;
const MAX_OUTPUT = 200_000;
const MAX_REASONING = 4_000;

function updateItem<T extends Item>(items: Item[], pred: (i: Item) => boolean, fn: (i: T) => T): Item[] {
  for (let i = items.length - 1; i >= 0; i--) {
    if (pred(items[i])) {
      const copy = items.slice();
      copy[i] = fn(items[i] as T);
      return copy;
    }
  }
  return items;
}

export function reduce(state: TimelineState, ev: KodexEvent): TimelineState {
  const d = ev.data || {};
  const s: TimelineState = { ...state, lastTs: Math.max(state.lastTs, ev.ts || 0) };
  // A delegated agent's activity goes to its lane. Its approval questions stay global (the dock asks them).
  if (d.task_id && ev.type !== "approval.requested" && ev.type !== "approval.decided") {
    const lane = s.tasks[d.task_id];
    if (!lane) return s;
    const { task_id: _drop, ...rest } = d;
    s.tasks = { ...s.tasks, [d.task_id]: { ...lane, lane: reduce(lane.lane, { ...ev, data: rest }) } };
    return s;
  }
  switch (ev.type) {
    case "task.graph": {
      const tasks: TaskView[] = d.tasks ?? [];
      s.tasks = { ...s.tasks };
      for (const t of tasks) s.tasks[t.id] = { task: t, lane: emptyTimeline() };
      s.taskOrder = [...s.taskOrder, ...tasks.map((t) => t.id)];
      s.items = [...s.items, { kind: "delegation", key: key("d"), graphId: d.graph_id, taskIds: tasks.map((t) => t.id),
                               notes: d.notes ?? [] }];
      return s;
    }
    case "task.updated": {
      const t: TaskView = d.task;
      const prev = s.tasks[t.id];
      s.tasks = { ...s.tasks, [t.id]: { task: t, lane: prev?.lane ?? emptyTimeline() } };
      if (!prev) s.taskOrder = [...s.taskOrder, t.id];
      if (t.status === "integrated") s.changeTick = state.changeTick + 1;
      return s;
    }
    case "turn.started": {
      const prompt: string = d.prompt ?? "";
      s.running = true;
      s.thinking = true;
      if (prompt.startsWith("The plan is approved.")) {
        s.items = [...s.items, { kind: "notice", key: key("n"), level: "info", text: "Plan approved — implementing" }];
      } else {
        s.items = [...s.items, { kind: "user", key: key("u"), text: prompt, role: d.role ?? null, ts: ev.ts }];
      }
      return s;
    }
    case "model.request":
      s.thinking = true;
      s.reasoning = "";
      s.stepStartedAt = ev.ts || Date.now() / 1000;
      return s;
    case "reasoning.delta": {
      const r = s.reasoning + (d.text ?? "");
      s.reasoning = r.length > MAX_REASONING ? r.slice(-MAX_REASONING) : r;
      return s;
    }
    case "model.response":
      s.thinking = false;
      s.reasoning = "";
      return s;
    case "message.delta": {
      s.thinking = false;
      const last = s.items[s.items.length - 1];
      if (last && last.kind === "assistant" && last.streaming) {
        s.items = [...s.items.slice(0, -1), { ...last, text: last.text + (d.text ?? "") }];
      } else {
        s.items = [...s.items, { kind: "assistant", key: key("a"), text: d.text ?? "", streaming: true,
                                 agent: ev.agent, turn: ev.turn_id }];
      }
      return s;
    }
    case "message.completed": {
      s.thinking = false;
      const text: string = d.text ?? "";
      const last = s.items[s.items.length - 1];
      if (last && last.kind === "assistant" && last.streaming) {
        s.items = text.trim()
          ? [...s.items.slice(0, -1), { ...last, text, streaming: false }]
          : s.items.slice(0, -1);
      } else if (text.trim()) {
        s.items = [...s.items, { kind: "assistant", key: key("a"), text, streaming: false, agent: ev.agent, turn: ev.turn_id }];
      }
      return s;
    }
    case "tool.call": {
      s.thinking = false;
      const args = (d.arguments ?? {}) as Record<string, any>;
      s.items = [...s.items, { kind: "tool", key: key("t"), id: d.id, name: d.name, args, status: "running", output: "",
                               agent: ev.agent }];
      if (d.name === "run_command" || d.name === "run_tests") {
        s.commands = [...s.commands, { id: d.id, command: args.command ?? "(project test command)", cwd: args.cwd,
                                       status: "running", output: "", ts: ev.ts }];
      }
      return s;
    }
    case "tool.output": {
      const chunk: string = d.chunk ?? "";
      s.items = updateItem<Extract<Item, { kind: "tool" }>>(s.items, (i) => i.kind === "tool" && i.status === "running",
        (i) => ({ ...i, output: (i.output + chunk).slice(-MAX_OUTPUT) }));
      const idx = s.commands.map((c) => c.status).lastIndexOf("running");
      if (idx >= 0) {
        const cmds = s.commands.slice();
        cmds[idx] = { ...cmds[idx], output: (cmds[idx].output + chunk).slice(-MAX_OUTPUT) };
        s.commands = cmds;
      }
      return s;
    }
    case "tool.result": {
      const data = (d.data ?? {}) as Record<string, any>;
      const status: ToolStatus = d.ok ? "ok" : data.kind === "denied" ? "denied" : "error";
      s.items = updateItem<Extract<Item, { kind: "tool" }>>(s.items, (i) => i.kind === "tool" && i.id === d.id,
        (i) => ({ ...i, status, content: d.content, data }));
      s.commands = s.commands.map((c) => c.id === d.id ? {
        ...c, status, exitCode: data.exit_code, duration: data.duration, validation: data.validation,
        output: d.content ?? c.output,
        command: data.command ?? c.command,
      } : c);
      return s;
    }
    case "approval.requested": {
      const req = d as ApprovalRequest;
      s.items = [...s.items, { kind: "approval", key: key("p"), request: req }];
      return s;
    }
    case "approval.decided":
      s.items = updateItem<Extract<Item, { kind: "approval" }>>(s.items,
        (i) => i.kind === "approval" && i.request.id === d.id,
        (i) => ({ ...i, decision: { choice: d.choice, message: d.message } }));
      return s;
    case "policy.denied":
      s.items = [...s.items, { kind: "notice", key: key("n"), level: "warning", text: `Blocked by policy: ${d.reason}` }];
      return s;
    case "plan.updated":
      s.plan = (d.steps ?? []) as PlanStep[];
      s.planExplanation = d.explanation ?? null;
      return s;
    case "file.changed":
      s.changeTick = state.changeTick + 1;
      return s;
    case "skills.selected": {
      const names = ((d.skills ?? []) as { name: string }[]).map((x) => x.name);
      const unknown = (d.unknown ?? []) as string[];
      if (names.length)
        s.items = [...s.items, { kind: "notice", key: key("n"), level: "info", text: `Using skills: ${names.join(", ")}` }];
      if (unknown.length)
        s.items = [...s.items, { kind: "notice", key: key("n"), level: "warning", text: `Unknown skills: ${unknown.join(", ")}` }];
      return s;
    }
    case "warning":
      if (String(d.message ?? "").startsWith("Context trimmed")) return s;
      s.items = [...s.items, { kind: "notice", key: key("n"), level: "warning", text: d.message ?? "warning" }];
      return s;
    case "retry":
      s.items = [...s.items, { kind: "notice", key: key("n"), level: "warning", text: d.message ?? "retrying" }];
      return s;
    case "error":
      s.items = [...s.items, { kind: "notice", key: key("n"), level: "error", text: d.message ?? "error" }];
      return s;
    case "cancelled":
      s.items = [...s.items, { kind: "notice", key: key("n"), level: "cancel", text: "Task cancelled" }];
      return s;
    case "summary": {
      s.items = [...s.items, { kind: "summary", key: key("s"), data: d }];
      s.lastSummary = d;
      const vals = ((d.validations ?? []) as Validation[]).map((v) => ({ ...v, turn_id: ev.turn_id, ts: ev.ts }));
      s.validations = [...s.validations, ...vals];
      if (Array.isArray(d.plan) && d.plan.length) s.plan = d.plan;
      s.changeTick = state.changeTick + 1;
      return s;
    }
    case "turn.completed":
      s.running = false;
      s.thinking = false;
      s.items = s.items.map((i) =>
        i.kind === "assistant" && i.streaming ? { ...i, streaming: false }
          : i.kind === "tool" && i.status === "running" ? { ...i, status: "interrupted" as const } : i);
      s.commands = s.commands.map((c) => c.status === "running" ? { ...c, status: "interrupted" as const } : c);
      return s;
    default:
      return s;
  }
}

/** Rebuild a timeline from persisted history, then reconcile with what the server says is live now. */
export function fromHistory(events: KodexEvent[], pending: ApprovalRequest[], running: boolean): TimelineState {
  let st = events.reduce(reduce, emptyTimeline());
  const pendingIds = new Set(pending.map((p) => p.id));
  st = {
    ...st,
    running,
    thinking: running && st.thinking,
    items: st.items.map((i) => i.kind === "approval" && !i.decision && !pendingIds.has(i.request.id)
      ? { ...i, expired: true } : i),
  };
  for (const p of pending) {
    if (!st.items.some((i) => i.kind === "approval" && i.request.id === p.id)) {
      st.items = [...st.items, { kind: "approval", key: key("p"), request: p }];
    }
  }
  const done: KodexEvent = { type: "turn.completed", data: {}, ts: st.lastTs, session_id: null, turn_id: null, agent: null };
  if (!running) st = reduce(st, done);
  // Lanes of agents that are no longer active: close anything left open (e.g. after a restart).
  const tasks = { ...st.tasks };
  for (const [id, l] of Object.entries(tasks)) {
    if (!running || !TASK_ACTIVE.has(l.task.status)) {
      tasks[id] = { task: !running && TASK_ACTIVE.has(l.task.status) ? { ...l.task, status: "interrupted" } : l.task,
                    lane: l.lane.running ? reduce(l.lane, done) : l.lane };
    }
  }
  st = { ...st, tasks };
  return st;
}

export function pendingApprovals(state: TimelineState): ApprovalRequest[] {
  return state.items.filter((i): i is Extract<Item, { kind: "approval" }> =>
    i.kind === "approval" && !i.decision && !i.expired).map((i) => i.request);
}
