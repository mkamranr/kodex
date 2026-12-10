import asyncio
import json

import httpx
import pytest

from kodex.llm_gateway.gateway import ModelGateway
from kodex.server.app import ServerState, create_app
from kodex.testing.mock_server import MockState, create_app as mock_app
from tests.conftest import make_config


@pytest.fixture
def api(tmp_path):
    from kodex.sessions.store import SessionStore
    mock = MockState()
    state = ServerState("secret-token", SessionStore(tmp_path / "kodex-home" / "kodex.db"),
                        config_loader=lambda ws: make_config("ask"),
                        gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=mock_app(mock))))
    app = create_app(state)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer secret-token"})
    return client, mock, state


async def test_auth_and_host_guard(api):
    client, _, _ = api
    r = await client.get("/api/sessions", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    r = await client.get("/api/health", headers={"Host": "evil.example.com"})
    assert r.status_code == 403
    assert (await client.get("/api/health")).json()["status"] == "ok"


async def test_task_with_remote_approval(api, repo):
    client, mock, state = api
    mock.script = [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
        {"tool_calls": [{"name": "edit_file", "arguments": {"path": "calc/ops.py", "old_text": "a + b  # BUG",
                                                           "new_text": "a - b"}}]},
        {"text": "Fixed."},
    ]
    s = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()
    sid = s["id"]
    events: list[dict] = []
    session = state.session(sid)
    session.bus.subscribe(lambda ev: events.append(ev.to_json_dict()))
    assert (await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "fix sub"})).status_code == 202

    for _ in range(200):
        pending = (await client.get(f"/api/sessions/{sid}/approvals")).json()
        if pending:
            break
        await asyncio.sleep(0.02)
    assert pending and pending[0]["tool"] == "edit_file"
    r = await client.post(f"/api/sessions/{sid}/approvals/{pending[0]['id']}", json={"choice": "approve"})
    assert r.json()["resolved"]
    await asyncio.wait_for(state.tasks[sid], 10)
    detail = (await client.get(f"/api/sessions/{sid}")).json()
    assert detail["last_result"]["status"] == "completed" and not detail["running"]
    changes = (await client.get(f"/api/sessions/{sid}/changes")).json()
    assert changes[0]["path"] == "calc/ops.py" and "+    return a - b" in changes[0]["diff"]
    assert {"approval.requested", "approval.decided", "summary"} <= {e["type"] for e in events}
    hist = (await client.get(f"/api/sessions/{sid}/history", params={"types": "approval.decided"})).json()
    assert hist[0]["data"]["choice"] == "approve"
    rb = (await client.post(f"/api/sessions/{sid}/rollback", json={})).json()
    assert rb["restored"] == ["calc/ops.py"] and "# BUG" in (repo / "calc/ops.py").read_text()


async def test_cancel_via_api(api, repo):
    client, mock, state = api
    mock.script = [{"delay": 30, "text": "slow"}]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "x"})
    await asyncio.sleep(0.2)
    await client.post(f"/api/sessions/{sid}/cancel")
    await asyncio.wait_for(state.tasks[sid], 5)
    assert state.results[sid]["status"] == "cancelled"
