import { useEffect, useMemo, useState } from "react";
import type { FileChange, Hunk } from "../api/types";
import type { TimelineState } from "../state/timeline";
import { AgentsPane } from "./AgentsPane";
import { errMsg, useApp } from "./context";
import { ROLE_NAME } from "./util";

export type Tab = "changes" | "agents" | "plan" | "terminal" | "tests";
interface Comment { path: string; line: number; text: string }

interface Props {
  sessionId: string;
  state: TimelineState;
  running: boolean;
  tab: Tab;
  onTab: (t: Tab) => void;
  onClose: () => void;
  onRequestRevisions: (text: string) => void;
  selectedTask: string | null;
  onSelectTask: (id: string) => void;
  waiting: Set<string>;
}

export function ReviewPane({ sessionId, state, running, tab, onTab, onClose, onRequestRevisions, selectedTask,
                             onSelectTask, waiting }: Props) {
  const { client, toast } = useApp();
  const [changes, setChanges] = useState<FileChange[]>([]);
  const [comments, setComments] = useState<Comment[]>([]);
  const [loadErr, setLoadErr] = useState<string | null>(null);

  const refresh = async () => {
    try { setChanges(await client.changes(sessionId)); setLoadErr(null); } catch (e) { setLoadErr(errMsg(e)); }
  };
  useEffect(() => { setComments([]); }, [sessionId]);
  useEffect(() => { void refresh(); }, [sessionId, state.changeTick]); // eslint-disable-line react-hooks/exhaustive-deps

  // Commands and checks from delegated agents, labelled with the agent, alongside the lead's own.
  const lanes = state.taskOrder.map((id) => state.tasks[id]).filter(Boolean);
  const commands = useMemo(() => [
    ...state.commands.map((c) => ({ ...c, who: null as string | null })),
    ...lanes.flatMap((l) => l.lane.commands.map((c) => ({ ...c, who: `${l.task.title} (${ROLE_NAME[l.task.role] ?? l.task.role}${l.task.isolation === "worktree" ? ", isolated copy" : ""})` }))),
  ].sort((a, b) => a.ts - b.ts), [state.commands, lanes]); // eslint-disable-line react-hooks/exhaustive-deps
  const validations = useMemo(() => {
    // Checks an agent ran in the real workspace also appear in the lead's summary once it finishes; show them once.
    const seen = new Set(state.validations.map((v) => `${v.command}|${v.duration}`));
    return [
      ...state.validations.map((v) => ({ ...v, who: null as string | null, isolated: false })),
      ...lanes.flatMap((l) => (l.task.result?.validations ?? [])
        .filter((v) => !seen.has(`${v.command}|${v.duration}`))
        .map((v) => ({ ...v, ts: l.task.finished_at ?? 0, who: l.task.title, isolated: l.task.isolation === "worktree" }))),
    ].sort((a, b) => (a.ts ?? 0) - (b.ts ?? 0));
  }, [state.validations, lanes]); // eslint-disable-line react-hooks/exhaustive-deps

  const failedTests = useMemo(() => {
    const latest = new Map<string, boolean>();
    validations.filter((v) => !v.isolated).forEach((v) => latest.set(v.kind, v.passed));
    return [...latest.values()].some((p) => !p);
  }, [validations]);
  const agentTrouble = lanes.some((l) => ["conflict", "failed", "timed_out"].includes(l.task.status));

  const act = async (fn: () => Promise<unknown>, done: string) => {
    try { await fn(); toast(done); await refresh(); } catch (e) { toast(errMsg(e), true); }
  };

  const sendComments = () => {
    const lines = comments.map((c) => `- ${c.path}:${c.line}: ${c.text}`).join("\n");
    onRequestRevisions(`Please revise your changes based on these review comments:\n${lines}`);
    setComments([]);
  };

  const tabs: { id: Tab; label: string; n?: number; alert?: boolean; signal?: boolean }[] = [
    { id: "changes", label: "Changes", n: changes.length },
    ...(lanes.length ? [{ id: "agents" as Tab, label: "Agents", n: lanes.length, alert: agentTrouble, signal: waiting.size > 0 }] : []),
    { id: "plan", label: "Plan", n: state.plan.length || undefined },
    { id: "terminal", label: "Terminal", n: commands.length || undefined },
    { id: "tests", label: "Tests", n: validations.length || undefined, alert: failedTests },
  ];

  return (
    <aside className="review" aria-label="Review">
      <div className="tabs" role="tablist">
        {tabs.map((t) => (
          <button key={t.id} role="tab" className="tab" aria-selected={tab === t.id} onClick={() => onTab(t.id)}>
            {t.label}{t.n ? <span className={`n ${t.alert ? "alert" : t.signal ? "signal" : ""}`}>{t.n}</span> : null}
          </button>
        ))}
        <button className="btn ghost small review-close" onClick={onClose}>Close</button>
      </div>
      {tab === "changes" && (
        <>
          <div className="pane">
            {loadErr && <div className="error-text">{loadErr}</div>}
            {!changes.length ? (
              <div className="empty"><strong>No changes yet.</strong>Files Kodex edits in this session appear here as a diff. Your own
                uncommitted work is never included.</div>
            ) : changes.map((c) => (
              <FileDiff key={c.path} change={c} running={running} comments={comments.filter((x) => x.path === c.path)}
                onComment={(line, text) => setComments((cs) => [...cs.filter((x) => !(x.path === c.path && x.line === line)),
                  ...(text ? [{ path: c.path, line, text }] : [])])}
                onAccept={(accepted) => act(() => client.review(sessionId, c.path, accepted ? "accepted" : "pending"),
                  accepted ? `Marked ${c.path} as reviewed` : `Marked ${c.path} for review`)}
                onRevertHunk={(h) => act(() => client.revertHunk(sessionId, c.path, h), `Reverted a change in ${c.path}`)}
                onRevertFile={() => act(async () => {
                  const r = await client.rollback(sessionId, [c.path]);
                  if (r.skipped.length) throw new Error(`${c.path} was edited after Kodex changed it, so it was left as is.`);
                }, `Reverted ${c.path}`)} />
            ))}
          </div>
          {changes.length > 0 && (
            <div className="review-bar">
              <span className="hint">
                {changes.filter((c) => c.review === "accepted").length} of {changes.length} files reviewed
                {comments.length ? `, ${comments.length} comment${comments.length > 1 ? "s" : ""}` : ""}
              </span>
              <span className="spacer" />
              <button className="btn" disabled={running || !comments.length} onClick={sendComments}>Request revisions</button>
              <button className="btn danger" disabled={running}
                onClick={() => { if (confirm("Revert every change Kodex made in this session?")) void act(() => client.rollback(sessionId), "Reverted all changes"); }}>
                Revert all
              </button>
            </div>
          )}
        </>
      )}
      {tab === "plan" && (
        <div className="pane">
          {!state.plan.length ? <div className="empty"><strong>No plan yet.</strong>For multi-step work Kodex writes a plan and
            keeps it updated here. Tick “Plan first and ask me” to approve it before any change is made.</div> : (
            <>
              {state.planExplanation && <p className="hint">{state.planExplanation}</p>}
              <ol className="plan-list">
                {state.plan.map((s, i) => (
                  <li key={i} className={s.status}>
                    <span className="mark" aria-label={s.status}>{s.status === "completed" ? "✓" : s.status === "in_progress" ? "▸" : "○"}</span>
                    <span>{s.step}</span>
                  </li>
                ))}
              </ol>
            </>
          )}
        </div>
      )}
      {tab === "agents" && <AgentsPane sessionId={sessionId} state={state} selected={selectedTask} waiting={waiting}
        onSelect={onSelectTask} />}
      {tab === "terminal" && (
        <div className="pane">
          {!commands.length ? <div className="empty"><strong>No commands run.</strong>Commands Kodex runs appear here with
            their exit code, duration and full output.</div> :
            [...commands].reverse().map((c, idx) => (
              <details className="cmd" key={`${c.who ?? "lead"}-${c.id}`} open={idx === 0}>
                {c.who && <div className="cmd-who">{c.who}</div>}
                <summary>
                  <span className="c">$ {c.command}</span>
                  <span className={`meta state ${c.status}`}>
                    {c.status === "running" ? "running" : c.status === "denied" ? "blocked" : c.status === "interrupted" ? "stopped"
                      : c.exitCode != null ? `exit ${c.exitCode}` : c.status}
                    {c.duration != null ? `, ${c.duration}s` : ""}
                  </span>
                </summary>
                <pre className="out">{c.output || "(no output)"}</pre>
              </details>
            ))}
        </div>
      )}
      {tab === "tests" && <TestsView state={state} validations={validations} />}
    </aside>
  );
}

