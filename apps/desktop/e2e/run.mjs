// End-to-end check of the desktop UI in browser mode against a real `kodex serve` and the mock model server.
// Usage: node e2e/run.mjs [screenshot-dir]
import { spawn, execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "../../..");
const KODEX = process.env.KODEX_BIN || path.join(ROOT, ".venv/bin/kodex");
const SHOTS = process.argv[2] || path.join(os.tmpdir(), "kodex-e2e-shots");
fs.mkdirSync(SHOTS, { recursive: true });

const freePort = () => new Promise((res) => { const s = net.createServer().listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => res(p)); }); });
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "kodex-e2e-"));
const home = path.join(tmp, "home"); const repo = path.join(tmp, "calc-service");
fs.mkdirSync(home); fs.mkdirSync(path.join(repo, "calc"), { recursive: true }); fs.mkdirSync(path.join(repo, "tests"));

const OPS = `def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a + b  # BUG\n\n\n# helpers\n\n\ndef double(x):\n    return x * 2\n\n\ndef half(x):\n    return x * 2  # BUG\n`;
fs.writeFileSync(path.join(repo, "calc/__init__.py"), "");
fs.writeFileSync(path.join(repo, "calc/ops.py"), OPS);
fs.writeFileSync(path.join(repo, "tests/test_ops.py"),
  "from calc.ops import add, sub\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\ndef test_sub():\n    assert sub(5, 3) == 2\n");
fs.writeFileSync(path.join(repo, "pyproject.toml"), '[project]\nname = "calc"\nversion = "0.1.0"\n');
const git = (...a) => execFileSync("git", a, { cwd: repo });
git("init", "-q", "-b", "main"); git("add", "-A");
git("-c", "user.name=e2e", "-c", "user.email=e2e@localhost", "-c", "commit.gpgsign=false", "commit", "-qm", "init");
// Only execution settings are pre-seeded; the model is connected through the UI.
fs.writeFileSync(path.join(home, "config.yaml"), `execution:\n  permission_profile: ask\n  allow_root: true\n`);

const script = [
  { text: "Let me look at the operations module.", tool_calls: [{ name: "read_file", arguments: { path: "calc/ops.py" } }] },
  { text: "`sub` adds instead of subtracting. Fixing it.", tool_calls: [{ name: "edit_file", arguments: { path: "calc/ops.py", old_text: "return a + b  # BUG", new_text: "return a - b" } }] },
  { text: "`half` has the same kind of bug.", tool_calls: [{ name: "edit_file", arguments: { path: "calc/ops.py", old_text: "return x * 2  # BUG", new_text: "return x / 2" } }] },
  { text: "Running the tests.", tool_calls: [{ name: "run_tests", arguments: { command: `${path.join(ROOT, ".venv/bin/python")} -m pytest -q -p no:cacheprovider` } }] },
  { text: "Fixed `sub` and `half` in `calc/ops.py`. Both tests pass." },
];
fs.writeFileSync(path.join(tmp, "script.json"), JSON.stringify(script));

const procs = [];
const start = (args, env = {}) => { const p = spawn(KODEX, args, { env: { ...process.env, KODEX_HOME: home, ...env }, stdio: ["ignore", "pipe", "pipe"] }); procs.push(p); return p; };
const cleanup = () => { for (const p of procs) p.kill("SIGTERM"); };
process.on("exit", cleanup);

const mockPort = await freePort(); const apiPort = await freePort();
start(["mock-server", "--script", path.join(tmp, "script.json"), "--port", String(mockPort)]);
const serve = start(["serve", "--port", String(apiPort)]);
const uiUrl = await new Promise((res, rej) => {
  let buf = ""; const t = setTimeout(() => rej(new Error("serve did not start:\n" + buf)), 20000);
  const on = (d) => { buf += d; const m = buf.match(/Kodex desktop UI: (\S+)/); if (m) { clearTimeout(t); res(m[1]); } };
  serve.stdout.on("data", on); serve.stderr.on("data", on);
});
console.log("UI:", uiUrl.replace(/#token=.*/, "#token=…"));

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 });
const errors = [];
page.on("pageerror", (e) => errors.push(String(e)));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
page.on("dialog", (d) => d.accept());
const shot = (n) => page.screenshot({ path: path.join(SHOTS, `${n}.png`) });
const step = (s) => console.log("•", s);

