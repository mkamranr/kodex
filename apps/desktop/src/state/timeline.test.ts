import { describe, expect, it } from "vitest";
import type { KodexEvent } from "../api/types";
import { emptyTimeline, fromHistory, pendingApprovals, reduce } from "./timeline";

const ev = (type: KodexEvent["type"], data: Record<string, any> = {}, ts = 1): KodexEvent =>
  ({ type, data, ts, session_id: "s", turn_id: "t", agent: "orchestrator" });

const run = (events: KodexEvent[]) => events.reduce(reduce, emptyTimeline());

describe("timeline reducer", () => {
  it("shows which skills a task used and warns about unknown ones", () => {
    const st = run([ev("turn.started", { prompt: "fix" }),
      ev("skills.selected", { skills: [{ name: "python-development", source: "builtin" }], unknown: ["nope"] })]);
    const notices = st.items.filter((i) => i.kind === "notice") as any[];
    expect(notices.map((n) => [n.level, n.text])).toEqual([
      ["info", "Using skills: python-development"], ["warning", "Unknown skills: nope"]]);
  });

  it("shows the model's reasoning while it thinks and clears it when the step ends", () => {
    let st = run([ev("turn.started", { prompt: "build" }), ev("model.request", {}, 100),
      ev("reasoning.delta", { text: "Need a graph. " }), ev("reasoning.delta", { text: "Plan nodes." })]);
    expect(st.thinking).toBe(true);
    expect(st.stepStartedAt).toBe(100);
    expect(st.reasoning).toBe("Need a graph. Plan nodes.");
    st = reduce(st, ev("reasoning.delta", { text: "x".repeat(5000) }));
    expect(st.reasoning.length).toBe(4000);
    st = reduce(st, ev("model.response", {}));
    expect(st.thinking).toBe(false);
    expect(st.reasoning).toBe("");
  });

  it("streams assistant text and finalises it", () => {
    const st = run([ev("turn.started", { prompt: "fix it" }), ev("message.delta", { text: "Hel" }),
      ev("message.delta", { text: "lo" }), ev("message.completed", { text: "Hello", tool_calls: [] })]);
    expect(st.items.map((i) => i.kind)).toEqual(["user", "assistant"]);
    const a = st.items[1] as any;
    expect(a.text).toBe("Hello");
    expect(a.streaming).toBe(false);
    expect(st.running).toBe(true);
  });

  it("tracks tool calls, streamed command output and results", () => {
    const st = run([
      ev("turn.started", { prompt: "test" }),
      ev("tool.call", { id: "c1", name: "run_tests", arguments: {} }),
      ev("tool.output", { tool: "run_tests", chunk: "..F\n" }),
      ev("tool.result", { id: "c1", name: "run_tests", ok: false, content: "$ pytest\n[exit code 1]",
                          data: { exit_code: 1, duration: 0.5, validation: "test", command: "pytest" } }),
    ]);
    const tool = st.items[1] as any;
    expect(tool.status).toBe("error");
    expect(tool.output).toBe("..F\n");
    expect(st.commands[0]).toMatchObject({ command: "pytest", exitCode: 1, status: "error", validation: "test" });
  });

  it("marks denied tools and policy notices", () => {
    const st = run([
      ev("tool.call", { id: "c1", name: "run_command", arguments: { command: "rm -rf x" } }),
      ev("policy.denied", { reason: "read-only" }),
      ev("tool.result", { id: "c1", ok: false, content: "ERROR: denied", data: { kind: "denied" } }),
    ]);
    expect((st.items[0] as any).status).toBe("denied");
    expect(st.items[1]).toMatchObject({ kind: "notice", level: "warning" });
  });

  it("handles approvals and the plan-approved notice", () => {
    const req = { id: "apr_1", kind: "action", summary: "Edit a.py", tool: "edit_file", reason: "", risk: null, details: {} };
    let st = run([ev("approval.requested", req)]);
    expect(pendingApprovals(st).map((r) => r.id)).toEqual(["apr_1"]);
    st = reduce(st, ev("approval.decided", { id: "apr_1", choice: "approve" }));
    expect(pendingApprovals(st)).toEqual([]);
    st = reduce(st, ev("turn.started", { prompt: "The plan is approved. Implement it now" }));
    expect(st.items[st.items.length - 1]).toMatchObject({ kind: "notice", text: "Plan approved — implementing" });
  });

  it("records plan, summary validations and completion", () => {
    const st = run([
      ev("turn.started", { prompt: "x" }),
      ev("plan.updated", { steps: [{ step: "a", status: "in_progress" }] }),
      ev("tool.call", { id: "c9", name: "read_file", arguments: { path: "a" } }),
      ev("summary", { status: "completed", validations: [{ kind: "test", command: "pytest", exit_code: 0, passed: true, duration: 1 }] }),
      ev("turn.completed", { status: "completed" }),
    ]);
    expect(st.plan[0].step).toBe("a");
    expect(st.validations).toHaveLength(1);
    expect(st.running).toBe(false);
    expect((st.items[1] as any).status).toBe("interrupted");
  });

  it("rebuilds from history and expires approvals that are no longer pending", () => {
    const req = { id: "old", kind: "action", summary: "s", tool: null, reason: "", risk: null, details: {} };
    const live = { ...req, id: "live" };
    const st = fromHistory([ev("turn.started", { prompt: "x" }), ev("approval.requested", req),
      ev("message.completed", { text: "done" })], [live as any], true);
    const approvals = st.items.filter((i) => i.kind === "approval") as any[];
    expect(approvals.find((a) => a.request.id === "old").expired).toBe(true);
    expect(pendingApprovals(st).map((r) => r.id)).toEqual(["live"]);
    expect(st.running).toBe(true);
  });

  it("ignores context-trim warnings but shows others", () => {
    const st = run([ev("warning", { message: "Context trimmed to fit" }), ev("warning", { message: "cut off" })]);
    expect(st.items).toHaveLength(1);
  });

  it("routes delegated agents' activity into per-task lanes", () => {
    const task = (id: string, status: string) => ({ id, key: id, graph_id: "g", role: "implementer", title: id,
      status, spec: { depends_on: [] }, isolation: "worktree", result: {} });
    const child = (type: KodexEvent["type"], data: Record<string, any>) =>
      ({ ...ev(type, { ...data, task_id: "t1" }), agent: "implementer" });
    const st = run([
      ev("turn.started", { prompt: "team task" }),
      ev("task.graph", { graph_id: "g", tasks: [task("t1", "pending"), task("t2", "pending")], notes: [] }),
      ev("task.updated", { task: task("t1", "running") }),
      child("turn.started", { prompt: "Objective: fix" }),
      child("tool.call", { id: "c1", name: "read_file", arguments: { path: "a.py" } }),
      child("approval.requested", { id: "ap1", kind: "action", summary: "Run pytest", tool: "run_tests", reason: "",
                                    risk: null, details: { agent: "t1", task_id: "t1" } }),
      child("turn.completed", { status: "completed" }),
      ev("task.updated", { task: task("t1", "integrated") }),
    ]);
    // The lead's timeline shows one delegation block; the agent's tool call and turn end stay in its lane.
    expect(st.items.map((i) => i.kind)).toEqual(["user", "delegation", "approval"]);
    expect(st.running).toBe(true);
    expect(st.tasks.t1.lane.items.map((i) => i.kind)).toEqual(["user", "tool"]);
    expect(st.tasks.t1.task.status).toBe("integrated");
    expect(st.taskOrder).toEqual(["t1", "t2"]);
    expect(pendingApprovals(st).map((r) => r.id)).toEqual(["ap1"]); // the agent's question goes to the dock
    expect(st.changeTick).toBeGreaterThan(0);
  });

  it("marks agents that were active when the runtime stopped as interrupted", () => {
    const st = fromHistory([
      ev("turn.started", { prompt: "x" }),
      ev("task.graph", { graph_id: "g", tasks: [{ id: "t1", key: "a", status: "running", spec: {}, result: {} }] }),
    ], [], false);
    expect(st.tasks.t1.task.status).toBe("interrupted");
  });
});
