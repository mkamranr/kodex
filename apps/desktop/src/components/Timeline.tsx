import { useEffect, useRef, useState } from "react";
import type { Item, TaskLane, TimelineState } from "../state/timeline";
import { Markdown } from "./Markdown";
import { ROLE_NAME, STATUS_LABEL, TASK_STATUS_LABEL, TOOL_VERB, taskTone, toolArg } from "./util";

type ToolItem = Extract<Item, { kind: "tool" }>;

const STATE_TEXT: Record<string, string> = {
  running: "running", ok: "done", error: "failed", denied: "blocked", interrupted: "stopped",
};

function ToolRow({ item }: { item: ToolItem }) {
  const [open, setOpen] = useState(false);
  const isCmd = item.name === "run_command" || item.name === "run_tests";
  const exit = item.data?.exit_code;
  const state = item.status === "error" && isCmd && exit != null ? `exit ${exit}` : STATE_TEXT[item.status];
  const showLive = isCmd && item.status === "running" && item.output;
  const body = item.content ?? item.output;
  return (
    <div>
      <button className="tool-row" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="name">{TOOL_VERB[item.name] ?? item.name}</span>
        <span className="arg" title={toolArg(item.name, item.args)}>{toolArg(item.name, item.args)}</span>
        <span className={`state ${item.status}`}>{state}</span>
      </button>
      {(open || showLive) && (
        <div className="tool-detail">
          {item.data?.diff ? <pre className="out">{item.data.diff}</pre>
            : <pre className="out">{(showLive ? item.output : body) || "(no output)"}</pre>}
        </div>
      )}
    </div>
  );
}

function Summary({ d }: { d: Record<string, any> }) {
  const status: string = d.status;
  const vstatus: string = d.validation_status;
  const changes: any[] = d.changes ?? [];
  const vals: any[] = d.validations ?? [];
  const verdictClass = status === "completed" && vstatus === "failed" ? "warn" : status;
  const verdict = status === "completed" && vstatus === "failed" ? "Completed, but validation failed"
    : STATUS_LABEL[status] ?? status;
  return (
    <div className="summary" aria-label="Task summary">
      <div className={`verdict ${verdictClass}`}>{verdict}</div>
      {d.error && <div className="error-text">{d.error}</div>}
      {changes.length > 0 && (
        <ul>
          {changes.map((c) => (
            <li key={c.path}>
              <span className="path">{c.path}</span>{" "}
              <span className="plus">+{c.additions}</span> <span className="minus">−{c.deletions}</span>
              {c.pre_existing_user_changes && <span className="hint">, your uncommitted edits kept</span>}
              {c.externally_modified && <span className="hint">, edited outside Kodex afterwards</span>}
            </li>
          ))}
        </ul>
      )}
      {(d.shell_changed_files ?? []).length > 0 && (
        <div className="hint">Also changed by commands (not undoable here): {d.shell_changed_files.join(", ")}</div>
      )}
      {vals.length > 0 ? (
        <ul>
          {vals.map((v, i) => (
            <li key={i} className={v.passed ? "plus" : "minus"}>
              {v.passed ? "Passed" : v.timed_out ? "Timed out" : `Failed (exit ${v.exit_code})`}: <span className="path">{v.command}</span>
            </li>
          ))}
        </ul>
      ) : changes.length > 0 ? (
        <div className="verdict warn" style={{ fontWeight: 400 }}>Not validated: no tests or builds ran for these changes.</div>
      ) : null}
    </div>
  );
}

function groupItems(items: Item[]): (Item | ToolItem[])[] {
  const out: (Item | ToolItem[])[] = [];
  for (const i of items) {
    const last = out[out.length - 1];
    if (i.kind === "tool") {
      if (Array.isArray(last)) last.push(i);
      else out.push([i]);
    } else out.push(i);
  }
  return out;
}

function Delegation({ ids, notes, tasks, waiting, onOpenTask }: {
  ids: string[]; notes: string[]; tasks: Record<string, TaskLane>; waiting: Set<string>; onOpenTask?: (id: string) => void;
}) {
  const lanes = ids.map((id) => tasks[id]).filter(Boolean);
  const parallel = lanes.filter((l) => !(l.task.spec.depends_on ?? []).length).length;
  return (
    <div className="delegation" aria-label="Delegated tasks">
      <div className="d-head">
        Handed {lanes.length === 1 ? "one task" : `${lanes.length} tasks`} to specialist agents
        {parallel > 1 && <span className="hint">, {parallel} start together</span>}
      </div>
      <ul>
        {lanes.map(({ task: t }) => {
          const wait = waiting.has(t.id);
          const after = t.spec.depends_on ?? [];
          return (
            <li key={t.id}>
              <button onClick={() => onOpenTask?.(t.id)}>
                <span className={`mark tone-${taskTone(t.status, wait)}`} aria-hidden="true" />
                <span className="t">{t.title}</span>
                <span className="r">{ROLE_NAME[t.role] ?? t.role}{after.length ? `, after ${after.join(", ")}` : ""}</span>
                <span className={`st tone-${taskTone(t.status, wait)}`}>{wait ? "Waiting for you" : TASK_STATUS_LABEL[t.status] ?? t.status}</span>
              </button>
            </li>
          );
        })}
      </ul>
      {notes.map((n, i) => <div className="hint" key={i}>{n}</div>)}
    </div>
  );
}