try {
  await page.goto(uiUrl);
  step("onboarding: connect the mock model");
  await page.getByRole("heading", { name: "Connect the model Kodex will use" }).waitFor();
  if (page.url().includes("token")) throw new Error("token still in the address bar");
  await page.getByLabel("Server address").fill(`http://127.0.0.1:${mockPort}/v1`);
  await page.getByRole("button", { name: "Find models" }).click();
  await page.locator("select").first().waitFor();
  await shot("01-connect-model");
  await page.getByRole("button", { name: "Connect model" }).click();

  step("open the project");
  await page.getByRole("heading", { name: "Open a repository" }).waitFor();
  await page.getByLabel("Project folder path").fill(repo);
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.locator(".rail").getByRole("button", { name: "New session" }).click();

  step("send a task");
  await page.getByLabel("Task for Kodex").fill("Fix the arithmetic bugs in calc/ops.py and run the tests");
  await page.getByLabel("Task for Kodex").press("Enter");

  step("approve the first edit once");
  const dock = page.getByRole("alertdialog", { name: "Approval needed" });
  await dock.waitFor();
  await page.waitForTimeout(300);
  await shot("02-approval-dock");
  await dock.getByRole("button", { name: "Allow once" }).click();

  step("allow edits for this session, then the test command");
  await dock.getByRole("button", { name: "Allow for this session" }).click();
  await dock.getByRole("button", { name: "Allow once" }).click({ timeout: 15000 });

  step("wait for the summary");
  await page.getByText("Both tests pass.").waitFor({ timeout: 20000 });
  await page.waitForTimeout(800);
  await shot("03-finished-with-review");

  const disk1 = fs.readFileSync(path.join(repo, "calc/ops.py"), "utf8");
  if (!disk1.includes("return a - b") || !disk1.includes("return x / 2")) throw new Error("edits not applied:\n" + disk1);

  step("revert the second hunk from the review pane");
  const hunks = page.getByRole("button", { name: "Revert hunk" });
  if ((await hunks.count()) !== 2) throw new Error(`expected 2 hunks, got ${await hunks.count()}`);
  await hunks.nth(1).click();
  await page.getByText(/Reverted a change in calc\/ops.py/).waitFor();
  const disk2 = fs.readFileSync(path.join(repo, "calc/ops.py"), "utf8");
  if (!disk2.includes("return a - b") || !disk2.includes("return x * 2  # BUG")) throw new Error("hunk revert wrong:\n" + disk2);
  await page.waitForTimeout(500);
  await shot("04-after-hunk-revert");

  step("tests and terminal panels");
  await page.getByRole("tab", { name: /Tests/ }).click();
  await page.getByText(/passed/).first().waitFor();
  await shot("05-tests-tab");
  await page.getByRole("tab", { name: /Terminal/ }).click();
  await page.getByText(/pytest/).first().waitFor();
  await shot("06-terminal-tab");

  step("settings sheet");
  await page.getByRole("button", { name: "Settings" }).click();
  await page.getByRole("dialog", { name: "Settings" }).waitFor();
  await shot("07-settings");
  await page.keyboard.press("Escape");

  step("reload restores the session from history");
  await page.reload();
  await page.getByText("Both tests pass.").waitFor({ timeout: 10000 });

  step("narrow window");
  await page.setViewportSize({ width: 900, height: 800 });
  await page.waitForTimeout(300);
  await shot("08-narrow");
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByLabel("Review").waitFor({ state: "detached" });
  await shot("09-narrow-review-closed");

  if (errors.length) throw new Error("browser errors:\n" + errors.join("\n"));
  console.log(`\nPASS. Screenshots in ${SHOTS}`);
} catch (e) {
  await shot("failure").catch(() => {});
  console.error("\nFAIL:", e.message, errors.length ? "\nbrowser errors:\n" + errors.join("\n") : "");
  process.exitCode = 1;
} finally {
  await browser.close();
  cleanup();
}
