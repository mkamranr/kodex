"""Endpoints added for the desktop app."""

import asyncio

import httpx
import pytest
import yaml

from kodex.llm_gateway.gateway import ModelGateway
from kodex.server.app import ServerState, create_app
from kodex.testing.mock_server import MockState, create_app as mock_app
from tests.conftest import make_config

FIX_SCRIPT = [
    {"tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
    {"tool_calls": [{"name": "edit_file", "arguments": {
        "path": "calc/ops.py", "old_text": "def add(a, b):\n    return a + b",
        "new_text": "def add(a, b):\n    \"\"\"Add.\"\"\"\n    return a + b"}}]},
    {"tool_calls": [{"name": "edit_file", "arguments": {"path": "calc/ops.py", "old_text": "a + b  # BUG",
                                                       "new_text": "a - b"}}]},
    {"text": "done"},
]


@pytest.fixture
def api(tmp_path):
    from kodex.sessions.store import SessionStore
    mock = MockState()
    ui = tmp_path / "ui"
    (ui / "assets").mkdir(parents=True)
    (ui / "index.html").write_text("<!doctype html><title>Kodex</title>")
    (ui / "assets" / "app.js").write_text("console.log(1)")
    state = ServerState("tok", SessionStore(tmp_path / "kodex-home" / "kodex.db"),
                        config_loader=lambda ws: make_config("auto"),
                        gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=mock_app(mock))))
    app = create_app(state, ui_dir=ui)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    return client, mock, state


async def run_task(client, state, sid, prompt="fix"):
    assert (await client.post(f"/api/sessions/{sid}/messages", json={"prompt": prompt})).status_code == 202
    await asyncio.wait_for(state.tasks[sid], 10)


async def test_hunks_review_and_revert(api, repo):
    client, mock, state = api
    mock.script = list(FIX_SCRIPT)
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await run_task(client, state, sid)
    ch = (await client.get(f"/api/sessions/{sid}/changes")).json()
    assert len(ch) == 1 and ch[0]["review"] == "pending"
    hunks = ch[0]["hunks"]
    assert len(hunks) == 1  # both edits are within 3 lines of context -> one hunk
    types = [l["type"] for l in hunks[0]["lines"]]
    assert types.count("add") == 2 and types.count("del") == 1

    r = await client.post(f"/api/sessions/{sid}/review", json={"path": "calc/ops.py", "state": "accepted"})
    assert r.status_code == 200
    assert (await client.get(f"/api/sessions/{sid}/changes")).json()[0]["review"] == "accepted"

    r = await client.post(f"/api/sessions/{sid}/revert-hunk", json={"path": "calc/ops.py", "hunk": 0})
    assert r.status_code == 200, r.text
    assert "# BUG" in (repo / "calc/ops.py").read_text()
    assert (await client.get(f"/api/sessions/{sid}/changes")).json() == []


