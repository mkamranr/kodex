"""AGT-11: workflow templates (reusable task graphs) run through the team runner."""

from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path

import httpx
import pytest

from kodex.cli.interactive import parse_workflow_args
from kodex.llm_gateway.gateway import ModelGateway
from kodex.server.app import ServerState, create_app
from kodex.shared.util import kodex_home
from kodex.testing.mock_server import MockState, create_app as mock_app
from kodex.workflows.loader import discover, render, resolve
from tests.conftest import make_config

LEAD = "# Team mode"

REVIEW_PAIR = textwrap.dedent("""\
    name: review-pair
    description: Two read-only looks at the code
    params:
      focus: {description: What to look at}
      depth: {description: How deep, default: quick}
    tasks:
      - id: explore
        role: analyst
        title: Explore the code
        objective: Explain how {{focus}} works ({{depth}} pass). Request was {{prompt}}
      - id: review
        role: reviewer
        title: Review the code
        objective: Review {{focus}} for bugs using the exploration notes.
        depends_on: [explore]
    """)


def write_wf(root, name: str, text: str):
    d = root / ".kodex" / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.yaml").write_text(text)


# ---------------------------------------------------------------------------------------------------- loader

def test_builtin_workflows_are_valid():
    found, errors = discover(None)
    assert errors == []
    assert {"bugfix", "feature", "test-coverage"} <= set(found)
    wf, tasks = resolve(None, "bugfix", "login fails on empty passwords")
    assert [t["role"] for t in tasks] == ["tester", "debugger", "reviewer"]
    assert all("login fails on empty passwords" in t["objective"] for t in tasks)
    assert "{{" not in json.dumps(tasks)


def test_parameters_and_overrides(repo):
    write_wf(repo, "review-pair", REVIEW_PAIR)
    user = Path(kodex_home()) / "workflows"
    user.mkdir(parents=True)
    (user / "bugfix.yaml").write_text(REVIEW_PAIR.replace("review-pair", "bugfix"))
    found, errors = discover(repo)
    assert errors == []
    assert found["review-pair"].source == "project" and found["bugfix"].source == "user"
    assert not discover(repo, include_project=False)[0].get("review-pair")

    tasks = render(found["review-pair"], "check the parser", {"focus": "calc/ops.py"})
    assert tasks[0]["objective"] == "Explain how calc/ops.py works (quick pass). Request was check the parser"
    with pytest.raises(ValueError, match="needs a value for 'focus'"):
        render(found["review-pair"], "x")
    with pytest.raises(ValueError, match="no parameter"):
        render(found["review-pair"], "x", {"focus": "a", "colour": "red"})
    with pytest.raises(KeyError, match="Unknown workflow"):
        resolve(repo, "nope", "x")


@pytest.mark.parametrize("body,error", [
    ("name: bad\ntasks: []\n", "non-empty"),
    ("name: bad\ntasks:\n  - {id: a, role: wizard, title: Do it, objective: Something long enough}\n", "role"),
    ("name: bad\ntasks:\n  - {id: a, role: analyst, title: Do it, objective: 'Look at {{thing}} closely'}\n",
     "undefined placeholder"),
    ("name: bad\ntasks:\n  - {id: a, role: analyst, title: Do it, objective: Something long enough, depends_on: [b]}\n"
     "  - {id: b, role: analyst, title: Do it, objective: Something long enough, depends_on: [a]}\n", "cycle"),
    ("name: bad\ntasks:\n  - {id: a, role: analyst, title: Do it, objective: Something long enough, depends_on: [z]}\n",
     "unknown task"),
    ("name: bad\npermission_profile: auto\ntasks: []\n", "unknown keys"),
    ("name: bad\ntasks:\n  - {id: a, role: analyst, title: Do it, objective: Something long enough, trusted: true}\n",
     "unknown keys"),
])
def test_invalid_workflows_are_reported_not_loaded(repo, body, error):
    write_wf(repo, "bad", body)
    found, errors = discover(repo)
    assert "bad" not in found
    assert len(errors) == 1 and error in errors[0].message


def test_parse_workflow_args():
    assert parse_workflow_args("bugfix login breaks") == ("bugfix", {}, "login breaks")
    assert parse_workflow_args("test-coverage area=src/x depth=full add tests") == (
        "test-coverage", {"area": "src/x", "depth": "full"}, "add tests")


# --------------------------------------------------------------------------------------------- running one

