import { isTauri } from "../api/client";

const BASE_TITLE = "Kodex";

/** Window title for the number of questions waiting for the user. */
export function attentionTitle(pending: number): string {
  if (pending <= 0) return BASE_TITLE;
  return `(${pending}) Approval needed · ${BASE_TITLE}`;
}

/** Whether a change in pending approvals should flash the window: only for new questions while the user is away. */
export function shouldAlert(prev: number, next: number, focused: boolean): boolean {
  return next > prev && !focused;
}

/** Flash the taskbar entry (Windows) or bounce the dock icon (macOS). No-op outside the desktop shell. */
export async function requestAttention(): Promise<void> {
  if (!isTauri()) return;
  try {
    const { getCurrentWindow, UserAttentionType } = await import("@tauri-apps/api/window");
    await getCurrentWindow().requestUserAttention(UserAttentionType.Informational);
  } catch {
    // Not permitted or unsupported on this platform: the title still shows the question.
  }
}