type LabelledValidation = TimelineState["validations"][number] & { who: string | null; isolated: boolean };

function TestsView({ state, validations: v }: { state: TimelineState; validations: LabelledValidation[] }) {
  const latest = new Map<string, (typeof v)[number]>();
  v.filter((x) => !x.isolated).forEach((x) => latest.set(`${x.kind}`, x));
  const overall = !latest.size ? "not_run" : [...latest.values()].every((x) => x.passed) ? "passed" : "failed";
  const changed = (state.lastSummary?.changes ?? []).length > 0;
  return (
    <div className="pane">
      <div className={`test-verdict ${overall}`}>
        {overall === "passed" ? "Latest validation passed" : overall === "failed" ? "Latest validation failed"
          : changed ? "Changes are not validated yet" : "No tests or builds have run"}
      </div>
      {!v.length && <p className="hint">Kodex records every test, build and lint command it runs, with the real exit code.
        Ask it to run the tests, or set test_command in .kodex/config.yaml.</p>}
      {[...v].reverse().map((x, i) => (
        <div className="cmd" key={i}>
          <div style={{ display: "flex", gap: 8, alignItems: "baseline" }}>
            <span className={x.passed ? "plus" : "minus"}>{x.passed ? "Passed" : x.timed_out ? "Timed out" : "Failed"}</span>
            <span className="c">{x.kind}: {x.command}</span>
            <span className="meta">{x.exit_code != null ? `exit ${x.exit_code}, ` : ""}{x.duration}s</span>
          </div>
          {x.who && <div className="hint">Run by {x.who}{x.isolated ? " in its isolated copy, before merging" : " in your workspace"}</div>}
          {x.summary && <div className="hint mono">{x.summary}</div>}
        </div>
      ))}
    </div>
  );
}

