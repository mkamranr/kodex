import { useEffect, useRef, useState } from "react";
import type { ApprovalRequest } from "../api/types";
import { Markdown } from "./Markdown";

interface Props {
  requests: ApprovalRequest[];
  onDecide: (req: ApprovalRequest, choice: "approve" | "approve_session" | "deny", message?: string) => Promise<void>;
}

/** Docked above the composer whenever the agent needs a human decision. */
export function ApprovalDock({ requests, onDecide }: Props) {
  const req = requests[0];
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const allowRef = useRef<HTMLButtonElement>(null);
  useEffect(() => { setMsg(""); allowRef.current?.focus(); }, [req?.id]);
  if (!req) return null;
  const isPlan = req.kind === "plan";
  const isMerge = req.kind === "integration";
  const agent: string | undefined = req.details?.agent;
  const decide = async (choice: "approve" | "approve_session" | "deny") => {
    setBusy(true);
    try { await onDecide(req, choice, msg.trim() || undefined); } finally { setBusy(false); }
  };
  const preview: string | undefined = req.details?.preview;
  const command: string | undefined = req.details?.command;
  return (
    <section className="dock" role="alertdialog" aria-label="Approval needed"
      onKeyDown={(e) => { if (e.key === "Escape") void decide("deny"); }}>
      <div className="dock-head">
        {agent && (
          <span className="asker">
            {isMerge ? `${agent} has finished` : `${agent} asks`}
            {!isMerge && req.details?.isolated ? ", working in an isolated copy" : ""}
          </span>
        )}
        <strong>{isPlan ? "Review the plan before Kodex changes anything" : req.summary}</strong>
        {!isPlan && (
          <span className="why">
            {req.risk && <span className="risk">{req.risk}</span>} {req.reason}
            {req.details?.cwd && req.details.cwd !== "." ? ` (in ${req.details.cwd})` : ""}
          </span>
        )}
      </div>
      <div className="dock-body">
        {isPlan ? <Markdown text={req.details?.plan || "(the planner returned no text)"} />
          : preview ? <pre className="out">{colorDiff(preview)}</pre>
          : command ? <pre className="out">{command}</pre> : null}
      </div>
      <div className="dock-actions">
        <button ref={allowRef} className="btn signal" disabled={busy} onClick={() => decide("approve")}>
          {isPlan ? "Approve plan" : isMerge ? "Apply changes" : "Allow once"}
        </button>
        {!isPlan && (
          <button className="btn" disabled={busy} onClick={() => decide("approve_session")}
            title={isMerge ? "Apply this and later agents' changes without asking again in this session"
              : req.tool === "edit_file" || req.tool === "write_file" ? "Allow all file edits for this session"
              : "Allow this exact action for the rest of this session"}>
            {isMerge ? "Apply all agents' changes this session" : "Allow for this session"}
          </button>
        )}
        <input className="input" placeholder={isPlan ? "Optional: guidance or the reason for rejecting" : "Optional: tell Kodex why, or what to do instead"}
          value={msg} onChange={(e) => setMsg(e.target.value)} aria-label="Message to the agent"
          onKeyDown={(e) => { if (e.key === "Enter" && msg.trim()) void decide("deny"); }} />
        <button className="btn danger" disabled={busy} onClick={() => decide("deny")}>{isPlan ? "Reject plan" : isMerge ? "Don't apply" : "Deny"}</button>
        {requests.length > 1 && <span className="count">{requests.length - 1} more waiting</span>}
      </div>
    </section>
  );
}

function colorDiff(text: string) {
  return text.split("\n").map((l, i) => {
    const cls = l.startsWith("+++") || l.startsWith("---") ? "d-file" : l.startsWith("@@") ? "d-hunk"
      : l.startsWith("+") ? "d-add" : l.startsWith("-") ? "d-del" : undefined;
    return <span key={i} className={cls}>{l}{"\n"}</span>;
  });
}
