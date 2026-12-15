import { describe, expect, it } from "vitest";
import { attentionTitle, requestAttention, shouldAlert } from "./attention";

describe("approval attention", () => {
  it("badges the window title while questions are waiting", () => {
    expect(attentionTitle(0)).toBe("Kodex");
    expect(attentionTitle(2)).toBe("(2) Approval needed · Kodex");
  });

  it("alerts only for new questions while the window is not focused", () => {
    expect(shouldAlert(0, 1, false)).toBe(true);
    expect(shouldAlert(0, 1, true)).toBe(false);
    expect(shouldAlert(1, 1, false)).toBe(false);
    expect(shouldAlert(2, 1, false)).toBe(false);
  });

  it("does nothing outside the desktop shell", async () => {
    await expect(requestAttention()).resolves.toBeUndefined();
  });
});
