import { useCallback, useEffect, useRef, useState } from "react";
import { ConnectionError, KodexClient, isTauri, resolveConnection } from "./api/client";
import type { AgentInfo, ConfigInfo, ProjectInfo, SessionRecord } from "./api/types";
import { AppProvider, errMsg, useApp } from "./components/context";
import { Logo } from "./components/Logo";
import { Rail } from "./components/Rail";
import { Settings, type Section } from "./components/Settings";
import { matchShortcut } from "./components/shortcuts";
import { Welcome } from "./components/Welcome";
import { Workspace } from "./components/Workspace";

const LAST_PROJECT = "kodex.lastProject";

type Boot =
  | { kind: "connecting" }
  | { kind: "failed"; reason: "missing-token" | "unreachable"; detail: string }
  | { kind: "ready"; client: KodexClient; version: string };

export function App() {
  const [boot, setBoot] = useState<Boot>({ kind: "connecting" });
  const connect = useCallback(async () => {
    setBoot({ kind: "connecting" });
    try {
      const conn = await resolveConnection();
      const client = new KodexClient(conn);
      const h = await client.health();
      setBoot({ kind: "ready", client, version: h.version });
    } catch (e) {
      if (e instanceof ConnectionError) setBoot({ kind: "failed", reason: "missing-token", detail: "" });
      else setBoot({ kind: "failed", reason: "unreachable", detail: errMsg(e) });
    }
  }, []);
  useEffect(() => { void connect(); }, [connect]);

  if (boot.kind === "connecting") return <div className="page"><div className="page-inner"><span className="wordmark"><Logo />Kodex</span><p className="lead">Starting the local runtime…</p></div></div>;
  if (boot.kind === "failed") return <ConnectFailed reason={boot.reason} detail={boot.detail} onRetry={() => void connect()} />;
  return <AppProvider client={boot.client}><Main version={boot.version} /></AppProvider>;
}

function ConnectFailed({ reason, detail, onRetry }: { reason: string; detail: string; onRetry: () => void }) {
  return (
    <div className="page"><div className="page-inner">
      <span className="wordmark"><Logo />Kodex</span>
      {reason === "missing-token" ? (
        <>
          <h1>Open Kodex from the address it printed</h1>
          <p className="lead">This page needs the access token that <code className="mono">kodex desktop</code> or
            {" "}<code className="mono">kodex serve</code> prints when it starts. Run it again and open the full address,
            including the part after #.</p>
        </>
      ) : (
        <>
          <h1>The Kodex runtime is not responding</h1>
          <p className="lead">{isTauri()
            ? "The desktop app could not start the runtime. Check that Kodex is installed and that kodex is on your PATH, or set KODEX_BIN to its location."
            : "Start it again with kodex desktop, then retry."}</p>
          {detail && <p className="error-text mono">{detail}</p>}
          <button className="btn primary" onClick={onRetry}>Retry</button>
        </>
      )}
    </div></div>
  );
}

