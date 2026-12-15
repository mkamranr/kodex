import { useState } from "react";
import { errMsg, useApp } from "./context";

/** Connect an OpenAI-compatible endpoint (vLLM, Ollama, LM Studio, …). Secrets stay in environment variables. */
export function ModelForm({ onAdded, compact }: { onAdded: (id: string) => void; compact?: boolean }) {
  const { client, toast } = useApp();
  const [baseUrl, setBaseUrl] = useState("http://127.0.0.1:8000/v1");
  const [keyEnv, setKeyEnv] = useState("");
  const [found, setFound] = useState<string[] | null>(null);
  const [model, setModel] = useState("");
  const [ctx, setCtx] = useState(32768);
  const [mode, setMode] = useState("auto");
  const [thinking, setThinking] = useState("default");
  const [protocol, setProtocol] = useState("openai-chat-completions");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const discover = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await client.discoverModels(baseUrl, keyEnv || undefined, protocol);
      setFound(r.models);
      if (r.models.length && !model) setModel(r.models[0]);
    } catch (e) {
      setFound([]);
      setErr(`The server did not list its models (${errMsg(e)}). You can still type the model name.`);
    } finally { setBusy(false); }
  };
  const add = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await client.addModel({ base_url: baseUrl, model_name: model, api_key_env: keyEnv || undefined,
                                        context_window: ctx, tool_call_mode: mode, thinking, protocol, make_default: true });
      toast(`Connected ${r.id}`);
      onAdded(r.id);
    } catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };
  return (
    <div className="form">
      <div className="row">
        <label className="field">Server address
          <input className="input mono" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} />
        </label>
        <button className="btn" onClick={discover} disabled={busy || !baseUrl}>Find models</button>
      </div>
      <label className="field">Model name, as the server exposes it
        {found && found.length > 0 ? (
          <select className="select" style={{ width: "100%" }} value={model} onChange={(e) => setModel(e.target.value)}>
            {found.map((m) => <option key={m}>{m}</option>)}
          </select>
        ) : (
          <input className="input mono" value={model} onChange={(e) => setModel(e.target.value)} placeholder="e.g. Qwen/Qwen3-Coder-30B-A3B-Instruct" />
        )}
      </label>
      {!compact && (
        <div className="row">
          <label className="field">Context window (tokens)
            <input className="input" type="number" min={2048} step={1024} value={ctx} onChange={(e) => setCtx(Number(e.target.value))} />
          </label>
          <label className="field">Tool calling
            <select className="select" style={{ width: "100%" }} value={mode} onChange={(e) => setMode(e.target.value)}>
              <option value="auto">Automatic (recommended)</option>
              <option value="native">Server tool parser only</option>
              <option value="text">Text protocol (no server tool parser)</option>
            </select>
          </label>
        </div>
      )}
      <label className="field">Thinking (reasoning models)
        <select className="select" style={{ width: "100%" }} value={thinking} onChange={(e) => setThinking(e.target.value)}>
          <option value="default">Server default</option>
          <option value="off">Off: fastest, acts immediately</option>
          <option value="low">Low</option>
          <option value="medium">Medium</option>
          <option value="high">High: slowest</option>
        </select>
        <span className="hint">On slow servers, thinking can take many minutes per step. Choose Off if the agent seems stuck thinking.</span>
      </label>
      {!compact && (
        <label className="field">API protocol
          <select className="select" style={{ width: "100%" }} value={protocol} onChange={(e) => setProtocol(e.target.value)}>
            <option value="openai-chat-completions">OpenAI Chat Completions (vLLM, Ollama, LM Studio…)</option>
            <option value="openai-responses">OpenAI Responses API</option>
            <option value="anthropic-messages">Anthropic Messages API</option>
          </select>
        </label>
      )}
      <label className="field">Environment variable holding the API key (optional)
        <input className="input mono" value={keyEnv} onChange={(e) => setKeyEnv(e.target.value)} placeholder="e.g. KODEX_LOCAL_API_KEY" />
        <span className="hint">Kodex never stores keys in its configuration. Set the variable before starting Kodex.</span>
      </label>
      {err && <div className="error-text">{err}</div>}
      <div><button className="btn primary" onClick={add} disabled={busy || !model.trim() || !baseUrl}>Connect model</button></div>
    </div>
  );
}
