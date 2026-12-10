// End-to-end check of team mode in the desktop UI (browser mode) against a real runtime and the mock model:
// two implementers in parallel, merges approved in the dock, a tester and a reviewer, the task graph and details.
// Usage: node e2e/team.mjs [screenshot-dir]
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
const PY = path.join(ROOT, ".venv/bin/python");
const SHOTS = process.argv[2] || path.join(os.tmpdir(), "kodex-e2e-team");
fs.mkdirSync(SHOTS, { recursive: true });

const freePort = () => new Promise((res) => { const s = net.createServer().listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => res(p)); }); });
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "kodex-e2e-team-"));
const home = path.join(tmp, "home"); const repo = path.join(tmp, "shop-service");
for (const d of [home, path.join(repo, "shop"), path.join(repo, "tests")]) fs.mkdirSync(d, { recursive: true });
const w = (rel, text) => fs.writeFileSync(path.join(repo, rel), text);
w("shop/__init__.py", "");
w("shop/pricing.py", "def total(prices):\n    return sum(prices)\n\n\ndef discount(amount, pct):\n    return amount * pct  # BUG\n");
w("shop/labels.py", "def label(name):\n    return name  # BUG\n");
w("tests/test_shop.py", "from shop.pricing import discount\nfrom shop.labels import label\n\n\ndef test_discount():\n    assert discount(100, 0.1) == 90\n\n\ndef test_label():\n    assert label(\"blue mug\") == \"Blue Mug\"\n");
w("pyproject.toml", '[project]\nname = "shop"\nversion = "0.1.0"\n');
const git = (...a) => execFileSync("git", a, { cwd: repo });
git("init", "-q", "-b", "main"); git("add", "-A");
git("-c", "user.name=e2e", "-c", "user.email=e2e@localhost", "-c", "commit.gpgsign=false", "commit", "-qm", "init");

const mockPort = await freePort(); const apiPort = await freePort();
fs.writeFileSync(path.join(home, "config.yaml"), `default_model: mock-coder
providers:
  - id: mock
    base_url: http://127.0.0.1:${mockPort}/v1
    models: [{id: mock-coder, model_name: mock-coder, context_window: 32768}]
execution: {permission_profile: ask, allow_root: true, max_parallel_agents: 2}
`);
const L = "# Team mode";
const t = (id, role, title, objective, files = [], deps = [], extra = {}) => ({ id, role, title, objective, files, depends_on: deps, ...extra });
const edit = (k, p, o, n, delay) => [
  { when: `[task:${k}]`, delay, text: "", tool_calls: [{ name: "read_file", arguments: { path: p } }] },
  { when: `[task:${k}]`, delay: 0.6, tool_calls: [{ name: "edit_file", arguments: { path: p, old_text: o, new_text: n } }] },
  { when: `[task:${k}]`, text: `Fixed \`${path.basename(p)}\`: the function now does what the test expects.` },
];
const script = [
  { when: L, text: "These are two independent bugs in different files, so two implementers can fix them in parallel. A tester and a reviewer follow.",
    tool_calls: [{ name: "delegate", arguments: { tasks: [
      t("price", "implementer", "Fix the discount", "discount() must subtract the percentage from the amount", ["shop/pricing.py"], [],
        { completion_criteria: "tests/test_shop.py::test_discount passes" }),
      t("label", "implementer", "Title-case labels", "label() must return the name in title case", ["shop/labels.py"], [],
        { completion_criteria: "tests/test_shop.py::test_label passes" }),
      t("test", "tester", "Run the test suite", "Run all tests against the merged changes", [], ["price", "label"]),
      t("review", "reviewer", "Review the merged diff", "Review the integrated changes for correctness and missing tests", [], ["test"]),
    ] } }] },
  ...edit("price", "shop/pricing.py", "return amount * pct  # BUG", "return amount * (1 - pct)", 1.5),
  ...edit("label", "shop/labels.py", "return name  # BUG", "return name.title()", 1.5),
  { when: "[task:test]", tool_calls: [{ name: "run_tests", arguments: { command: `${PY} -m pytest -q -p no:cacheprovider` } }] },
  { when: "[task:test]", text: "Both tests pass: `2 passed`." },
  { when: "[task:review]", tool_calls: [{ name: "view_changes", arguments: {} }] },
  { when: "[task:review]", text: "**No blocking issues.**\n\n- `shop/pricing.py:6`: correct; consider validating `pct` is within 0..1 (minor).\n- `shop/labels.py:2`: `str.title()` also capitalises after apostrophes (nit)." },
  { when: L, text: "Both bugs are fixed. Two implementers worked in parallel in isolated copies; you approved both merges. The tester ran the suite in your workspace (2 passed) and the reviewer found no blocking issues, with one minor suggestion about validating `pct`." },
];
fs.writeFileSync(path.join(tmp, "script.json"), JSON.stringify(script));

