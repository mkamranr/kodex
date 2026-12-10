import { useEffect, useState } from "react";
import { isTauri } from "../api/client";
import type { ConfigInfo, ProjectSummary } from "../api/types";
import { errMsg, useApp } from "./context";
import { Logo } from "./Logo";
import { ModelForm } from "./ModelForm";
import { relTime } from "./util";

interface Props {
  config: ConfigInfo;
  onOpen: (path: string) => Promise<void>;
  onConfigChanged: () => void;
  onCancel?: () => void;
}

export function Welcome({ config, onOpen, onConfigChanged, onCancel }: Props) {
  const { client, toast } = useApp();
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [path, setPath] = useState("");
  const [opening, setOpening] = useState<string | null>(null);
  useEffect(() => { client.projects().then(setProjects).catch(() => {}); }, [client]);

  const open = async (p: string) => {
    if (opening) return;
    setOpening(p);
    try { await onOpen(p); } catch (e) { toast(errMsg(e), true); } finally { setOpening(null); }
  };
  const browse = async () => {
    const { open: openDialog } = await import("@tauri-apps/plugin-dialog");
    const picked = await openDialog({ directory: true, multiple: false, title: "Open a repository" });
    if (typeof picked === "string") await open(picked);
  };
  const needsModel = config.models.length === 0;
  return (
    <div className="page">
      <div className="page-inner">
        <span className="wordmark"><Logo />Kodex</span>
        {needsModel ? (
          <>
            <h1>Connect the model Kodex will use</h1>
            <p className="lead">Kodex runs on models you host: vLLM, Ollama, LM Studio or any OpenAI-compatible server.
              Nothing leaves your network.</p>
            <ModelForm onAdded={onConfigChanged} />
          </>
        ) : (
          <>
            <h1>Open a repository</h1>
            <p className="lead">Kodex works inside one project folder at a time and cannot read or change anything outside it.</p>
            <div className="row">
              {isTauri() && <button className="btn primary" disabled={!!opening} onClick={() => void browse()}>Choose folder</button>}
              <label className="field">{isTauri() ? "Or enter a path" : "Project folder path"}
                <input className="input mono" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/home/me/src/my-service"
                  onKeyDown={(e) => { if (e.key === "Enter" && path.trim()) void open(path.trim()); }} />
              </label>
              <button className="btn" disabled={!path.trim() || !!opening} onClick={() => void open(path.trim())}>{opening ? "Opening…" : "Open"}</button>
              {onCancel && <button className="btn ghost" onClick={onCancel}>Cancel</button>}
            </div>
            {opening && <p className="hint" role="status">Opening {opening}. Large folders take a few seconds to scan.</p>}
            {projects.length > 0 && (
              <>
                <h2>Recent projects</h2>
                <ul className="recent">
                  {projects.map((p) => (
                    <li key={p.path}>
                      <button onClick={() => void open(p.path)} disabled={!p.exists || !!opening} title={p.exists ? p.path : "Folder no longer exists"}>
                        <span className="n">{p.name}</span>
                        <span className="p">{p.path}</span>
                        <span className="hint">{p.exists ? relTime(p.last_used) : "missing"}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}