interface ItemsProps {
  state: TimelineState;
  /** Rendering an agent's lane: its first message is the lead's assignment, not the user's. */
  lane?: boolean;
  waiting?: Set<string>;
  onOpenTask?: (id: string) => void;
}

export function Timeline({ state, waiting, onOpenTask }: { state: TimelineState; waiting?: Set<string>; onOpenTask?: (id: string) => void }) {
  const ref = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  useEffect(() => {
    const el = ref.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  });
  const onScroll = () => {
    const el = ref.current;
    if (el) stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  };
  if (!state.items.length) {
    return (
      <div className="timeline" ref={ref}>
        <div className="timeline-inner">
          <div className="empty">
            <strong>Describe a task for this repository.</strong>
            Kodex inspects the code, plans, edits and runs your tests. You approve consequential actions and review
            every change before keeping it.
          </div>
        </div>
      </div>
    );
  }
  return (
    <div className="timeline" ref={ref} onScroll={onScroll} aria-live="polite">
      <div className="timeline-inner">
        <TimelineItems state={state} waiting={waiting} onOpenTask={onOpenTask} />
        {state.running && state.thinking && <Thinking state={state} />}
      </div>
    </div>
  );
}

/** Live indicator for the current model step: elapsed time, and the model's reasoning as it streams. */
export function Thinking({ state }: { state: TimelineState }) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  const [open, setOpen] = useState(false);
  useEffect(() => { const t = setInterval(() => setNow(Date.now() / 1000), 1000); return () => clearInterval(t); }, []);
  const secs = state.stepStartedAt ? Math.max(0, Math.round(now - state.stepStartedAt)) : 0;
  const elapsed = secs >= 60 ? `${Math.floor(secs / 60)}m ${secs % 60}s` : `${secs}s`;
  const text = state.reasoning.trim();
  const tail = text.split("\n").filter((l) => l.trim()).slice(-3).join("\n");
  return (
    <div className="thinking" role="status">
      <span>{text ? "Thinking" : "Waiting for the model"}{secs ? ` · ${elapsed}` : ""}</span>
      {text && <button className="linkish" onClick={() => setOpen((v) => !v)}>{open ? "Hide reasoning" : "Show reasoning"}</button>}
      {text && <pre className="reasoning">{open ? text : tail}</pre>}
    </div>
  );
}

export function TimelineItems({ state, lane, waiting = new Set(), onOpenTask }: ItemsProps) {
  return (
    <>
        {groupItems(state.items).map((g) => {
          if (Array.isArray(g)) return <div className="tools" key={g[0].key}>{g.map((t) => <ToolRow key={t.key} item={t} />)}</div>;
          switch (g.kind) {
            case "user":
              return (
                lane ? (
                  <details className="assignment" key={g.key}>
                    <summary>Assignment from the lead</summary>
                    <Markdown text={g.text} />
                  </details>
                ) : (
                  <div className="turn-user" key={g.key}>
                    <div className="who">You{g.role && g.role !== "orchestrator" ? `, to the ${g.role}` : ""}</div>
                    {g.text}
                  </div>
                )
              );
            case "assistant":
              return (
                <div key={g.key} className={g.streaming ? "caret" : ""}>
                  {!lane && g.agent && g.agent !== "orchestrator" && <div className="agent-tag">{g.agent}</div>}
                  <Markdown text={g.text} />
                </div>
              );
            case "approval": {
              const d = g.decision;
              if (!d && !g.expired) return null; // live approvals render in the dock
              const denied = !d || d.choice === "deny";
              return (
                <div key={g.key} className={`approval-log ${denied ? "denied" : ""}`}>
                  {g.expired ? "Approval expired" : d!.choice === "deny" ? "You denied" : d!.choice === "approve_session"
                    ? "You allowed for this session" : "You allowed"}: {g.request.summary}
                  {d?.message ? ` (“${d.message}”)` : ""}
                </div>
              );
            }
            case "notice":
              return <div key={g.key} className={`notice ${g.level}`}>{g.text}</div>;
            case "summary":
              return lane ? null : <Summary key={g.key} d={g.data} />;
            case "delegation":
              return <Delegation key={g.key} ids={g.taskIds} notes={g.notes} tasks={state.tasks} waiting={waiting}
                onOpenTask={onOpenTask} />;
            default:
              return null;
          }
        })}
    </>
  );
}
