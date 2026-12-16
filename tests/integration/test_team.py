"""Phase 3: delegation, bounded parallelism, worktree isolation, integration, conflicts, cancellation, persistence."""
from __future__ import annotations

import asyncio
import subprocess
import textwrap
from pathlib import Path

import pytest

from kodex.config.models import AgentLimits
from kodex.runtime.approvals import ApprovalChoice, ApprovalDecision
from kodex.runtime.engine import KodexRuntime
from kodex.shared.util import kodex_home

from tests.conftest import git

LEAD = "# Team mode"


def task(key, role, title, objective, files=(), deps=(), **kw):
    return {"id": key, "role": role, "title": title, "objective": objective, "files": list(files),
            "depends_on": list(deps), **kw}


def delegate(*tasks):
    return {"when": LEAD, "text": "Delegating.", "tool_calls": [{"name": "delegate", "arguments": {"tasks": list(tasks)}}]}


def edit(key, path, old, new, delay=0.0, text=""):
    return [
        {"when": f"[task:{key}]", "delay": delay, "text": text,
         "tool_calls": [{"name": "read_file", "arguments": {"path": path}}]},
        {"when": f"[task:{key}]", "tool_calls": [{"name": "edit_file", "arguments": {
            "path": path, "old_text": old, "new_text": new}}]},
        {"when": f"[task:{key}]", "text": f"Changed {path}."},
    ]


@pytest.fixture
def shop(tmp_path) -> Path:
    root = tmp_path / "shop"
    (root / "shop").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "shop" / "__init__.py").write_text("")
    (root / "shop" / "pricing.py").write_text(textwrap.dedent('''\
        def total(prices):
            return sum(prices)


        def discount(amount, pct):
            return amount * pct  # BUG: should subtract


        def tax(amount):
            return amount * 0.2
        '''))
    (root / "shop" / "labels.py").write_text(textwrap.dedent('''\
        def label(name):
            return name  # BUG: should be title case
        '''))
    (root / "tests" / "test_shop.py").write_text(textwrap.dedent('''\
        from shop.pricing import discount
        from shop.labels import label


        def test_discount():
            assert discount(100, 0.1) == 90


        def test_label():
            assert label("blue mug") == "Blue Mug"
        '''))
    (root / "pyproject.toml").write_text('[project]\nname = "shop"\nversion = "0.1.0"\n')
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def run(coro):
    return asyncio.run(coro)


def tasks_by_key(h, s):
    return {t["key"]: t for t in h.store.list_tasks(s.id)}


def worktrees(repo: Path) -> list[str]:
    out = git(repo, "worktree", "list", "--porcelain")
    return [l for l in out.splitlines() if l.startswith("worktree ")]


