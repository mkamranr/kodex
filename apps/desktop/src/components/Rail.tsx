import { useEffect, useState } from "react";
import type { ProjectInfo, SessionRecord } from "../api/types";
import { Logo } from "./Logo";
import { relTime, STATUS_LABEL } from "./util";

interface Props {
  project: ProjectInfo;
  sessions: SessionRecord[];
  current: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onSwitchProject: () => void;
  onSettings: () => void;
  onStopAll: () => void;
  onExport: (id: string) => void;
  onDelete: (id: string) => void;
  anyRunning: boolean;
}

export function Rail({ project, sessions, current, onSelect, onNew, onSwitchProject, onSettings, onStopAll,
  onExport, onDelete, anyRunning }: Props) {
  // Two-step delete: the first click arms it, the second confirms. Reset when the selection changes.
  const [armed, setArmed] = useState<string | null>(null);
  useEffect(() => setArmed(null), [current]);
  return (
    <nav className="rail" aria-label="Projects and sessions">
      <div className="rail-head"><span className="wordmark"><Logo />Kodex</span></div>
      <button className="project-switch" onClick={onSwitchProject} title="Switch project">
        <span className="name">{project.name}</span>
        <span className="sub">{project.git.is_repo ? `${project.git.branch ?? "detached"}, ${project.git.dirty?.length ?? 0} uncommitted` : "Not a git repository"}</span>
      </button>
      <div className="rail-section">
        <span>Sessions</span>
        <button className="btn small" onClick={onNew}>New session</button>
      </div>
      <ul className="session-list">
        {sessions.length === 0 && <li className="hint" style={{ padding: "4px 12px" }}>No sessions in this project yet.</li>}
        {sessions.map((s) => (
          <li key={s.id}>
            <button aria-current={s.id === current} onClick={() => onSelect(s.id)}>
              <span className={`dot ${s.running ? "running" : s.status}`} aria-label={s.running ? "Running" : STATUS_LABEL[s.status] ?? s.status} />
              <span className="t">{s.title || "New session"}</span>
              <span className="m">{s.running ? "Running" : STATUS_LABEL[s.status] ?? s.status}, {relTime(s.updated_at)}</span>
            </button>
            {s.id === current && (
              <div className="session-actions">
                <button className="btn small ghost" onClick={() => onExport(s.id)}
                  title="Download a redacted diagnostic bundle (prompts and model output omitted)">Export</button>
                {armed === s.id ? (
                  <>
                    <button className="btn small danger" onClick={() => { setArmed(null); onDelete(s.id); }}
                      title="Deletes the session history only; your files are not touched">Confirm delete</button>
                    <button className="btn small ghost" onClick={() => setArmed(null)}>Keep</button>
                  </>
                ) : (
                  <button className="btn small ghost" onClick={() => setArmed(s.id)} disabled={s.running}
                    title={s.running ? "Stop the session before deleting it" : "Delete this session's history"}>Delete</button>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
      <div className="rail-foot">
        <button className="btn ghost" onClick={onSettings}>Settings</button>
        <button className="btn danger stop-all" onClick={onStopAll} disabled={!anyRunning}
          title="Cancel every running task and the commands it started">Stop all agents</button>
      </div>
    </nav>
  );
}