async def test_revert_hunk_keeps_other_hunks_and_refuses_after_external_edit(api, repo):
    client, mock, state = api
    ops = repo / "calc/ops.py"
    ops.write_text(ops.read_text() + "\n" * 10 + "def mul(a, b):\n    return a + b  # BUG2\n")
    mock.script = [
        {"tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
        {"tool_calls": [{"name": "edit_file", "arguments": {"path": "calc/ops.py", "old_text": "a + b  # BUG\n",
                                                           "new_text": "a - b\n"}}]},
        {"tool_calls": [{"name": "edit_file", "arguments": {"path": "calc/ops.py", "old_text": "a + b  # BUG2",
                                                           "new_text": "a * b"}}]},
        {"text": "done"}]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await run_task(client, state, sid)
    hunks = (await client.get(f"/api/sessions/{sid}/changes")).json()[0]["hunks"]
    assert len(hunks) == 2
    assert (await client.post(f"/api/sessions/{sid}/revert-hunk", json={"path": "calc/ops.py", "hunk": 1})).status_code == 200
    text = ops.read_text()
    assert "a - b" in text and "# BUG2" in text and "a * b" not in text
    ops.write_text(text + "# user edit\n")
    r = await client.post(f"/api/sessions/{sid}/revert-hunk", json={"path": "calc/ops.py", "hunk": 0})
    assert r.status_code == 409 and "modified outside" in r.json()["detail"]


async def test_session_settings_are_per_session(api, repo):
    client, _, state = api
    a = (await client.post("/api/sessions", json={"project_path": str(repo), "permission_profile": "read-only"})).json()
    b = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()
    ga = (await client.get(f"/api/sessions/{a['id']}")).json()["effective"]
    gb = (await client.get(f"/api/sessions/{b['id']}")).json()["effective"]
    assert ga["permission_profile"] == "read-only" and gb["permission_profile"] == "auto"
    r = await client.patch(f"/api/sessions/{b['id']}", json={"permission_profile": "ask", "role": "reviewer",
                                                            "title": "Review"})
    assert r.json()["permission_profile"] == "ask" and r.json()["role"] == "reviewer"
    assert (await client.patch(f"/api/sessions/{b['id']}", json={"model": "nope"})).status_code == 400
    assert (await client.patch(f"/api/sessions/{b['id']}", json={"permission_profile": "yolo"})).status_code == 400


async def test_projects_info_agents(api, repo):
    client, _, _ = api
    await client.post("/api/sessions", json={"project_path": str(repo)})
    projects = (await client.get("/api/projects")).json()
    assert projects[0]["path"] == str(repo.resolve()) and projects[0]["sessions"] == 1
    info = (await client.get("/api/projects/info", params={"path": str(repo)})).json()
    assert info["git"]["is_repo"] and info["git"]["branch"] in ("master", "main")
    assert info["repo"]["commands"]["test"] and "Python" in info["repo"]["summary"]
    assert (await client.get("/api/projects/info", params={"path": "/nonexistent"})).status_code == 404
    agents = (await client.get("/api/agents")).json()
    assert {a["name"] for a in agents} >= {"orchestrator", "reviewer"} and agents[0]["model"] == "mock-coder"


async def test_add_model_and_default(api, kodex_home):
    client, _, _ = api
    r = await client.post("/api/models", json={"base_url": "http://10.0.0.5:8000/v1", "model_name": "org/Coder-7B",
                                               "context_window": 16384})
    assert r.status_code == 201 and r.json()["id"] == "coder-7b"
    cfg = yaml.safe_load((kodex_home / "config.yaml").read_text())
    assert cfg["default_model"] == "coder-7b" and cfg["providers"][0]["id"] == "10"
    assert (await client.post("/api/models/default", json={"id": "missing"})).status_code == 400
    r = await client.post("/api/models", json={"base_url": "ftp://x", "model_name": "m"})
    assert r.status_code == 400


async def test_cancel_all(api, repo):
    client, mock, state = api
    mock.script = [{"delay": 30, "text": "slow"}]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "x"})
    await asyncio.sleep(0.2)
    assert (await client.post("/api/cancel-all")).json()["cancelled"] == [sid]
    await asyncio.wait_for(state.tasks[sid], 5)
    assert state.results[sid]["status"] == "cancelled"