def test_two_independent_subtasks_delegated_integrated_tested_and_reviewed(harness, shop):
    """Exit criterion for Phase 3."""
    script = [
        delegate(
            task("price", "implementer", "Fix discount", "discount() must subtract the percentage",
                 files=["shop/pricing.py"]),
            task("label", "implementer", "Fix labels", "label() must return title case", files=["shop/labels.py"]),
            task("test", "tester", "Run the tests", "Run the test suite", deps=["price", "label"]),
            task("review", "reviewer", "Review the diff", "Review the integrated changes", deps=["test"])),
        *edit("price", "shop/pricing.py", "return amount * pct  # BUG: should subtract",
              "return amount * (1 - pct)", delay=0.4),
        *edit("label", "shop/labels.py", "return name  # BUG: should be title case", "return name.title()", delay=0.4),
        {"when": "[task:test]", "tool_calls": [{"name": "run_tests", "arguments": {}}]},
        {"when": "[task:test]", "text": "2 passed."},
        {"when": "[task:review]", "tool_calls": [{"name": "view_changes", "arguments": {}}]},
        {"when": "[task:review]", "text": "No issues: both fixes are minimal and covered by tests."},
        {"when": LEAD, "text": "Both bugs fixed by two implementers in parallel; tests pass; review found no issues."},
    ]
    h = harness(script)
    s = h.session(shop)
    branch_before = git(shop, "branch", "--show-current")
    res = run(s.run("Fix the discount and label bugs", team=True))
    assert res.status == "completed", res.error

    t = tasks_by_key(h, s)
    assert {k: v["status"] for k, v in t.items()} == {
        "price": "integrated", "label": "integrated", "test": "completed", "review": "completed"}
    # The two implementers ran at the same time, each in its own worktree.
    assert t["price"]["isolation"] == t["label"]["isolation"] == "worktree"
    assert t["price"]["started_at"] < t["label"]["finished_at"] and t["label"]["started_at"] < t["price"]["finished_at"]
    # Tests ran in the real workspace after integration, and passed.
    assert t["test"]["isolation"] == "shared"
    assert t["test"]["result"]["validations"][0]["passed"] is True
    assert res.validation_status == "passed"  # the tester's run in the real workspace validates the session
    # The reviewer saw the integrated diff, not a summary.
    review_tool = [e for e in h.events if e.type.value == "tool.result" and e.data.get("task_id") == t["review"]["id"]]
    assert "return name.title()" in review_tool[0].data["content"]

    # The user's workspace has both changes; they are part of this session's reviewable, revertable changes.
    assert "amount * (1 - pct)" in (shop / "shop" / "pricing.py").read_text()
    assert "name.title()" in (shop / "shop" / "labels.py").read_text()
    assert {c.path for c in s.tracker.changes()} == {"shop/pricing.py", "shop/labels.py"}
    # No branch changes, no leftover worktrees, child agents are not listed as user sessions.
    assert git(shop, "branch", "--show-current") == branch_before
    assert len(worktrees(shop)) == 1
    assert not list((Path(kodex_home()) / "worktrees").glob("*"))
    assert [r.id for r in h.store.list_sessions(str(shop))] == [s.id]
    assert all(h.store.get_session(v["child_session_id"]).parent_id == s.id for v in t.values())
    # The lead got a structured result and events are tagged per task.
    types = h.event_types()
    assert "task.graph" in types and types.count("task.updated") >= 8
    assert any(e.data.get("task_id") for e in h.events if e.type.value == "tool.call")

    restored, _ = run(s.rollback())
    assert set(restored) == {"shop/pricing.py", "shop/labels.py"}
    assert "BUG" in (shop / "shop" / "labels.py").read_text()


def test_overlapping_edits_are_detected_and_not_applied(harness, shop):
    script = [
        delegate(task("a", "implementer", "First fix", "Fix discount one way"),
                 task("b", "implementer", "Second fix", "Fix discount another way")),
        *edit("a", "shop/pricing.py", "return amount * pct  # BUG: should subtract", "return amount - amount * pct"),
        *edit("b", "shop/pricing.py", "return amount * pct  # BUG: should subtract", "return amount * (1 - pct)",
              delay=0.6),
        {"when": LEAD, "text": "Task b conflicted."},
    ]
    h = harness(script)
    s = h.session(shop)
    res = run(s.run("fix discount", team=True))
    assert res.status == "completed"
    t = tasks_by_key(h, s)
    assert t["a"]["status"] == "integrated"
    assert t["b"]["status"] == "conflict"
    assert "overlapping edits" in t["b"]["result"]["conflicts"][0]["reason"]
    assert "(1 - pct)" in t["b"]["patch"]  # the rejected work is kept for inspection
    text = (shop / "shop" / "pricing.py").read_text()
    assert "amount - amount * pct" in text and "(1 - pct)" not in text and "<<<<<<<" not in text
    tool_results = [e for e in h.events if e.type.value == "tool.result" and e.data["name"] == "delegate"]
    assert "Conflict in shop/pricing.py" in tool_results[0].data["content"]


def test_edits_to_different_parts_of_one_file_are_merged(harness, shop):
    script = [
        delegate(task("a", "implementer", "Fix discount", "Fix discount"),
                 task("b", "implementer", "Change tax", "Tax is 25%")),
        *edit("a", "shop/pricing.py", "return amount * pct  # BUG: should subtract", "return amount * (1 - pct)"),
        *edit("b", "shop/pricing.py", "return amount * 0.2", "return amount * 0.25", delay=0.5),
        {"when": LEAD, "text": "Done."},
    ]
    h = harness(script)
    s = h.session(shop)
    run(s.run("two changes", team=True))
    t = tasks_by_key(h, s)
    assert t["a"]["status"] == t["b"]["status"] == "integrated"
    text = (shop / "shop" / "pricing.py").read_text()
    assert "(1 - pct)" in text and "0.25" in text


