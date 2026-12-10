"""Multi-agent work through the local API (desktop app)."""

import asyncio

import httpx
import pytest

from kodex.llm_gateway.gateway import ModelGateway
from kodex.server.app import ServerState, create_app
from kodex.testing.mock_server import MockState, create_app as mock_app
from tests.conftest import make_config

LEAD = "# Team mode"


def t(key, role, title, objective, **kw):
    return {"id": key, "role": role, "title": title, "objective": objective, **kw}


@pytest.fixture
def api(tmp_path):
    from kodex.sessions.store import SessionStore
    mock = MockState()
    state = ServerState("tok", SessionStore(tmp_path / "kodex-home" / "kodex.db"),
                        config_loader=lambda ws: make_config("ask"),
                        gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=mock_app(mock))))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    return client, mock, state


async def wait_for(cond, timeout=10.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        v = await cond()
        if v:
            return v
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met")


async def test_team_task_with_integration_approval_over_the_api(api, repo):
    client, mock, state = api
    mock.script = [
        {"when": LEAD, "tool_calls": [{"name": "delegate", "arguments": {"tasks": [
            t("fix", "implementer", "Fix subtraction", "sub() must subtract", files=["calc/ops.py"]),
            t("look", "analyst", "Check the tests", "Find the tests that cover sub()")]}}]},
        {"when": "[task:fix]", "tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
        {"when": "[task:fix]", "tool_calls": [{"name": "edit_file", "arguments": {
            "path": "calc/ops.py", "old_text": "a + b  # BUG", "new_text": "a - b"}}]},
        {"when": "[task:fix]", "text": "Fixed sub."},
        {"when": "[task:look]", "text": "tests/test_ops.py:8 covers sub()."},
        {"when": LEAD, "text": "Fixed, and the analyst found the covering test."},
    ]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    r = await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "fix sub", "team": True})
    assert r.status_code == 202
    detail = (await client.get(f"/api/sessions/{sid}")).json()
    assert detail["effective"]["team"] is True

    # The merge into the real workspace waits for the user, with the agent and the diff attached.
    async def integration_pending():
        ap = (await client.get(f"/api/sessions/{sid}/approvals")).json()
        return [a for a in ap if a["kind"] == "integration"]
    req = (await wait_for(integration_pending))[0]
    assert req["details"]["agent"] == "Fix subtraction" and "+    return a - b" in req["details"]["preview"]
    tasks = (await client.get(f"/api/sessions/{sid}/tasks")).json()
    assert {x["key"]: x["status"] for x in tasks}["fix"] == "integrating"
    assert "worktree" not in tasks[0]  # internal paths are not exposed
    assert "# BUG" in (repo / "calc/ops.py").read_text()

    assert (await client.post(f"/api/sessions/{sid}/approvals/{req['id']}", json={"choice": "approve"})).status_code == 200
    await asyncio.wait_for(state.tasks[sid], 10)
    tasks = {x["key"]: x for x in (await client.get(f"/api/sessions/{sid}/tasks")).json()}
    assert tasks["fix"]["status"] == "integrated" and tasks["look"]["status"] == "completed"
    assert "a - b" in (repo / "calc/ops.py").read_text()
    assert [c["path"] for c in (await client.get(f"/api/sessions/{sid}/changes")).json()] == ["calc/ops.py"]
    # Child agents are not user sessions; their events are on the parent, tagged with the task.
    assert [s["id"] for s in (await client.get("/api/sessions")).json()] == [sid]
    hist = (await client.get(f"/api/sessions/{sid}/history")).json()
    assert any(e["type"] == "task.graph" for e in hist)
    assert {e["data"]["task_id"] for e in hist if e["type"] == "tool.call" and "task_id" in e["data"]} == \
        {tasks["fix"]["id"]}
    agents = {a["name"]: a for a in (await client.get("/api/agents")).json()}
    assert agents["debugger"]["writer"] and not agents["reviewer"]["writer"] and not agents["orchestrator"]["delegable"]


async def test_cancel_one_task_keeps_the_others(api, repo):
    client, mock, state = api
    mock.script = [
        {"when": LEAD, "tool_calls": [{"name": "delegate", "arguments": {"tasks": [
            t("slow", "analyst", "Slow survey", "Survey everything slowly"),
            t("fast", "analyst", "Quick look", "Look at calc/ops.py quickly")]}}]},
        {"when": "[task:slow]", "delay": 30, "text": "never"},
        {"when": "[task:fast]", "delay": 0.5, "text": "ops.py has a bug in sub."},
        {"when": LEAD, "text": "One task was cancelled."},
    ]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "survey", "team": True})

    async def slow_running():
        ts = (await client.get(f"/api/sessions/{sid}/tasks")).json()
        return next((x for x in ts if x["key"] == "slow" and x["running"]), None)
    slow = await wait_for(slow_running)
    assert (await client.post(f"/api/sessions/{sid}/tasks/{slow['id']}/cancel")).status_code == 200
    await asyncio.wait_for(state.tasks[sid], 10)
    tasks = {x["key"]: x["status"] for x in (await client.get(f"/api/sessions/{sid}/tasks")).json()}
    assert tasks == {"slow": "cancelled", "fast": "completed"}
    assert state.results[sid]["status"] == "completed"  # the lead carried on
    assert (await client.post(f"/api/sessions/{sid}/tasks/{slow['id']}/cancel")).status_code == 409