def review_script():
    return [
        {"when": "[task:explore]", "tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
        {"when": "[task:explore]", "text": "sub() adds instead of subtracting."},
        {"when": "[task:review]", "text": "Bug: sub() returns a + b."},
        {"when": LEAD, "text": "The workflow found one bug: sub() adds."},
    ]


def test_workflow_runs_its_graph_then_the_lead_reports(harness, repo):
    write_wf(repo, "review-pair", REVIEW_PAIR)
    h = harness(review_script(), profile="ask")
    s = h.session(repo)
    assert s.team is False  # a workflow does not need team mode switched on
    res = asyncio.run(s.run("check calc", workflow="review-pair", workflow_vars={"focus": "calc/ops.py"}))
    assert res.status == "completed", res.error
    assert res.text == "The workflow found one bug: sub() adds."
    tasks = {t["key"]: t for t in h.store.list_tasks(s.id)}
    assert {k: t["status"] for k, t in tasks.items()} == {"explore": "completed", "review": "completed"}
    assert tasks["review"]["spec"]["objective"].startswith("Review calc/ops.py")

    started = next(e for e in h.events if e.type.value == "turn.started")
    assert started.data["workflow"] == "review-pair"
    call = next(e for e in h.events if e.type.value == "tool.call")
    assert call.data["name"] == "delegate" and [t["id"] for t in call.data["arguments"]["tasks"]] == ["explore", "review"]
    # The transcript holds the delegate call and its result, so the lead (and a resumed session) sees them.
    msgs = h.store.load_messages(s.id)
    assert msgs[1].tool_calls and msgs[1].tool_calls[0].name == "delegate"
    assert msgs[2].role == "tool" and "workflow has finished" in msgs[2].content
    # Lead requests: exactly one model call for the lead (the final report), after the graph.
    assert h.state.requests[-1]["messages"][0]["content"].count(LEAD) == 1


def test_workflow_cannot_bypass_read_only(harness, repo):
    h = harness([{"when": LEAD, "text": "Could not run the workflow in read-only mode."}], profile="read-only")
    s = h.session(repo)
    res = asyncio.run(s.run("fix the login bug", workflow="bugfix"))
    assert res.status == "completed"
    result = next(e for e in h.events if e.type.value == "tool.result")
    assert result.data["ok"] is False and "rejected" in result.data["content"]
    assert h.store.list_tasks(s.id) == []
    assert (repo / "calc" / "ops.py").read_text().count("a + b  # BUG") == 1


def test_unknown_workflow_fails_before_starting(harness, repo):
    h = harness([])
    s = h.session(repo)
    with pytest.raises(KeyError):
        asyncio.run(s.run("x", workflow="nope"))
    with pytest.raises(ValueError, match="needs a value"):
        write_wf(repo, "review-pair", REVIEW_PAIR)
        asyncio.run(s.run("x", workflow="review-pair"))
    assert h.state.requests == [] and h.store.load_messages(s.id) == []


async def test_workflow_endpoints(tmp_path, repo):
    from kodex.sessions.store import SessionStore
    write_wf(repo, "review-pair", REVIEW_PAIR)
    mock = MockState(script=review_script())
    state = ServerState("tok", SessionStore(tmp_path / "kodex-home" / "kodex.db"),
                        config_loader=lambda ws: make_config("ask"),
                        gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=mock_app(mock))))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    data = (await client.get("/api/workflows", params={"project_path": str(repo)})).json()
    by_name = {w["name"]: w for w in data["workflows"]}
    assert by_name["review-pair"]["source"] == "project" and by_name["review-pair"]["task_count"] == 2
    assert by_name["review-pair"]["params"][0] == {"name": "focus", "description": "What to look at",
                                                   "default": None, "required": True}

    sid = (await client.post("/api/sessions", json={"project_path": str(repo)})).json()["id"]
    r = await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "x", "workflow": "nope"})
    assert r.status_code == 404
    r = await client.post(f"/api/sessions/{sid}/messages", json={"prompt": "x", "workflow": "review-pair"})
    assert r.status_code == 400 and "focus" in r.json()["detail"]
    r = await client.post(f"/api/sessions/{sid}/messages", json={
        "prompt": "check calc", "workflow": "review-pair", "workflow_vars": {"focus": "calc/ops.py"}})
    assert r.status_code == 202
    await asyncio.wait_for(state.tasks[sid], 20)
    assert state.results[sid]["status"] == "completed"
    tasks = (await client.get(f"/api/sessions/{sid}/tasks")).json()
    assert sorted(t["status"] for t in tasks) == ["completed", "completed"]
