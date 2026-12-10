import { describe, expect, it } from "vitest";
import { displayKeys, matchShortcut } from "./shortcuts";

const ev = (key: string, mods: Partial<{ ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean; code: string }> = {}) =>
  ({ key, code: mods.code ?? "", ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...mods });

describe("matchShortcut", () => {
  it("maps modifier shortcuts on Windows/Linux", () => {
    expect(matchShortcut(ev(",", { ctrlKey: true }), false)).toBe("settings");
    expect(matchShortcut(ev("/", { ctrlKey: true }), false)).toBe("shortcuts");
    expect(matchShortcut(ev("X", { ctrlKey: true, shiftKey: true, code: "KeyX" }), false)).toBe("stop-all");
    expect(matchShortcut(ev("n", { altKey: true, code: "KeyN" }), false)).toBe("new-session");
    expect(matchShortcut(ev("ArrowDown", { altKey: true }), false)).toBe("next-session");
  });

  it("uses Cmd on macOS and the physical key for Alt shortcuts", () => {
    expect(matchShortcut(ev(",", { metaKey: true }), true)).toBe("settings");
    expect(matchShortcut(ev(",", { ctrlKey: true }), true)).toBeNull();
    expect(matchShortcut(ev("˜", { altKey: true, code: "KeyN" }), true)).toBe("new-session");
  });

  it("never captures plain typing", () => {
    for (const k of ["n", "r", ",", "/", "x", "Enter", "ArrowUp"]) expect(matchShortcut(ev(k), false)).toBeNull();
    expect(matchShortcut(ev("x", { shiftKey: true }), false)).toBeNull();
  });

  it("formats keys per platform", () => {
    expect(displayKeys("Mod+Shift+X", false)).toBe("Ctrl+Shift+X");
    expect(displayKeys("Mod+,", true)).toBe("⌘+,");
  });
});