const procs = [];
const start = (args) => { const p = spawn(KODEX, args, { env: { ...process.env, KODEX_HOME: home }, stdio: ["ignore", "pipe", "pipe"] }); procs.push(p); return p; };
const cleanup = () => { for (const p of procs) p.kill("SIGTERM"); };
process.on("exit", cleanup);
start(["mock-server", "--script", path.join(tmp, "script.json"), "--port", String(mockPort)]);
const serve = start(["serve", "--port", String(apiPort)]);
const uiUrl = await new Promise((res, rej) => {
  let buf = ""; const tm = setTimeout(() => rej(new Error("serve did not start:\n" + buf)), 20000);
  const on = (d) => { buf += d; const m = buf.match(/Kodex desktop UI: (\S+)/); if (m) { clearTimeout(tm); res(m[1]); } };
  serve.stdout.on("data", on); serve.stderr.on("data", on);
});

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 });
const errors = [];
page.on("pageerror", (e) => errors.push(String(e)));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
const shot = (n) => page.screenshot({ path: path.join(SHOTS, `${n}.png`) });
const step = (s) => console.log("•", s);
const read = (rel) => fs.readFileSync(path.join(repo, rel), "utf8");

try {
  await page.goto(uiUrl);
  step("open the project and start a session");
  await page.getByLabel("Project folder path").fill(repo);
  await page.getByRole("button", { name: "Open", exact: true }).click();
  await page.locator(".rail").getByRole("button", { name: "New session" }).click();

  step("send a task with team mode on");
  await page.getByLabel("Use a team of agents").check();
  await page.getByLabel("Task for Kodex").fill("Fix the discount and label bugs, then run the tests and review the result");
  await page.getByLabel("Task for Kodex").press("Enter");

  step("the graph appears while both implementers work in parallel");
  await page.getByRole("tab", { name: /Agents/ }).waitFor();
  const nodes = page.locator(".node");
  await nodes.first().waitFor();
  if ((await nodes.count()) !== 4) throw new Error(`expected 4 graph nodes, got ${await nodes.count()}`);
  await page.locator(".node.tone-active").nth(1).waitFor({ timeout: 10000 }); // both writers active at once
  await page.waitForTimeout(400);
  await shot("10-team-running");

  step("approve the first merge in the dock");
  const dock = page.getByRole("alertdialog", { name: "Approval needed" });
  await dock.getByText(/has finished/).waitFor({ timeout: 15000 });
  if (!/discount|labels/i.test(await dock.innerText())) throw new Error("dock does not name the agent");
  await page.waitForTimeout(300);
  await shot("11-merge-approval");
  await dock.getByRole("button", { name: "Apply changes" }).click();

  step("apply the second with 'all agents this session'");
  await dock.getByRole("button", { name: "Apply all agents' changes this session" }).click({ timeout: 15000 });

  step("allow the tester's command");
  await dock.getByRole("button", { name: "Allow once" }).click({ timeout: 15000 });

  step("wait for the lead's final report");
  await page.getByText(/reviewer found no blocking issues/).waitFor({ timeout: 30000 });
  if (!read("shop/pricing.py").includes("(1 - pct)") || !read("shop/labels.py").includes("name.title()")) throw new Error("merges not applied");
  await page.waitForTimeout(600);

  step("inspect the reviewer, then the tester");
  await page.locator(".node", { hasText: "Review the merged diff" }).click();
  await page.getByText("No blocking issues.").waitFor();
  await shot("12-team-done-review");
  await page.locator(".node", { hasText: "Run the test suite" }).click();
  await page.locator(".task-detail").getByText(/Passed/).first().waitFor();

  step("open an agent from the lead's timeline");
  await page.locator(".delegation").getByRole("button", { name: /Title-case labels/ }).click();
  await page.locator(".task-detail h3", { hasText: "Title-case labels" }).waitFor();
  await page.locator(".task-detail").getByText("Changes it merged").click();
  await shot("13-agent-detail");

  step("changes, terminal and tests tabs include the team's work");
  await page.getByRole("tab", { name: /Changes/ }).click();
  if ((await page.getByRole("button", { name: "Revert hunk" }).count()) !== 2) throw new Error("expected 2 hunks in Changes");
  await page.getByRole("tab", { name: /Terminal/ }).click();
  await page.locator(".cmd-who", { hasText: "Run the test suite" }).waitFor();
  await page.getByRole("tab", { name: /Tests/ }).click();
  await page.getByText("Latest validation passed").waitFor();
  await shot("14-tests-tab");

  step("reload restores the graph from history");
  await page.reload();
  await page.getByRole("tab", { name: /Agents/ }).click();
  await page.locator(".node.tone-ok").nth(3).waitFor({ timeout: 10000 });

  if (errors.length) throw new Error("browser errors:\n" + errors.join("\n"));
  console.log(`\nPASS. Screenshots in ${SHOTS}`);
} catch (e) {
  await shot("team-failure").catch(() => {});
  console.error("\nFAIL:", e.message, errors.length ? "\nbrowser errors:\n" + errors.join("\n") : "");
  process.exitCode = 1;
} finally {
  await browser.close();
  cleanup();
}
