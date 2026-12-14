import { useMemo } from "react";
import type { TaskLane, TimelineState } from "../state/timeline";
import { TASK_ACTIVE } from "../state/timeline";
import { errMsg, useApp } from "./context";
import { Markdown } from "./Markdown";
import { TaskGraph } from "./TaskGraph";
import { Thinking, TimelineItems } from "./Timeline";
import { ROLE_NAME, TASK_STATUS_LABEL, duration, relTime, taskTone } from "./util";

interface Props {
  sessionId: string;
  state: TimelineState;
  selected: string | null;
  waiting: Set<string>;
  onSelect: (id: string) => void;
}

/** Every delegation of this session as a graph, and the selected agent's assignment, result and activity. */
export function AgentsPane({ sessionId, state, selected, waiting, onSelect }: Props) {
  const graphs = useMemo(() => {
    const out = new Map<string, TaskLane[]>();
    for (const id of state.taskOrder) {
      const l = state.tasks[id];
      if (!l) continue;
      const g = out.get(l.task.graph_id) ?? [];
      g.push(l);
      out.set(l.task.graph_id, g);
    }
    return [...out.entries()];
  }, [state.tasks, state.taskOrder]);

  if (!graphs.length) {
    return (
      <div className="pane">
        <div className="empty">
          <strong>No agents yet.</strong>
          Turn on “Use a team of agents” and the lead can hand independent parts of a task to specialist agents. They
          run side by side, writers in isolated copies, and their changes are merged here for you to review.
        </div>
      </div>
    );
  }
  const current = (selected && state.tasks[selected]) || null;
  return (
    <div className="pane agents-pane">
      {graphs.map(([gid, lanes], i) => (
        <section key={gid} className="graph-block" aria-label={`Delegation ${i + 1}`}>
          <div className="graph-caption">
            {graphs.length > 1 ? `Delegation ${i + 1}` : "Delegation"}
            <span className="hint">, {relTime(lanes[0].task.started_at ?? lanes[0].lane.lastTs ?? Date.now() / 1000)}</span>
          </div>
          <TaskGraph lanes={lanes} selected={selected} waiting={waiting} onSelect={onSelect} />
        </section>
      ))}
      {current ? <TaskDetail sessionId={sessionId} lane={current} waiting={waiting.has(current.task.id)} />
        : <p className="hint">Select an agent to see its assignment, result and activity.</p>}
    </div>
  );
}

function TaskDetail({ sessionId, lane, waiting }: { sessionId: string; lane: TaskLane; waiting: boolean }) {
  const { client, toast } = useApp();
  const t = lane.task;
  const r = t.result ?? {};
  const active = TASK_ACTIVE.has(t.status);
  const stop = async () => {
    try { await client.cancelTask(sessionId, t.id); toast(`Stopping ${t.title}`); } catch (e) { toast(errMsg(e), true); }
  };
  const applied = t.status === "integrated";
  const kept = ["conflict", "rejected", "failed", "timed_out", "cancelled"].includes(t.status) && !!t.patch;
  return (
    <article className="task-detail" aria-label={`Agent: ${t.title}`}>
      <header>
        <div>
          <div className="hint">{ROLE_NAME[t.role] ?? t.role}</div>
          <h3>{t.title}</h3>
        </div>
        <span className={`chip tone-${taskTone(t.status, waiting)}`}>
          {waiting ? "Waiting for you" : TASK_STATUS_LABEL[t.status] ?? t.status}
        </span>
        {t.status === "running" && <button className="btn small danger" onClick={() => void stop()}>Stop this agent</button>}
      </header>

      {t.status === "conflict" && (
        <div className="callout bad">
          <strong>Nothing from this agent was applied.</strong> Its edits overlap changes made in your workspace after it
          started (by another agent or by you):
          <ul>{(r.conflicts ?? []).map((c) => <li key={c.path}><span className="mono">{c.path}</span>: {c.reason}</li>)}</ul>
          The lead was told and can redo the task on the current code.
        </div>
      )}
      {r.error && t.status !== "conflict" && <div className="callout muted">{r.error}</div>}
      {(r.out_of_scope ?? []).length > 0 && (
        <div className="callout warn">Changed files outside its assignment: <span className="mono">{r.out_of_scope!.join(", ")}</span></div>
      )}

      <dl className="kv">
        <dt>Objective</dt><dd>{t.spec.objective}</dd>
        {t.spec.completion_criteria && <><dt>Done when</dt><dd>{t.spec.completion_criteria}</dd></>}
        {(t.spec.files ?? []).length > 0 && <><dt>Expected files</dt><dd className="mono">{t.spec.files.join(", ")}</dd></>}
        {(t.spec.depends_on ?? []).length > 0 && <><dt>Started after</dt><dd>{t.spec.depends_on.join(", ")}</dd></>}
        <dt>Worked in</dt>
        <dd>{t.isolation === "worktree" ? `An isolated copy of your project${applied ? ", merged into your workspace afterwards" : ""}`
          : t.isolation === "shared" ? "Your workspace" : "Not started"}</dd>
        {t.finished_at && t.started_at && <><dt>Time</dt><dd>{duration(t.started_at, t.finished_at)}{r.steps ? `, ${r.steps} steps` : ""}
          {r.tokens ? `, ${r.tokens.toLocaleString()} tokens` : ""}</dd></>}
        {(r.changed ?? []).length > 0 && <><dt>{applied ? "Merged" : "Files"}</dt>
          <dd className="mono">{r.changed!.map((c) => c.path).join(", ")}</dd></>}
      </dl>

      {(r.validations ?? []).length > 0 && (
        <ul className="checks">
          {r.validations!.map((v, i) => (
            <li key={i} className={v.passed ? "ok" : "bad"}>
              {v.passed ? "Passed" : v.timed_out ? "Timed out" : `Failed (exit ${v.exit_code})`}: <span className="mono">{v.command}</span>
              {t.isolation === "worktree" && <span className="hint">, in its copy before merging</span>}
            </li>
          ))}
        </ul>
      )}

      {r.report && (
        <section>
          <h4>Report</h4>
          <Markdown text={r.report} />
        </section>
      )}

      {t.patch && (
        <details className="patch" open={kept}>
          <summary>{applied ? "Changes it merged" : kept ? "Its changes (kept for reference, not applied)" : "Its changes"}</summary>
          <pre className="out">{colorDiff(t.patch)}</pre>
        </details>
      )}

      <section>
        <h4>Activity</h4>
        {lane.lane.items.length ? (
          <div className="lane"><TimelineItems lane state={r.report ? {
            ...lane.lane, // the final message is the report shown above
            items: lane.lane.items.filter((i) => !(i.kind === "assistant" && i.text.trim() === r.report!.trim())),
          } : lane.lane} /></div>
        ) : <p className="hint">{active ? "Starting…" : "No activity recorded."}</p>}
        {lane.lane.running && lane.lane.thinking && <Thinking state={lane.lane} />}
      </section>
    </article>
  );
}

function colorDiff(text: string) {
  return text.split("\n").map((l, i) => {
    const cls = l.startsWith("+++") || l.startsWith("---") ? "d-file" : l.startsWith("@@") ? "d-hunk"
      : l.startsWith("+") ? "d-add" : l.startsWith("-") ? "d-del" : undefined;
    return <span key={i} className={cls}>{l}{"\n"}</span>;
  });
}
