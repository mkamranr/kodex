import { useEffect, useMemo, useState } from "react";
import type { AgentInfo, AgentLimitsPatch, CapabilityReport, ConfigInfo, ConfigPatch, IndexInfo, LogsInfo, McpServerInfo, McpStatus, Profile, SkillsResponse } from "../api/types";
import { errMsg, useApp } from "./context";
import { ModelForm } from "./ModelForm";
import { LOCAL_SHORTCUTS, SHORTCUTS, displayKeys } from "./shortcuts";
import { PROFILE_LABEL } from "./util";

export type Section = "models" | "agents" | "skills" | "tools" | "index" | "security" | "logs" | "shortcuts" | "about";

export function Settings({ config, agents, onClose, onConfigChanged, version, projectPath, initialSection = "models" }: {
  config: ConfigInfo; agents: AgentInfo[]; onClose: () => void; onConfigChanged: () => void; version: string;
  projectPath?: string; initialSection?: Section;
}) {
  const [section, setSection] = useState<Section>(initialSection);
  useEffect(() => setSection(initialSection), [initialSection]);
  useEffect(() => {
    const k = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  }, [onClose]);
  const nav: [Section, string][] = [["models", "Models"], ["agents", "Agents"], ["skills", "Skills"], ["tools", "Tool servers"],
    ["index", "Code index"], ["security", "Security"], ["logs", "Logs"], ["shortcuts", "Shortcuts"], ["about", "About"]];
  return (
    <div className="overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="sheet" role="dialog" aria-label="Settings">
        <nav>
          {nav.map(([id, label]) => (
            <button key={id} aria-current={section === id} onClick={() => setSection(id)}>{label}</button>
          ))}
          <button onClick={onClose} style={{ marginTop: 16 }}>Close</button>
        </nav>
        <section>
          {section === "models" && <Models config={config} onConfigChanged={onConfigChanged} />}
          {section === "agents" && <Agents agents={agents} config={config} onConfigChanged={onConfigChanged} />}
          {section === "skills" && <Skills />}
          {section === "tools" && <ToolServers />}
          {section === "index" && <CodeIndex projectPath={projectPath} />}
          {section === "security" && <Security config={config} onConfigChanged={onConfigChanged} />}
          {section === "logs" && <Logs projectPath={projectPath} />}
          {section === "shortcuts" && <Shortcuts />}
          {section === "about" && <About version={version} />}
        </section>
      </div>
    </div>
  );
}

