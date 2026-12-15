import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { AgentInfo, ApprovalRequest, ConfigInfo, KodexEvent, Profile, SessionDetail, WorkflowInfo } from "../api/types";
import { attentionTitle, requestAttention, shouldAlert } from "../state/attention";
import { emptyTimeline, fromHistory, pendingApprovals, reduce, type TimelineState } from "../state/timeline";
import { ApprovalDock } from "./ApprovalDock";
import { Composer } from "./Composer";
import { errMsg, useApp } from "./context";
import { ReviewPane, type Tab } from "./ReviewPane";
import { Timeline } from "./Timeline";
import { PROFILE_LABEL } from "./util";

interface Props {
  sessionId: string;
  config: ConfigInfo;
  agents: AgentInfo[];
  branch?: string;
  onSessionChanged: () => void;
  reviewOpen: boolean;
  onToggleReview: () => void;
}

export function Workspace({ sessionId, config, agents, branch, onSessionChanged, reviewOpen, onToggleReview }: Props) {
  const { client, toast } = useApp();
  const [state, setState] = useState<TimelineState>(emptyTimeline);
  const [detail, setDetail] = useState<SessionDetail | null>(null);
  const [connected, setConnected] = useState(true);
  const [tab, setTab] = useState<Tab>("changes");
  const [draft, setDraft] = useState<string | undefined>();
  const [role, setRole] = useState("orchestrator");
  const [team, setTeam] = useState(false);
  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [selectedTask, setSelectedTask] = useState<string | null>(null);
  const loaded = useRef(false);

  // Load history, then apply live events newer than it. Live events arriving during the load are buffered.
  useEffect(() => {
    let buffer: KodexEvent[] = [];
    loaded.current = false;
    setState(emptyTimeline());
    setDetail(null);
    const sub = client.subscribe(sessionId, (ev) => {
      if (!loaded.current) { buffer.push(ev); return; }
      setState((s) => reduce(s, ev));
      if (ev.type === "task.graph") setTab("agents"); // a delegation just started: show the agents
      if (ev.type === "turn.completed" || ev.type === "turn.started") onSessionChanged();
      if (ev.type === "turn.completed" || ev.type === "turn.started") void client.session(sessionId).then(setDetail).catch(() => {});
    }, setConnected);
    (async () => {
      try {
        const [d, hist] = await Promise.all([client.session(sessionId), client.history(sessionId)]);
        let st = fromHistory(hist, d.pending_approvals, d.running);
        const lastTs = st.lastTs;
        for (const ev of buffer) if (ev.ts > lastTs || ev.type === "message.delta" || ev.type === "tool.output") st = reduce(st, ev);
        buffer = [];
        loaded.current = true;
        setState(st);
        setDetail(d);
        setRole(d.session.role ?? "orchestrator");
        setTeam(!!d.effective.team);
      } catch (e) {
        toast(`Could not open the session: ${errMsg(e)}`, true);
      }
    })();
    return () => sub.close();
  }, [sessionId]); // eslint-disable-line react-hooks/exhaustive-deps

  const approvals = useMemo(() => pendingApprovals(state), [state]);

  // A question for the user can block the agent for hours if nobody notices: badge the title, flash the taskbar.
  const askedRef = useRef(0);
  useEffect(() => {
    const n = approvals.length;
    document.title = attentionTitle(n);
    if (shouldAlert(askedRef.current, n, document.hasFocus())) void requestAttention();
    askedRef.current = n;
  }, [approvals.length]);
  useEffect(() => () => { document.title = attentionTitle(0); }, []);
  const running = state.running;
  const waiting = useMemo(() => new Set(approvals.map((a) => a.details?.task_id).filter(Boolean) as string[]), [approvals]);

  // Follow the work: select the agent that is asking something, else the most recent active one.
  useEffect(() => {
    const ask = approvals.find((a) => a.details?.task_id)?.details?.task_id;
    if (ask) { setSelectedTask(ask); return; }
    if (!selectedTask || !state.tasks[selectedTask]) {
      const ids = state.taskOrder;
      const active = ids.filter((id) => state.tasks[id]?.task.status === "running");
      setSelectedTask(active[0] ?? ids[0] ?? null);
    }
  }, [approvals, state.tasks, state.taskOrder]); // eslint-disable-line react-hooks/exhaustive-deps

  const openTask = (id: string) => {
    setSelectedTask(id);
    setTab("agents");
    if (!reviewOpen) onToggleReview();
  };

  const projectPath = detail?.session.project_path;
  useEffect(() => {
    if (!projectPath) return;
    client.workflows(projectPath).then((r) => setWorkflows(r.workflows)).catch(() => setWorkflows([]));
  }, [client, projectPath]);

  const send = useCallback(async (text: string, planFirst: boolean, workflow?: string, vars?: Record<string, string>) => {
    try {
      await client.send(sessionId, text, workflow
        ? { workflow, workflow_vars: vars }
        : { role, plan_first: planFirst, team: role === "orchestrator" ? team : undefined });
      setState((s) => ({ ...s, running: true, thinking: true }));
    } catch (e) { toast(errMsg(e), true); throw e; }
  }, [client, sessionId, role, team, toast]);

  const decide = async (req: ApprovalRequest, choice: "approve" | "approve_session" | "deny", message?: string) => {
    try { await client.decide(sessionId, req.id, choice, message); }
    catch (e) { toast(errMsg(e), true); }
  };

  const patch = async (p: { permission_profile?: Profile; model?: string }) => {
    try {
      await client.updateSession(sessionId, p);
      setDetail(await client.session(sessionId));
      if (p.permission_profile) toast(`Permissions: ${PROFILE_LABEL[p.permission_profile]}`);
    } catch (e) { toast(errMsg(e), true); }
  };

  const eff = detail?.effective;
  const title = detail?.session.title || "New session";
  return (
    <>
      <main className="main" aria-busy={running}>
        <div className={`status-line ${approvals.length ? "waiting" : running ? "running" : ""}`} />
        <header className="topbar">
          <h1 title={title}>{title}</h1>
          {!connected && <span className="conn">Reconnecting to the runtime…</span>}
          <div className="controls">
            {branch && <span className="hint" title="Git branch">on {branch}</span>}
            {detail?.usage && detail.usage.requests > 0 && (
              <span className="hint" title={
                `${detail.usage.requests} model request(s), ${detail.usage.prompt_tokens.toLocaleString()} in / ` +
                `${detail.usage.completion_tokens.toLocaleString()} out, ${detail.usage.model_seconds}s model time` +
                (detail.usage.requests_without_usage ? `; ${detail.usage.requests_without_usage} response(s) had no usage data` : "") +
                (detail.usage.estimated_cost != null ? `; est. cost ${detail.usage.estimated_cost.toFixed(4)}` : "")}>
                {detail.usage.total_tokens.toLocaleString()} tokens
              </span>
            )}
            <select className="select" aria-label="Model" value={eff?.model ?? ""} disabled={running || !eff}
              onChange={(e) => void patch({ model: e.target.value })}>
              {config.models.map((m) => <option key={`${m.provider}/${m.id}`} value={m.id}>{m.id}</option>)}
              {eff && !config.models.some((m) => m.id === eff.model) && <option value={eff.model}>{eff.model}</option>}
            </select>
            <select className="select profile-select" aria-label="Permissions" data-profile={eff?.permission_profile}
              value={eff?.permission_profile ?? "ask"} disabled={running || !eff}
              onChange={(e) => void patch({ permission_profile: e.target.value as Profile })}>
              {(["read-only", "ask", "auto"] as Profile[]).map((p) => <option key={p} value={p}>{PROFILE_LABEL[p]}</option>)}
            </select>
            <button className="btn ghost" onClick={onToggleReview} aria-pressed={reviewOpen}>
              {reviewOpen ? "Hide review" : "Show review"}
            </button>
          </div>
        </header>
        <Timeline state={state} waiting={waiting} onOpenTask={openTask} />
        <ApprovalDock requests={approvals} onDecide={decide} />
        <Composer running={running} disabled={!detail} agents={agents} role={role} onRole={setRole} onSend={send}
          team={team} onTeam={setTeam} workflows={workflows}
          onStop={() => void client.cancel(sessionId).catch((e) => toast(errMsg(e), true))} draft={draft} />
      </main>
      {reviewOpen && (
        <ReviewPane sessionId={sessionId} state={state} running={running} tab={tab} onTab={setTab} onClose={onToggleReview}
          selectedTask={selectedTask} onSelectTask={setSelectedTask} waiting={waiting}
          onRequestRevisions={(t) => setDraft(t + "\n")} />
      )}
    </>
  );
}