async def test_session_usage_export_and_delete(api, repo):
    client, mock, state = api
    mock.script = list(FIX_SCRIPT)
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    await run_task(client, state, sid, prompt="fix it; my key is sk-abcdefghijklmnopqrstuvwxyz123")
    detail = (await client.get(f"/api/sessions/{sid}")).json()
    assert detail["usage"]["requests"] == len(FIX_SCRIPT)

    r = await client.get(f"/api/sessions/{sid}/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    bundle = r.json()
    assert bundle["session"]["id"] == sid and bundle["transcript"] == "omitted"
    assert bundle["usage"]["requests"] == len(FIX_SCRIPT)
    full = (await client.get(f"/api/sessions/{sid}/export?include_transcript=true")).text
    assert "sk-abcdefghijklmnop" not in full and "REDACTED" in full

    assert (await client.delete(f"/api/sessions/{sid}")).json() == {"deleted": True}
    assert sid not in [s["id"] for s in (await client.get(f"/api/sessions?project_path={repo}")).json()]


async def test_cors_and_static_ui(api):
    client, _, _ = api
    pre = await client.options("/api/sessions", headers={"Origin": "tauri://localhost",
                                                          "Access-Control-Request-Method": "GET",
                                                          "Access-Control-Request-Headers": "authorization"})
    assert pre.headers.get("access-control-allow-origin") == "tauri://localhost"
    evil = await client.options("/api/sessions", headers={"Origin": "https://evil.example",
                                                           "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in evil.headers
    page = await client.get("/", headers={"Authorization": ""})
    assert page.status_code == 200 and "Kodex" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert (await client.get("/assets/app.js")).text == "console.log(1)"
    assert "Kodex" in (await client.get("/sessions/whatever")).text  # SPA fallback
    assert (await client.get("/../../etc/passwd")).status_code in (200, 404)
    assert "root:" not in (await client.get("/%2e%2e/%2e%2e/etc/passwd")).text
    assert (await client.get("/api/unknown")).status_code in (401, 404)


async def test_skills_endpoint_and_requested_skills(api, repo):
    client, mock, state = api
    data = (await client.get("/api/skills", params={"project_path": str(repo)})).json()
    by = {s["name"]: s for s in data["skills"]}
    assert by["python-development"]["source"] == "builtin" and by["python-development"]["status"] == "auto"
    assert data["errors"] == [] and data["config"]["auto"] is True
    mock.script = [{"text": "ok"}]
    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    r = await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "hello", "skills": ["unit-testing"]})
    assert r.status_code == 202
    await asyncio.wait_for(state.tasks[sid], 10)
    assert "## Skill: unit-testing" in mock.requests[0]["messages"][0]["content"]
    hist = (await client.get(f"/api/sessions/{sid}/history", params={"types": "skills.selected"})).json()
    assert any(x["name"] == "unit-testing" for x in hist[0]["data"]["skills"])


async def test_mcp_endpoints(tmp_path, repo):
    import sys

    import kodex.testing.fake_mcp as fake
    from kodex.config.models import McpServerConfig
    from kodex.sessions.store import SessionStore

    def cfg_loader(ws):
        cfg = make_config("auto")
        cfg.mcp_servers = [McpServerConfig(id="fake", command=sys.executable, args=["-u", fake.__file__],
                                           env={"FAKE_MCP_SECRET": "not-shown"}, trust="auto_read"),
                           McpServerConfig(id="broken", command="no-such-mcp-binary-kodex")]
        return cfg
    mock = MockState(script=[{"tool_calls": [{"name": "mcp__fake__echo", "arguments": {"text": "x"}}]},
                             {"text": "done"}])
    state = ServerState("tok", SessionStore(tmp_path / "db.sqlite"), config_loader=cfg_loader,
                        gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=mock_app(mock))))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    try:
        servers = (await client.get("/api/mcp", params={"project_path": str(repo)})).json()["servers"]
        assert [s["id"] for s in servers] == ["fake", "broken"] and servers[0]["status"] is None
        assert servers[0]["env"] == ["FAKE_MCP_SECRET"] and "not-shown" not in str(servers)
        ok = (await client.post("/api/mcp/fake/test", json={"project_path": str(repo)})).json()
        assert ok["error"] is None and len(ok["tools"]) == 6
        bad = (await client.post("/api/mcp/broken/test", json={})).json()
        assert "command not found" in bad["error"]
        assert (await client.post("/api/mcp/nope/test", json={})).status_code == 404

        sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
        await run_task(client, state, sid, prompt="echo")
        servers = (await client.get("/api/mcp", params={"project_path": str(repo)})).json()["servers"]
        assert servers[0]["status"]["running"] and "unavailable" not in str(servers[0]["status"]["error"])
        assert "command not found" in servers[1]["status"]["error"]
    finally:
        for rt in state.runtimes.values():
            await rt.aclose()


async def test_index_endpoints(api, repo):
    client, _, _ = api
    info = (await client.get("/api/index", params={"project_path": str(repo)})).json()
    assert info["index"] is None and info["lsp_servers"] == []
    r = (await client.post("/api/index/rebuild", json={"project_path": str(repo)})).json()
    assert r["result"]["updated"] >= 3 and r["index"]["symbols"] >= 4
    assert {l["language"] for l in r["index"]["languages"]} == {"Python"}
    again = (await client.post("/api/index/rebuild", json={"project_path": str(repo)})).json()
    assert again["result"]["updated"] == 0  # incremental
    full = (await client.post("/api/index/rebuild", json={"project_path": str(repo), "full": True})).json()
    assert full["result"]["updated"] == r["result"]["updated"]
    assert (await client.get("/api/index", params={"project_path": "/nonexistent/x"})).status_code == 404
