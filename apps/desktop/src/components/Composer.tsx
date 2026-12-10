import { useEffect, useRef, useState } from "react";
import type { AgentInfo, WorkflowInfo } from "../api/types";

interface Props {
  running: boolean;
  disabled?: boolean;
  agents: AgentInfo[];
  role: string;
  onRole: (r: string) => void;
  onSend: (text: string, planFirst: boolean, workflow?: string, vars?: Record<string, string>) => Promise<void>;
  onStop: () => void;
  draft?: string;
  team: boolean;
  onTeam: (v: boolean) => void;
  workflows?: WorkflowInfo[];
}

export function Composer({ running, disabled, agents, role, onRole, onSend, onStop, draft, team, onTeam, workflows = [] }: Props) {
  const [text, setText] = useState("");
  const [plan, setPlan] = useState(false);
  const [workflow, setWorkflow] = useState("");
  const [vars, setVars] = useState<Record<string, string>>({});
  const wf = workflows.find((w) => w.name === workflow);
  const missing = (wf?.params ?? []).filter((p) => p.required && !(vars[p.name] ?? "").trim());
  const ta = useRef<HTMLTextAreaElement>(null);
  useEffect(() => { if (draft) { setText(draft); ta.current?.focus(); } }, [draft]);
  useEffect(() => {
    const el = ta.current;
    if (el) { el.style.height = "auto"; el.style.height = `${Math.min(el.scrollHeight, 240)}px`; }
  }, [text]);
  const send = async () => {
    const t = text.trim();
    if (!t || running || disabled || missing.length) return;
    setText("");
    const values = Object.fromEntries(Object.entries(vars).filter(([k, v]) => v.trim() && wf?.params.some((p) => p.name === k)));
    try { await onSend(t, plan, wf ? wf.name : undefined, wf ? values : undefined); } catch { setText(t); }
  };
  const canPlan = role === "orchestrator";
  const canWorkflow = canPlan && workflows.length > 0;
  return (
    <div className="composer">
      <div className="composer-box">
        <textarea ref={ta} value={text} onChange={(e) => setText(e.target.value)} rows={2} aria-label="Task for Kodex"
          placeholder={running ? "Kodex is working. Stop it to send a new task." : "Describe a task, ask about the code, or request a review"}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); } }} />
        <div className="composer-bar">
          <select className="select" value={role} onChange={(e) => onRole(e.target.value)} aria-label="Agent role">
            {agents.map((a) => <option key={a.name} value={a.name}>{a.name === "orchestrator" ? "Full task" : a.title}</option>)}
          </select>
          {canWorkflow && (
            <select className="select" value={workflow} onChange={(e) => setWorkflow(e.target.value)} aria-label="Workflow"
              title={wf ? `${wf.description} (${wf.roles.join(" > ")})` : "Run a reusable workflow: a fixed team of agents for common tasks"}>
              <option value="">No workflow</option>
              {workflows.map((w) => <option key={w.name} value={w.name}>Workflow: {w.name}</option>)}
            </select>
          )}
          {wf?.params.map((p) => (
            <input key={p.name} className="input small" style={{ width: 160 }} aria-label={`Workflow ${p.name}`}
              placeholder={p.required ? `${p.name} (required)` : p.name} title={p.description}
              value={vars[p.name] ?? ""} onChange={(e) => setVars((v) => ({ ...v, [p.name]: e.target.value }))} />
          ))}
          {canPlan && !wf && (
            <label className="toggle">
              <input type="checkbox" checked={plan} onChange={(e) => setPlan(e.target.checked)} />
              Plan first and ask me
            </label>
          )}
          {canPlan && !wf && (
            <label className="toggle" title="The lead agent may hand independent parts of the task to specialist agents that work in parallel">
              <input type="checkbox" checked={team} onChange={(e) => onTeam(e.target.checked)} />
              Use a team of agents
            </label>
          )}
          <span className="spacer" />
          <span className="hint">Enter to send, Shift+Enter for a new line</span>
          {running
            ? <button className="btn danger" onClick={onStop}>Stop</button>
            : <button className="btn primary" disabled={!text.trim() || disabled || missing.length > 0} onClick={() => void send()}>{wf ? "Run workflow" : "Send"}</button>}
        </div>
      </div>
    </div>
  );
}