function Main({ version }: { version: string }) {
  const { client, toast } = useApp();
  const [config, setConfig] = useState<ConfigInfo | null>(null);
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [project, setProject] = useState<ProjectInfo | null>(null);
  const [picking, setPicking] = useState(false);
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [current, setCurrent] = useState<string | null>(null);
  const [settings, setSettings] = useState<Section | false>(false);
  const [reviewOpen, setReviewOpen] = useState(() => window.innerWidth > 1100);

  const loadConfig = useCallback(async (path?: string) => {
    try {
      const [c, a] = await Promise.all([client.config(path), client.agents()]);
      setConfig(c); setAgents(a);
    } catch (e) { toast(errMsg(e), true); }
  }, [client, toast]);

  const openProject = useCallback(async (path: string) => {
    const info = await client.projectInfo(path);
    setProject(info); setPicking(false);
    localStorage.setItem(LAST_PROJECT, info.path);
    const list = await client.sessions(info.path);
    setSessions(list);
    setCurrent(list[0]?.id ?? null);
    void loadConfig(info.path);
  }, [client, loadConfig]);

  useEffect(() => {
    void (async () => {
      await loadConfig();
      const last = localStorage.getItem(LAST_PROJECT);
      if (last) { try { await openProject(last); } catch { localStorage.removeItem(LAST_PROJECT); } }
    })();
  }, [loadConfig, openProject]);

  const refreshSessions = useCallback(async () => {
    if (!project) return;
    try { setSessions(await client.sessions(project.path)); } catch { /* transient */ }
  }, [client, project]);

  // Keep running/status dots fresh for sessions other than the one in view.
  useEffect(() => {
    if (!project) return;
    const t = setInterval(() => void refreshSessions(), 4000);
    return () => clearInterval(t);
  }, [project, refreshSessions]);

  const newSession = async () => {
    if (!project) return;
    try {
      const s = await client.createSession(project.path);
      setSessions((l) => [s, ...l]);
      setCurrent(s.id);
    } catch (e) { toast(errMsg(e), true); }
  };
  const exportSession = async (id: string) => {
    try {
      const bundle = await client.exportSession(id);
      const url = URL.createObjectURL(new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = `kodex-session-${id}.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast("Exported a redacted bundle. Inspect it before sharing.");
    } catch (e) { toast(errMsg(e), true); }
  };
  const deleteSession = async (id: string) => {
    try {
      await client.deleteSession(id);
      const rest = sessions.filter((s) => s.id !== id);
      setSessions(rest);
      if (current === id) setCurrent(rest[0]?.id ?? null);
      toast("Session deleted. Your files were not changed.");
    } catch (e) { toast(errMsg(e), true); }
  };
  const stopAll = async () => {
    try { const r = await client.cancelAll(); toast(r.cancelled.length ? `Stopped ${r.cancelled.length} running task(s)` : "Nothing was running"); void refreshSessions(); }
    catch (e) { toast(errMsg(e), true); }
  };

  // Global shortcuts (components/shortcuts.ts). Refs avoid re-binding the listener on every render.
  const actions = useRef<Record<string, () => void>>({});
  actions.current = {
    settings: () => setSettings("models"),
    shortcuts: () => setSettings("shortcuts"),
    "new-session": () => void newSession(),
    "prev-session": () => { const i = sessions.findIndex((s) => s.id === current); if (i > 0) setCurrent(sessions[i - 1].id); },
    "next-session": () => { const i = sessions.findIndex((s) => s.id === current); if (i >= 0 && i < sessions.length - 1) setCurrent(sessions[i + 1].id); },
    "toggle-review": () => setReviewOpen((v) => !v),
    "stop-all": () => void stopAll(),
  };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const action = matchShortcut(e);
      if (!action) return;
      e.preventDefault();
      actions.current[action]?.();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (!config) return null;
  const settingsSheet = settings && (
    <Settings config={config} initialSection={settings} agents={agents} version={version} projectPath={project?.path} onClose={() => setSettings(false)}
      onConfigChanged={() => void loadConfig(project?.path)} />
  );
  if (!project || picking || config.models.length === 0) {
    return (
      <>
        <Welcome config={config} onOpen={openProject} onConfigChanged={() => void loadConfig(project?.path)}
          onCancel={project && config.models.length ? () => setPicking(false) : undefined} />
        {settingsSheet}
      </>
    );
  }
  return (
    <div className={`shell ${current && reviewOpen ? "" : "no-review"}`}>
      <Rail project={project} sessions={sessions} current={current} onSelect={setCurrent} onNew={() => void newSession()}
        onSwitchProject={() => setPicking(true)} onSettings={() => setSettings("models")} onStopAll={() => void stopAll()}
        onExport={(id) => void exportSession(id)} onDelete={(id) => void deleteSession(id)}
        anyRunning={sessions.some((s) => s.running)} />
      {current ? (
        <Workspace key={current} sessionId={current} config={config} agents={agents} branch={project.git.branch}
          onSessionChanged={() => void refreshSessions()} reviewOpen={reviewOpen} onToggleReview={() => setReviewOpen((v) => !v)} />
      ) : (
        <main className="main"><div className="page-inner">
          <h1 style={{ fontSize: 28 }}>{project.name}</h1>
          <p className="lead">{project.repo.summary}</p>
          <div className="empty"><strong>No session open</strong>Start a session to ask Kodex to explain, plan or change code in this project.</div>
          <button className="btn primary" onClick={() => void newSession()}>New session</button>
        </div></main>
      )}
      {settingsSheet}
    </div>
  );
}