function Models({ config, onConfigChanged }: { config: ConfigInfo; onConfigChanged: () => void }) {
  const { client, toast } = useApp();
  const [reports, setReports] = useState<Record<string, CapabilityReport | "running">>({});
  const [adding, setAdding] = useState(false);
  const test = async (id: string) => {
    setReports((r) => ({ ...r, [id]: "running" }));
    try { const rep = await client.testModel(id); setReports((r) => ({ ...r, [id]: rep })); }
    catch (e) { toast(errMsg(e), true); setReports((r) => { const c = { ...r }; delete c[id]; return c; }); }
  };
  const makeDefault = async (id: string) => {
    try { await client.setDefaultModel(id); toast(`${id} is now the default model`); onConfigChanged(); }
    catch (e) { toast(errMsg(e), true); }
  };
  return (
    <>
      <h2>Models</h2>
      <table className="table">
        <thead><tr><th>Model</th><th>Server</th><th>Context</th><th>Tool calling</th><th>Thinking</th><th /></tr></thead>
        <tbody>
          {config.models.map((m) => {
            const rep = reports[m.id];
            return (
              <tr key={`${m.provider}/${m.id}`}>
                <td><strong>{m.id}</strong>{config.default_model === m.id && <span className="hint">, default</span>}
                  <div className="hint mono">{m.model_name}</div></td>
                <td className="mono">{m.base_url}</td>
                <td>{m.context_window.toLocaleString()}</td>
                <td>{m.capabilities.tools === false ? "text" : m.tool_call_mode}</td>
                <td>{m.thinking && m.thinking !== "default" ? m.thinking : "server default"}</td>
                <td style={{ textAlign: "right" }}>
                  <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
                    {config.default_model !== m.id && <button className="btn small" onClick={() => void makeDefault(m.id)}>Make default</button>}
                    <button className="btn small" disabled={rep === "running"} onClick={() => void test(m.id)}>
                      {rep === "running" ? "Testing…" : "Test"}</button>
                  </div>
                  {rep && rep !== "running" && (
                    <ul className="checks" style={{ textAlign: "left" }}>
                      {rep.checks.map((c) => (
                        <li key={c.name} className={c.ok ? "ok" : c.ok === false ? "bad" : ""}>
                          {c.ok ? "✓" : c.ok === false ? "✗" : "–"} {c.name.replace("_", " ")}: <span className="hint">{c.detail}</span>
                        </li>
                      ))}
                      <li className={rep.usable_for_agent ? "ok" : "bad"}>
                        {rep.usable_for_agent ? "Ready for agent tasks" : "Not ready: chat and tool calling must both work"}</li>
                    </ul>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <h2 style={{ marginTop: 32 }}>Connect another model</h2>
      {adding ? <ModelForm onAdded={() => { setAdding(false); onConfigChanged(); }} />
        : <button className="btn" onClick={() => setAdding(true)}>Add a model endpoint</button>}
    </>
  );
}

type LimitDraft = { max_steps: string; timeout_min: string; max_tokens: string };

function limitDraft(l?: AgentLimitsPatch): LimitDraft {
  return { max_steps: l?.max_steps ? String(l.max_steps) : "",
           timeout_min: l?.timeout_seconds ? String(Math.round(l.timeout_seconds / 60)) : "",
           max_tokens: l?.max_tokens ? String(l.max_tokens) : "" };
}

function Agents({ agents, config, onConfigChanged }: { agents: AgentInfo[]; config: ConfigInfo; onConfigChanged: () => void }) {
  const { client, toast } = useApp();
  const t = config.team;
  const initial = useMemo(() => ({
    enabled: t.enabled, isolation: t.isolation, maxTasks: String(t.max_tasks_per_delegation),
    routes: Object.fromEntries(agents.map((a) => [a.name, config.agent_routes[a.name] ?? ""])) as Record<string, string>,
    limits: Object.fromEntries(agents.map((a) => [a.name, limitDraft(t.agents?.[a.name])])) as Record<string, LimitDraft>,
  }), [agents, config, t]);
  const [draft, setDraft] = useState(initial);
  const [saving, setSaving] = useState(false);
  useEffect(() => setDraft(initial), [initial]);
  const dirty = JSON.stringify(draft) !== JSON.stringify(initial);
  const num = (s: string) => (s.trim() ? Number(s) : null);

  const save = async () => {
    const patch: ConfigPatch = {};
    const team: NonNullable<ConfigPatch["team"]> = {};
    if (draft.enabled !== initial.enabled) team.enabled = draft.enabled;
    if (draft.isolation !== initial.isolation) team.isolation = draft.isolation;
    if (draft.maxTasks !== initial.maxTasks) team.max_tasks_per_delegation = Number(draft.maxTasks);
    const routes: Record<string, string | null> = {};
    const limits: Record<string, AgentLimitsPatch | null> = {};
    for (const a of agents) {
      if (draft.routes[a.name] !== initial.routes[a.name]) routes[a.name] = draft.routes[a.name] || null;
      const d = draft.limits[a.name], i = initial.limits[a.name];
      if (JSON.stringify(d) !== JSON.stringify(i)) {
        const tm = num(d.timeout_min);
        const l: AgentLimitsPatch = { max_steps: num(d.max_steps), timeout_seconds: tm === null ? null : tm * 60,
                                      max_tokens: num(d.max_tokens) };
        limits[a.name] = Object.values(l).some((v) => v !== null) ? l : null;
      }
    }
    if (Object.keys(limits).length) team.agents = limits;
    if (Object.keys(team).length) patch.team = team;
    if (Object.keys(routes).length) patch.agent_routes = routes;
    setSaving(true);
    try { await client.patchConfig(patch); toast("Agent settings saved"); onConfigChanged(); }
    catch (e) { toast(errMsg(e), true); } finally { setSaving(false); }
  };

  const setLimit = (role: string, k: keyof LimitDraft, v: string) =>
    setDraft((d) => ({ ...d, limits: { ...d.limits, [role]: { ...d.limits[role], [k]: v.replace(/[^0-9]/g, "") } } }));
  return (
    <>
      <h2>Agents</h2>
      <p className="hint">Each role is the same runtime with its own instructions, tools and budget. With “Use a team of
        agents” on, the lead hands parts of a task to these specialists. Changes are saved to your user configuration
        and apply to new tasks.</p>
      <dl className="kv" style={{ margin: "16px 0 20px" }}>
        <dt>Team mode for new tasks</dt>
        <dd><label><input type="checkbox" checked={draft.enabled}
          onChange={(e) => setDraft((d) => ({ ...d, enabled: e.target.checked }))} /> On by default (each task can still turn it off)</label></dd>
        <dt>Agents working at once</dt><dd>{config.execution.max_parallel_agents}</dd>
        <dt>Writers work in</dt>
        <dd><select className="select" aria-label="Writers work in" value={draft.isolation}
          onChange={(e) => setDraft((d) => ({ ...d, isolation: e.target.value as "worktree" | "shared" }))}>
          <option value="worktree">Isolated git copies, merged when they finish</option>
          <option value="shared">Your workspace, one at a time</option>
        </select></dd>
        <dt>Tasks per delegation</dt>
        <dd><input className="input small" aria-label="Tasks per delegation" inputMode="numeric" value={draft.maxTasks}
          onChange={(e) => setDraft((d) => ({ ...d, maxTasks: e.target.value.replace(/[^0-9]/g, "") }))} /> (1 to 32)</dd>
      </dl>
      <table className="table">
        <thead><tr><th>Role</th><th>Model</th><th>Steps</th><th>Minutes</th><th>Tokens</th></tr></thead>
        <tbody>
          {agents.map((a) => {
            const d = draft.limits[a.name] ?? limitDraft();
            return (
              <tr key={a.name}>
                <td><strong>{a.title}</strong><div className="hint">{a.description}</div></td>
                <td><select className="select" aria-label={`Model for ${a.title}`} value={draft.routes[a.name] ?? ""}
                  onChange={(e) => setDraft((dr) => ({ ...dr, routes: { ...dr.routes, [a.name]: e.target.value } }))}>
                  <option value="">Default ({config.default_model ?? "none"})</option>
                  {config.models.map((m) => <option key={`${m.provider}/${m.id}`} value={m.id}>{m.id}</option>)}
                </select></td>
                <td><input className="input small" aria-label={`Step limit for ${a.title}`} placeholder={String(a.limits.max_steps)}
                  value={d.max_steps} onChange={(e) => setLimit(a.name, "max_steps", e.target.value)} /></td>
                <td>{a.delegable ? <input className="input small" aria-label={`Time limit for ${a.title}`}
                  placeholder={String(Math.round(a.limits.timeout_seconds / 60))} value={d.timeout_min}
                  onChange={(e) => setLimit(a.name, "timeout_min", e.target.value)} /> : <span className="hint">n/a</span>}</td>
                <td><input className="input small" aria-label={`Token budget for ${a.title}`} placeholder={a.limits.max_tokens ? String(a.limits.max_tokens) : "none"}
                  value={d.max_tokens} onChange={(e) => setLimit(a.name, "max_tokens", e.target.value)} /></td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="hint">Empty fields use the defaults shown. Token budgets are only enforced when the model server reports usage.</p>
      <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
        <button className="btn primary" disabled={!dirty || saving} onClick={() => void save()}>{saving ? "Saving…" : "Save"}</button>
        <button className="btn" disabled={!dirty || saving} onClick={() => setDraft(initial)}>Discard changes</button>
      </div>
    </>
  );
}

function Skills() {
  const { client } = useApp();
  const [data, setData] = useState<SkillsResponse | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { client.skills().then(setData).catch((e) => setErr(errMsg(e))); }, [client]);
  const STATUS: Record<string, string> = { auto: "Automatic", always: "Always on", disabled: "Disabled", on_request: "On request" };
  return (
    <>
      <h2>Skills</h2>
      <p className="hint">Skills are reusable instructions added to the agent's prompt when they match the repository
        or the task. They are guidance only: they cannot grant permissions, enable tools or change approvals.</p>
      {err && <div className="error-text">{err}</div>}
      {data && (
        <table className="table">
          <thead><tr><th>Skill</th><th>Source</th><th>Status</th><th>Selected when</th></tr></thead>
          <tbody>
            {data.skills.map((s) => (
              <tr key={s.name}>
                <td><strong>{s.name}</strong><div className="hint">{s.description}</div></td>
                <td>{s.source}</td>
                <td>{STATUS[s.status] ?? s.status}</td>
                <td className="mono">{[...new Set([...s.languages, ...s.manifests, ...s.keywords])].slice(0, 6).join(", ") || "on request"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {data?.errors.map((e) => <div key={e.path} className="error-text">{e.path}: {e.message}</div>)}
      <p className="hint" style={{ marginTop: 24 }}>Add your own in ~/.kodex/skills/&lt;name&gt;/SKILL.md, or per repository
        in .kodex/skills. Turn skills on or off with <span className="mono">skills.enabled</span> and{" "}
        <span className="mono">skills.disabled</span> in ~/.kodex/config.yaml. Repository skills appear in a session's
        timeline when used.</p>
    </>
  );
}

function ToolServers() {
  const { client, toast } = useApp();
  const [servers, setServers] = useState<McpServerInfo[] | null>(null);
  const [tests, setTests] = useState<Record<string, McpStatus | "running">>({});
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { client.mcpServers().then((r) => setServers(r.servers)).catch((e) => setErr(errMsg(e))); }, [client]);
  const test = async (id: string) => {
    setTests((t) => ({ ...t, [id]: "running" }));
    try { const st = await client.testMcpServer(id); setTests((t) => ({ ...t, [id]: st })); }
    catch (e) { toast(errMsg(e), true); setTests((t) => { const c = { ...t }; delete c[id]; return c; }); }
  };
  return (
    <>
      <h2>Tool servers (MCP)</h2>
      <p className="hint">MCP servers add tools to the agent. Every call is checked by your permission profile: tools are
        off in Read only, and ask for approval otherwise, unless a server is trusted with{" "}
        <span className="mono">trust: auto_read</span> and the tool says it only reads.</p>
      {err && <div className="error-text">{err}</div>}
      {servers && servers.length === 0 && <p>No tool servers configured.</p>}
      {servers && servers.length > 0 && (
        <table className="table">
          <thead><tr><th>Server</th><th>Runs</th><th>Approval</th><th /></tr></thead>
          <tbody>
            {servers.map((s) => {
              const st = tests[s.id];
              return (
                <tr key={s.id}>
                  <td><strong>{s.id}</strong>{!s.enabled && <span className="hint">, disabled</span>}</td>
                  <td className="mono">{s.url ?? [s.command, ...s.args].join(" ")}</td>
                  <td>{s.trust === "auto_read" ? "Read-only tools run without asking in Auto" : "Always asks"}</td>
                  <td style={{ textAlign: "right" }}>
                    <button className="btn small" disabled={st === "running"} onClick={() => void test(s.id)}>
                      {st === "running" ? "Testing…" : "Test"}</button>
                    {st && st !== "running" && (
                      <ul className="checks" style={{ textAlign: "left" }}>
                        {st.error ? <li className="bad">✗ {st.error}</li> : <>
                          <li className="ok">✓ {st.server_info.name ?? s.id} {st.server_info.version ?? ""}: {st.tools.length} tool(s)</li>
                          {st.tools.map((t) => (
                            <li key={t.name}><span className="mono">{t.tool}</span>{" "}
                              <span className="hint">{t.read_only ? "read-only" : "may change things"}</span></li>
                          ))}
                        </>}
                      </ul>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      <p className="hint" style={{ marginTop: 24 }}>Configure servers under <span className="mono">mcp_servers</span> in
        ~/.kodex/config.yaml. A repository cannot add tool servers.</p>
    </>
  );
}

function CodeIndex({ projectPath }: { projectPath?: string }) {
  const { client, toast } = useApp();
  const [info, setInfo] = useState<IndexInfo | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    if (projectPath) client.indexInfo(projectPath).then(setInfo).catch((e) => setErr(errMsg(e)));
  }, [client, projectPath]);
  const rebuild = async (full: boolean) => {
    if (!projectPath) return;
    setBusy(true);
    try {
      const r = await client.rebuildIndex(projectPath, full, !!info?.embeddings?.enabled);
      setInfo(r);
      if (r.result) toast(`Indexed ${r.result.updated} file(s) in ${r.result.seconds}s` +
        (r.result.embeddings ? `; embedded ${r.result.embeddings.updated} for semantic search` : ""));
    } catch (e) { toast(errMsg(e), true); } finally { setBusy(false); }
  };
  if (!projectPath) return <><h2>Code index</h2><p>Open a project to see its index.</p></>;
  const ix = info?.index;
  return (
    <>
      <h2>Code index</h2>
      <p className="hint">Kodex keeps a local index of the classes, functions and methods in this project so the agent can
        jump to definitions and usages. It updates itself as files change and never leaves this machine.</p>
      {err && <div className="error-text">{err}</div>}
      {info && (ix ? (
        <dl className="kv" style={{ margin: "16px 0" }}>
          <dt>Indexed</dt><dd>{ix.files.toLocaleString()} files, {ix.symbols.toLocaleString()} symbols</dd>
          <dt>Last updated</dt><dd>{ix.updated_at ? new Date(ix.updated_at * 1000).toLocaleString() : "never"}</dd>
          <dt>Languages</dt><dd>{ix.languages.map((l) => `${l.language} (${l.files})`).join(", ") || "none"}</dd>
          <dt>Stored at</dt><dd className="mono">{ix.path}</dd>
        </dl>
      ) : <p>Not built yet. The agent builds it the first time it needs it, or build it now.</p>)}
      <div style={{ display: "flex", gap: 8 }}>
        <button className="btn" disabled={busy} onClick={() => void rebuild(false)}>{busy ? "Indexing…" : ix ? "Update now" : "Build now"}</button>
        {ix && <button className="btn" disabled={busy} onClick={() => void rebuild(true)}>Rebuild from scratch</button>}
      </div>
      <h2 style={{ marginTop: 32 }}>Semantic search</h2>
      {info?.embeddings && (info.embeddings.enabled ? (
        <dl className="kv" style={{ margin: "16px 0" }}>
          <dt>Embedding model</dt><dd className="mono">{info.embeddings.model} via {info.embeddings.provider}</dd>
          <dt>Embedded</dt><dd>{info.embeddings.stats ? `${info.embeddings.stats.files.toLocaleString()} files, ${info.embeddings.stats.chunks.toLocaleString()} chunks` : "Not yet. Update now, or the agent embeds on first use."}</dd>
        </dl>
      ) : <p className="hint">Off. The agent finds code with exact-text search and the symbol index. To also search by
        meaning, point <span className="mono">context.embeddings</span> in ~/.kodex/config.yaml at a local embeddings endpoint.
        Only vectors are stored, never your code.</p>)}
      <h2 style={{ marginTop: 32 }}>Language servers</h2>
      {info && info.lsp_servers.length === 0 && <p className="hint">None configured. Without one, usages come from a
        whole-word search. Add <span className="mono">lsp_servers</span> to ~/.kodex/config.yaml for exact references.</p>}
      {info && info.lsp_servers.length > 0 && (
        <table className="table">
          <thead><tr><th>Server</th><th>Languages</th><th>Command</th><th>State</th></tr></thead>
          <tbody>
            {info.lsp_servers.map((s) => (
              <tr key={s.id}>
                <td><strong>{s.id}</strong></td><td>{s.languages.join(", ")}</td><td className="mono">{s.command}</td>
                <td>{s.error ? <span className="error-text">{s.error}</span> : s.running ? "Running" : "Starts when needed"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}

const PROFILE_RANK: Record<Profile, number> = { "read-only": 0, ask: 1, auto: 2 };
const lines = (s: string) => s.split("\n").map((l) => l.trim()).filter(Boolean);

function Security({ config, onConfigChanged }: { config: ConfigInfo; onConfigChanged: () => void }) {
  const { client, toast } = useApp();
  const ex = config.execution;
  const admin = config.admin_policy;
  const cap = admin?.policy?.max_permission_profile as Profile | undefined;
  const trustedLocked = admin?.policy?.allow_trusted_commands === false;
  const initial = useMemo(() => ({
    profile: config.permission_profile, plan: !!ex.plan_approval,
    trusted: (ex.trusted_commands ?? []).join("\n"), denied: (ex.denied_commands ?? []).join("\n"),
  }), [config, ex]);
  const [draft, setDraft] = useState(initial);
  const [saving, setSaving] = useState(false);
  useEffect(() => setDraft(initial), [initial]);
  const dirty = JSON.stringify(draft) !== JSON.stringify(initial);

  const save = async () => {
    const patch: ConfigPatch = {};
    if (draft.profile !== initial.profile) patch.permission_profile = draft.profile;
    if (draft.plan !== initial.plan) patch.plan_approval = draft.plan;
    if (draft.trusted !== initial.trusted) patch.trusted_commands = lines(draft.trusted);
    if (draft.denied !== initial.denied) {
      // The effective list includes the administrator's additions; only the user's own entries are saved.
      const inherited = new Set<string>(admin?.policy?.denied_commands ?? []);
      patch.denied_commands = lines(draft.denied).filter((c) => !inherited.has(c));
    }
    setSaving(true);
    try { await client.patchConfig(patch); toast("Security settings saved"); onConfigChanged(); }
    catch (e) { toast(errMsg(e), true); } finally { setSaving(false); }
  };

  return (
    <>
      <h2>Security</h2>
      {admin && (
        <div className="notice" role="note" style={{ marginBottom: 16 }}>
          <strong>Managed by your organization.</strong> An administrator policy ({admin.path}) applies on this computer
          and can only make settings stricter.
          {admin.notes.length > 0 && <ul>{admin.notes.map((n) => <li key={n}>{n}</li>)}</ul>}
        </div>
      )}
      <dl className="kv">
        <dt>Default permissions</dt>
        <dd><select className="select" aria-label="Default permissions" value={draft.profile}
          onChange={(e) => setDraft((d) => ({ ...d, profile: e.target.value as Profile }))}>
          {(["read-only", "ask", "auto"] as Profile[]).map((p) => (
            <option key={p} value={p} disabled={!!cap && PROFILE_RANK[p] > PROFILE_RANK[cap]}>
              {PROFILE_LABEL[p]}{cap && PROFILE_RANK[p] > PROFILE_RANK[cap] ? " (not allowed by policy)" : ""}</option>
          ))}
        </select></dd>
        <dt>Approve plans first</dt>
        <dd><label><input type="checkbox" checked={draft.plan} onChange={(e) => setDraft((d) => ({ ...d, plan: e.target.checked }))} />
          {" "}Ask me to approve the agent's plan before it changes anything</label></dd>
        <dt>Commands allowed without asking</dt>
        <dd><textarea className="input mono" aria-label="Commands allowed without asking" rows={4} disabled={trustedLocked}
          placeholder={trustedLocked ? "Not allowed by policy" : "One command prefix per line, e.g. npm test"}
          value={draft.trusted} onChange={(e) => setDraft((d) => ({ ...d, trusted: e.target.value }))} /></dd>
        <dt>Commands always blocked</dt>
        <dd><textarea className="input mono" aria-label="Commands always blocked" rows={4}
          placeholder="One command prefix per line (added to the built-in list)"
          value={draft.denied} onChange={(e) => setDraft((d) => ({ ...d, denied: e.target.value }))} /></dd>
        <dt>Command timeout</dt><dd>{ex.shell_timeout_seconds}s</dd>
        <dt>Step limit per task</dt><dd>{ex.max_steps}</dd>
        <dt>Running as administrator</dt><dd>{ex.allow_root ? "Allowed by configuration" : "Shell commands are disabled"}</dd>
        <dt>Where commands run</dt><dd>{ex.sandbox === "container"
          ? `In a container (${ex.container?.image}, network ${ex.container?.network === "none" ? "off" : "on"}), with the project mounted`
          : "On this computer, with your permissions"}</dd>
        <dt>Web pages (fetch_url)</dt><dd>{config.privacy.external_network === "ask"
          ? `Asks before every request${(config.privacy.allowed_hosts ?? []).length ? `; only ${config.privacy.allowed_hosts.join(", ")}` : ""}`
          : "Off"}</dd>
        <dt>Telemetry</dt><dd>Off. Kodex only connects to the model servers listed under Models{config.privacy.external_network === "ask" ? ", and to web pages you approve" : ""}.</dd>
      </dl>
      <div style={{ display: "flex", gap: 8, marginTop: 16 }}>
        <button className="btn primary" disabled={!dirty || saving} onClick={() => void save()}>{saving ? "Saving…" : "Save"}</button>
        <button className="btn" disabled={!dirty || saving} onClick={() => setDraft(initial)}>Discard changes</button>
      </div>
      <p className="hint" style={{ marginTop: 24 }}>Saved to your user configuration (~/.kodex/config.yaml) and used by new
        sessions. A repository can make these settings stricter but never looser. You can change the permission profile
        of a single session from its top bar.</p>
    </>
  );
}

function Logs({ projectPath }: { projectPath?: string }) {
  const { client } = useApp();
  const [data, setData] = useState<LogsInfo | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    setBusy(true);
    try { setData(await client.logs(projectPath)); setErr(null); } catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };
  useEffect(() => { void load(); }, [client, projectPath]); // eslint-disable-line react-hooks/exhaustive-deps
  const LEVEL: Record<string, string> = { error: "Error", warning: "Warning", denied: "Blocked" };
  return (
    <>
      <h2>Logs</h2>
      <p className="hint">Health checks for this installation and the most recent warnings, errors and blocked actions
        {projectPath ? " in this project" : ""}. Everything here is read from this computer.</p>
      <button className="btn small" disabled={busy} onClick={() => void load()}>{busy ? "Checking…" : "Refresh"}</button>
      {err && <div className="error-text">{err}</div>}
      {data && (
        <>
          <ul className="checks" style={{ margin: "16px 0" }}>
            {data.checks.map((c) => (
              <li key={c.name} className={c.ok ? "ok" : c.ok === false ? "bad" : ""}>
                {c.ok ? "✓" : c.ok === false ? "✗" : "!"} {c.name}: <span className="hint">{c.detail}</span></li>
            ))}
          </ul>
          <h2 style={{ marginTop: 24 }}>Recent events</h2>
          {data.events.length === 0 ? <p>No warnings or errors recorded.</p> : (
            <table className="table">
              <thead><tr><th>When</th><th>Level</th><th>Message</th><th>Session</th></tr></thead>
              <tbody>
                {data.events.map((e) => (
                  <tr key={e.id}>
                    <td className="hint">{new Date(e.ts * 1000).toLocaleString()}</td>
                    <td className={e.level === "warning" ? "" : "error-text"}>{LEVEL[e.level]}</td>
                    <td>{e.message}{e.agent && e.agent !== "orchestrator" ? <span className="hint"> ({e.agent})</span> : null}</td>
                    <td className="hint">{e.session_title || e.session_id.slice(0, 8)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
      <p className="hint" style={{ marginTop: 24 }}>For a support bundle, run <span className="mono">kodex diagnostics export -o kodex-diag.zip</span>:
        secrets are redacted and prompts are left out unless you ask for them.</p>
    </>
  );
}

function Shortcuts() {
  return (
    <>
      <h2>Keyboard shortcuts</h2>
      <table className="table">
        <tbody>
          {SHORTCUTS.map((s) => <tr key={s.action}><td className="mono" style={{ width: 160 }}>{displayKeys(s.keys)}</td><td>{s.label}</td></tr>)}
          {LOCAL_SHORTCUTS.map((s) => <tr key={s.keys}><td className="mono">{s.keys}</td><td>{s.label}</td></tr>)}
        </tbody>
      </table>
    </>
  );
}

function About({ version }: { version: string }) {
  const { client } = useApp();
  return (
    <>
      <h2>About Kodex</h2>
      <dl className="kv">
        <dt>Version</dt><dd>{version}</dd>
        <dt>Runtime</dt><dd className="mono">{client.conn.baseUrl}{client.conn.native ? " (started by the desktop app)" : ""}</dd>
        <dt>Local data</dt><dd>Sessions, history and file snapshots are stored on this computer only.</dd>
      </dl>
    </>
  );
}
