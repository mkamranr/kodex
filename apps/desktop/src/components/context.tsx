import { createContext, useCallback, useContext, useState, type ReactNode } from "react";
import type { KodexClient } from "../api/client";

interface Toast { id: number; text: string; error?: boolean }
interface Ctx { client: KodexClient; toast: (text: string, error?: boolean) => void }

const AppCtx = createContext<Ctx | null>(null);

export function AppProvider({ client, children }: { client: KodexClient; children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toast = useCallback((text: string, error = false) => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, text, error }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), error ? 7000 : 3500);
  }, []);
  return (
    <AppCtx.Provider value={{ client, toast }}>
      {children}
      <div className="toast-wrap" role="status" aria-live="polite">
        {toasts.map((t) => <div key={t.id} className={`toast ${t.error ? "error" : ""}`}>{t.text}</div>)}
      </div>
    </AppCtx.Provider>
  );
}

export function useApp(): Ctx {
  const c = useContext(AppCtx);
  if (!c) throw new Error("AppProvider missing");
  return c;
}

export function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}