interface FileDiffProps {
  change: FileChange;
  running: boolean;
  comments: Comment[];
  onComment: (line: number, text: string) => void;
  onAccept: (accepted: boolean) => void;
  onRevertHunk: (index: number) => void;
  onRevertFile: () => void;
}

function FileDiff({ change: c, running, comments, onComment, onAccept, onRevertHunk, onRevertFile }: FileDiffProps) {
  const [editing, setEditing] = useState<number | null>(null);
  const letter = c.status === "added" ? "A" : c.status === "deleted" ? "D" : "M";
  return (
    <div className="file-block">
      <div className="file-head">
        <span className={`status-letter ${c.status}`} title={c.status}>{letter}</span>
        <span className="path">{c.path}</span>
        <span className="plus">+{c.additions}</span><span className="minus">−{c.deletions}</span>
        <label className="toggle" title="Mark this file as reviewed">
          <input type="checkbox" checked={c.review === "accepted"} onChange={(e) => onAccept(e.target.checked)} /> Reviewed
        </label>
        <button className="btn small danger" disabled={running} onClick={onRevertFile}>Revert file</button>
      </div>
      {c.pre_dirty && <div className="file-flag">This file had your uncommitted edits. They are kept and not shown here.</div>}
      {c.externally_modified && <div className="file-flag">Edited outside Kodex after its last change. Reverting is blocked to protect that edit.</div>}
      {!c.hunks.length && <pre className="out">{c.diff}</pre>}
      {c.hunks.map((h) => (
        <HunkView key={h.index} hunk={h} disabled={running || c.externally_modified} comments={comments}
          editing={editing} setEditing={setEditing} onComment={onComment} onRevert={() => onRevertHunk(h.index)} />
      ))}
    </div>
  );
}

function HunkView({ hunk, disabled, comments, editing, setEditing, onComment, onRevert }: {
  hunk: Hunk; disabled: boolean; comments: Comment[]; editing: number | null; setEditing: (n: number | null) => void;
  onComment: (line: number, text: string) => void; onRevert: () => void;
}) {
  return (
    <div className="hunk">
      <div className="hunk-head">
        <span>{hunk.header}</span>
        <button className="btn small ghost" disabled={disabled} onClick={onRevert} title="Undo just this part of the change">Revert hunk</button>
      </div>
      <table className="diff">
        <tbody>
          {hunk.lines.map((l, i) => {
            const line = l.new ?? l.old ?? 0;
            const comment = comments.find((c) => c.line === line && l.type !== "del");
            return [
              <tr key={i} className={l.type}>
                <td className="ln">{l.old ?? ""}</td>
                <td className="ln" title={l.type !== "del" ? "Comment on this line" : undefined}
                  onClick={() => l.type !== "del" && setEditing(editing === line ? null : line)}>{l.new ?? ""}</td>
                <td className="code">{l.text}</td>
              </tr>,
              (editing === line && l.type !== "del") || comment ? (
                <tr key={`c${i}`} className="comment-row">
                  <td colSpan={3}>
                    {editing === line ? (
                      <CommentBox initial={comment?.text ?? ""} onSave={(t) => { onComment(line, t); setEditing(null); }}
                        onCancel={() => setEditing(null)} />
                    ) : (
                      <span>Your comment: {comment!.text} <button className="btn small ghost" onClick={() => setEditing(line)}>Edit</button></span>
                    )}
                  </td>
                </tr>
              ) : null,
            ];
          })}
        </tbody>
      </table>
    </div>
  );
}

function CommentBox({ initial, onSave, onCancel }: { initial: string; onSave: (t: string) => void; onCancel: () => void }) {
  const [t, setT] = useState(initial);
  return (
    <div>
      <input className="input" autoFocus value={t} onChange={(e) => setT(e.target.value)} placeholder="What should change here?"
        onKeyDown={(e) => { if (e.key === "Enter") onSave(t.trim()); if (e.key === "Escape") onCancel(); }} />
      <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
        <button className="btn small" onClick={() => onSave(t.trim())}>{initial ? "Update comment" : "Add comment"}</button>
        {initial && <button className="btn small ghost" onClick={() => onSave("")}>Remove</button>}
        <button className="btn small ghost" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}