def test_user_edits_during_a_task_are_preserved(harness, shop):
    script = [delegate(task("a", "implementer", "Fix discount", "Fix discount")),
              *edit("a", "shop/pricing.py", "return amount * pct  # BUG: should subtract",
                    "return amount * (1 - pct)", delay=0.8),
              {"when": LEAD, "text": "Done."}]
    h = harness(script)
    s = h.session(shop)

    async def scenario():
        job = asyncio.ensure_future(s.run("fix", team=True))
        await asyncio.sleep(0.4)  # the agent is working in its copy; the user keeps editing the real file
        p = shop / "shop" / "pricing.py"
        p.write_text(p.read_text().replace("return sum(prices)", "return round(sum(prices), 2)"))
        return await job

    assert run(scenario()).status == "completed"
    text = (shop / "shop" / "pricing.py").read_text()
    assert "round(sum(prices), 2)" in text and "(1 - pct)" in text
    assert tasks_by_key(h, s)["a"]["status"] == "integrated"


def test_ask_profile_requires_approval_to_integrate(harness, shop):
    asked = []

    async def approver(req):
        asked.append(req)
        if req.kind == "integration":
            return ApprovalDecision(ApprovalChoice.DENY, "not this one")
        return ApprovalDecision(ApprovalChoice.APPROVE)

    script = [delegate(task("a", "implementer", "Fix labels", "Title-case labels", files=["shop/labels.py"])),
              *edit("a", "shop/labels.py", "return name  # BUG: should be title case", "return name.title()"),
              {"when": LEAD, "text": "The user rejected the change."}]
    h = harness(script, profile="ask", approver=approver)
    s = h.session(shop)
    run(s.run("fix labels", team=True))
    # Edits inside the isolated copy did not prompt; the merge into the real workspace did, with the diff.
    assert [r.kind for r in asked] == ["integration"]
    assert "+    return name.title()" in asked[0].details["preview"]
    assert asked[0].details["agent"] == "Fix labels"
    t = tasks_by_key(h, s)["a"]
    assert t["status"] == "rejected", t["result"]
    assert "not this one" in t["result"]["error"]
    assert "BUG" in (shop / "shop" / "labels.py").read_text()


def test_declared_file_overlap_runs_writers_one_after_another(harness, shop):
    script = [
        delegate(task("a", "implementer", "Fix discount", "Fix discount", files=["shop/pricing.py"]),
                 task("b", "implementer", "Change tax", "Tax is 25%", files=["shop/pricing.py"])),
        *edit("a", "shop/pricing.py", "return amount * pct  # BUG: should subtract", "return amount * (1 - pct)",
              delay=0.3),
        *edit("b", "shop/pricing.py", "return amount * 0.2", "return amount * 0.25"),
        {"when": LEAD, "text": "Done."},
    ]
    h = harness(script)
    s = h.session(shop)
    run(s.run("two changes", team=True))
    t = tasks_by_key(h, s)
    assert t["b"]["spec"]["depends_on"] == ["a"]
    assert t["b"]["started_at"] >= t["a"]["finished_at"]
    assert t["a"]["status"] == t["b"]["status"] == "integrated"
    assert any("will run after a" in (e.data.get("message") or "") for e in h.events if e.type.value == "warning")


def test_cancel_stops_every_child_agent_and_cleans_up(harness, shop):
    script = [delegate(task("a", "implementer", "Slow A", "Do the slow work A"), task("b", "implementer", "Slow B", "Do the slow work B"),
                       task("c", "tester", "Tests", "Run the test suite", deps=["a", "b"])),
              {"when": "[task:a]", "delay": 30, "text": "never"},
              {"when": "[task:b]", "delay": 30, "text": "never"}]
    h = harness(script)
    s = h.session(shop)

    async def scenario():
        job = asyncio.ensure_future(s.run("slow", team=True))
        # Wait until both agents run (creating their git worktrees is slow on Windows), then cancel.
        for _ in range(200):
            if len(s.children) == 2:
                break
            await asyncio.sleep(0.05)
        assert len(s.children) == 2
        s.cancel()
        return await asyncio.wait_for(job, 10)

    res = run(scenario())
    assert res.status == "cancelled"
    t = tasks_by_key(h, s)
    assert t["a"]["status"] == t["b"]["status"] == "cancelled"
    assert t["c"]["status"] in ("skipped", "cancelled")
    assert not s.children
    assert len(worktrees(shop)) == 1


