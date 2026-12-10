/** Global keyboard shortcuts. One list drives both the key handler in App.tsx and Settings → Shortcuts. */

export type ShortcutAction = "settings" | "shortcuts" | "new-session" | "prev-session" | "next-session"
  | "toggle-review" | "stop-all";

export interface Shortcut {
  action: ShortcutAction;
  /** "Mod" is Ctrl, or ⌘ on macOS. */
  keys: string;
  label: string;
}

export const SHORTCUTS: Shortcut[] = [
  { action: "new-session", keys: "Alt+N", label: "New session" },
  { action: "prev-session", keys: "Alt+↑", label: "Previous session" },
  { action: "next-session", keys: "Alt+↓", label: "Next session" },
  { action: "toggle-review", keys: "Alt+R", label: "Show or hide the review pane" },
  { action: "settings", keys: "Mod+,", label: "Open settings" },
  { action: "shortcuts", keys: "Mod+/", label: "Show keyboard shortcuts" },
  { action: "stop-all", keys: "Mod+Shift+X", label: "Stop all running agents" },
];

/** Shortcuts handled by individual components, listed for reference. */
export const LOCAL_SHORTCUTS: { keys: string; label: string }[] = [
  { keys: "Enter", label: "Send the message (composer)" },
  { keys: "Shift+Enter", label: "New line (composer)" },
  { keys: "Escape", label: "Close settings, or deny the pending approval" },
];

export function isMac(): boolean {
  return typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
}

export function displayKeys(keys: string, mac = isMac()): string {
  return keys.replace("Mod", mac ? "⌘" : "Ctrl").replace("Alt", mac ? "⌥" : "Alt");
}

type KeyLike = Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">;

/** The action for a key event, or null. Plain typing is never captured: every shortcut needs a modifier. */
export function matchShortcut(e: KeyLike, mac = isMac()): ShortcutAction | null {
  const mod = mac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
    // Alt+letter yields a different character on some layouts (and on macOS), so match on the physical key.
    if (e.code === "KeyN" || key === "n") return "new-session";
    if (e.code === "KeyR" || key === "r") return "toggle-review";
    if (key === "ArrowUp") return "prev-session";
    if (key === "ArrowDown") return "next-session";
    return null;
  }
  if (mod && !e.altKey) {
    if (!e.shiftKey && key === ",") return "settings";
    if (!e.shiftKey && key === "/") return "shortcuts";
    if (e.shiftKey && (e.code === "KeyX" || key === "x")) return "stop-all";
  }
  return null;
}