def test_invalid_graphs_and_read_only_sessions_are_rejected(harness, shop):
    script = [
        delegate(task("a", "analyst", "Look", "Look around", deps=["b"]),
                 task("b", "analyst", "Look more", "Look around more", deps=["a"])),
        delegate(task("a", "implementer", "Write", "Write something")),
        {"when": LEAD, "text": "Could not delegate."},
    ]
    h = harness(script, profile="read-only")
    s = h.session(shop)
    run(s.run("explain", team=True))
    results = [e.data["content"] for e in h.events if e.type.value == "tool.result" and e.data["name"] == "delegate"]
    assert "cycle" in results[0]
    assert "read-only" in results[1]
    assert h.store.list_tasks(s.id) == []


def test_read_only_agents_run_in_parallel_in_the_real_workspace(harness, shop):
    script = [
        delegate(task("x", "analyst", "Map pricing", "Explain pricing.py"),
                 task("y", "analyst", "Map labels", "Explain labels.py")),
        {"when": "[task:x]", "delay": 0.3, "tool_calls": [{"name": "read_file", "arguments": {"path": "shop/pricing.py"}}]},
        {"when": "[task:x]", "text": "pricing.py: discount multiplies instead of subtracting (line 6)."},
        {"when": "[task:y]", "delay": 0.3, "tool_calls": [{"name": "read_file", "arguments": {"path": "shop/labels.py"}}]},
        {"when": "[task:y]", "text": "labels.py: label() returns the name unchanged (line 2)."},
        {"when": LEAD, "text": "Summary."},
    ]
    h = harness(script)
    s = h.session(shop)
    run(s.run("explain", team=True))
    t = tasks_by_key(h, s)
    assert t["x"]["isolation"] == t["y"]["isolation"] == "shared"
    assert t["x"]["started_at"] < t["y"]["finished_at"] and t["y"]["started_at"] < t["x"]["finished_at"]
    lead_view = [e.data["content"] for e in h.events if e.type.value == "tool.result" and e.data["name"] == "delegate"][0]
    assert "line 6" in lead_view and "line 2" in lead_view


def test_parallel_limit_and_dependency_context(harness, shop):
    script = [
        delegate(task("a", "analyst", "Area A", "Investigate A"), task("b", "analyst", "Area B", "Investigate B"),
                 task("c", "planner", "Plan", "Plan from the findings", deps=["a", "b"])),
        {"when": "[task:a]", "delay": 0.3, "text": "Finding A: discount is wrong."},
        {"when": "[task:b]", "delay": 0.3, "text": "Finding B: label is wrong."},
        {"when": "[task:c]", "text": "Plan: fix both."},
        {"when": LEAD, "text": "Done."},
    ]
    h = harness(script, max_parallel_agents=1)
    s = h.session(shop)
    run(s.run("plan", team=True))
    t = tasks_by_key(h, s)
    first, second = sorted((t["a"], t["b"]), key=lambda r: r["started_at"])
    assert second["started_at"] >= first["finished_at"]  # limit of one agent at a time
    planner_prompt = [m for m in h.state.requests if "[task:c]" in m["messages"][0]["content"]][0]["messages"][1]["content"]
    assert "Finding A" in planner_prompt and "Finding B" in planner_prompt


def test_tasks_interrupted_by_a_restart_are_recovered(harness, shop):
    h = harness([])
    s = h.session(shop)
    row = h.store.create_task(s.id, "grf_x", "a", "implementer", "A", {"id": "a"})
    stale = Path(kodex_home()) / "worktrees" / row["id"]
    stale.mkdir(parents=True)
    h.store.update_task(row["id"], status="running", worktree=str(stale))
    KodexRuntime(h.config, h.store, h.gateway)  # process restart
    assert h.store.get_task(row["id"])["status"] == "interrupted"
    assert not stale.exists()


def test_agent_step_budget_is_enforced(harness, shop):
    script = [delegate(task("a", "implementer", "Task A", "Do the work for task A")),
              {"when": "[task:a]", "tool_calls": [{"name": "read_file", "arguments": {"path": "shop/labels.py"}}]},
              {"when": "[task:a]", "tool_calls": [{"name": "read_file", "arguments": {"path": "shop/labels.py"}}]},
              {"when": LEAD, "text": "A ran out of steps."}]
    h = harness(script)
    h.config.team.agents["implementer"] = AgentLimits(max_steps=1)
    s = h.session(shop)
    run(s.run("a", team=True))
    t = tasks_by_key(h, s)["a"]
    assert t["status"] == "failed" and "step limit (1)" in t["result"]["error"]
