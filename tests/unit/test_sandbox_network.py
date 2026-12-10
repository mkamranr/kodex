"""Container execution (TOOL-11) and opt-in fetch_url (TOOL-10)."""

import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import kodex.testing.fake_container as fake_container
from kodex.config.models import ContainerConfig, ExecutionConfig, KodexConfig, PrivacyConfig
from kodex.runtime.approvals import deny_all
from kodex.security.policy import Action, ActionKind, Decision, PolicyEngine
from kodex.tools import shell
from kodex.tools.web import html_to_text
from tests.integration.test_agent_loop import call


# ------------------------------------------------------------------------------------------------ containers

def test_container_argv(tmp_path):
    cfg = ContainerConfig(image="python:3.12-slim", extra_mounts=["/cache:/root/.cache:ro"], memory="2g", cpus=1.5)
    (tmp_path / "sub").mkdir()
    argv = shell.container_argv(["docker"], cfg, tmp_path, tmp_path / "sub", "pytest -q", "kodex-x", ["MY_TOKEN"])
    assert argv[:4] == ["docker", "run", "--rm", "--name"] and argv[-4:] == ["python:3.12-slim", "sh", "-c", "pytest -q"]
    s = " ".join(argv)
    assert "--network none" in s and f"-v {tmp_path}:/work" in s and "-w /work/sub" in s
    assert "-v /cache:/root/.cache:ro" in s and "--memory 2g" in s and "--cpus 1.5" in s
    assert "-e MY_TOKEN" in s and "-e CI" in s and "=" not in " ".join(argv[argv.index("-e"):-4])  # names only
    with pytest.raises(ValueError, match="container.image is not set"):
        ExecutionConfig(sandbox="container")


def test_container_runtime_resolution(monkeypatch, tmp_path):
    monkeypatch.setattr(shell.shutil, "which", lambda name: None)
    with pytest.raises(shell.ContainerError, match="neither docker nor podman"):
        shell.container_runtime("auto")
    with pytest.raises(shell.ContainerError, match="not found"):
        shell.container_runtime("/no/such/docker")
    monkeypatch.setattr(shell.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "podman" else None)
    assert shell.container_runtime("auto") == ["/usr/bin/podman"]


@pytest.fixture
def fake_runtime(monkeypatch, tmp_path):
    log = tmp_path / "container.log"
    monkeypatch.setenv("FAKE_CONTAINER_LOG", str(log))
    monkeypatch.setattr("kodex.tools.builtin.container_runtime", lambda runtime: [sys.executable, fake_container.__file__])

    def entries():
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return entries


def sandboxed(h):
    h.config.execution.sandbox = "container"
    h.config.execution.container = ContainerConfig(image="python:3.12-slim")


async def test_commands_run_in_the_container(harness, repo, fake_runtime):
    cmd = f'{sys.executable} -c "open(\'made.txt\', \'w\').write(\'x\')"'
    h = harness([{"tool_calls": [call("run_command", command=cmd, cwd="calc")]}, {"text": "done"}])
    sandboxed(h)
    await h.session(repo).run("make a file")
    res = [e.data for e in h.events if e.type.value == "tool.result"][0]
    assert res["ok"] and "container python:3.12-slim" in res["content"]
    assert "fake-container: image=python:3.12-slim network=none" in res["content"]
    assert (repo / "calc" / "made.txt").exists() and "calc/made.txt" in res["data"]["changed_files"]
    run = fake_runtime()[0]
    assert run["workdir"] == "/work/calc" and run["network"] == "none" and not run["env_values_visible"]
    assert run["mounts"][0].endswith(":/work")


async def test_timed_out_container_is_killed_and_policy_is_unchanged(harness, repo, fake_runtime):
    slow = f'{sys.executable} -c "import time; time.sleep(30)"'
    h = harness([{"tool_calls": [call("run_command", command=slow, timeout_seconds=1)]}, {"text": "done"}],
                shell_timeout_seconds=1)
    sandboxed(h)
    await h.session(repo).run("wait")
    res = [e.data for e in h.events if e.type.value == "tool.result"][0]
    assert res["data"]["timed_out"]
    log = fake_runtime()
    assert [e["cmd"] for e in log] == ["run", "kill"] and log[1]["name"] == log[0]["name"]

    risky = f'{sys.executable} -c "open(\'pwned.txt\', \'w\')"'
    h = harness([{"tool_calls": [call("run_command", command=risky)]}, {"text": "ok"}], profile="ask",
                approver=deny_all)
    sandboxed(h)
    await h.session(repo).run("go")
    assert "approval.requested" in h.event_types() and not (repo / "pwned.txt").exists()


# ------------------------------------------------------------------------------------------------- network

def web_app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/docs")
    def docs():
        return HTMLResponse("<html><head><title>API Guide</title><script>steal()</script></head><body>"
                            "<h1>Install</h1><p>Run <code>pip install x</code>.</p><ul><li>one</li><li>two</li></ul>"
                            "<style>.a{}</style></body></html>")

    @app.get("/old")
    def old():
        return RedirectResponse("/docs", status_code=301)

    @app.get("/cross")
    def cross():
        return RedirectResponse("http://other.example/docs", status_code=302)

    @app.get("/bin")
    def binary():
        return Response(b"\x89PNG", media_type="image/png")

    return app


def test_html_to_text():
    title, text = html_to_text("<title>T</title><script>x()</script><h2>Head</h2><p>a  b</p><pre>  keep\n  this</pre>")
    assert title == "T" and "x()" not in text and "## Head" in text and "a b" in text and "  keep\n  this" in text


@pytest.mark.parametrize("network,hosts,host,expected", [
    ("disabled", [], "docs.python.org", Decision.DENY), ("ask", [], "docs.python.org", Decision.ASK),
    ("ask", ["*.python.org"], "docs.python.org", Decision.ASK), ("ask", ["*.python.org"], "evil.com", Decision.DENY)])
def test_network_policy(network, hosts, host, expected):
    p = PolicyEngine(ExecutionConfig(permission_profile="auto"),
                     privacy=PrivacyConfig(external_network=network, allowed_hosts=hosts))
    assert p.evaluate(Action(ActionKind.NETWORK, "fetch_url", "x", target=host)).decision == expected


def net_harness(harness, script, monkeypatch, *, ips=("93.184.216.34",), **privacy):
    monkeypatch.setattr("kodex.tools.web._resolve", lambda host: list(ips))
    h = harness(script)
    h.config.privacy = PrivacyConfig(external_network="ask", **privacy)
    return h


async def run_net(h, repo):
    s = h.session(repo)
    s.ctx.http_transport = httpx.ASGITransport(app=web_app())
    s.policy.privacy = h.config.privacy
    await s.run("read the docs")
    return [e.data for e in h.events if e.type.value == "tool.result"]


async def test_fetch_url_is_off_by_default(harness, repo):
    h = harness([{"tool_calls": [call("fetch_url", url="https://docs.example/docs")]}, {"text": "ok"}])
    await h.session(repo).run("x")
    assert "fetch_url" not in {t["function"]["name"] for t in h.state.requests[0]["tools"]}
    assert "Unknown tool" in [e.data for e in h.events if e.type.value == "tool.result"][0]["content"]


async def test_fetch_url_asks_follows_redirects_and_returns_text(harness, repo, monkeypatch):
    h = net_harness(harness, [{"tool_calls": [call("fetch_url", url="https://docs.example/old")]},
                              {"tool_calls": [call("fetch_url", url="https://docs.example/cross")]},
                              {"tool_calls": [call("fetch_url", url="https://docs.example/bin")]},
                              {"text": "done"}], monkeypatch)
    res = await run_net(h, repo)
    assert "fetch_url" in {t["function"]["name"] for t in h.state.requests[0]["tools"]}
    first = res[0]["content"]
    assert res[0]["ok"] and "untrusted web content" in first and "API Guide" in first
    assert "# Install" in first and "pip install x" in first and "- one" in first and "steal()" not in first
    approvals = [e.data for e in h.events if e.type.value == "approval.requested"]
    # one per call (approve_all grants once), plus other.example when /cross redirects there; same-host redirects reuse it
    assert [a["details"]["host"] for a in approvals] == ["docs.example", "docs.example", "other.example", "docs.example"]
    assert res[1]["ok"] and "https://docs.example/cross" not in res[1]["data"]["url"]
    assert not res[2]["ok"] and "image/png" in res[2]["content"]


async def test_fetch_url_blocks_private_addresses_and_unlisted_hosts(harness, repo, monkeypatch):
    h = net_harness(harness, [{"tool_calls": [call("fetch_url", url="http://intranet.local/docs")]},
                              {"text": "ok"}], monkeypatch, ips=("10.0.0.7",))
    res = await run_net(h, repo)
    assert not res[0]["ok"] and "private or local address" in res[0]["content"]

    h = net_harness(harness, [{"tool_calls": [call("fetch_url", url="http://intranet.local/docs")]},
                              {"text": "ok"}], monkeypatch, ips=("10.0.0.7",), allowed_hosts=["intranet.local"])
    res = await run_net(h, repo)
    assert res[0]["ok"] and "Install" in res[0]["content"]  # explicitly listed: the user intends it

    h = net_harness(harness, [{"tool_calls": [call("fetch_url", url="https://evil.example/docs")]},
                              {"text": "ok"}], monkeypatch, allowed_hosts=["*.python.org"])
    res = await run_net(h, repo)
    assert not res[0]["ok"] and "not in privacy.allowed_hosts" in res[0]["content"]
    assert "policy.denied" in h.event_types()


@pytest.mark.skipif(not __import__("os").environ.get("KODEX_TEST_DOCKER") or not shell.shutil.which("docker"),
                    reason="set KODEX_TEST_DOCKER=1 with a running Docker daemon (pulls alpine)")
async def test_real_docker_container(harness, repo):
    h = harness([{"tool_calls": [call("run_command", command="echo inside > from_container.txt && cat /etc/os-release")]},
                 {"text": "done"}])
    h.config.execution.sandbox = "container"
    h.config.execution.container = ContainerConfig(image="alpine:3", user="0:0")
    await h.session(repo).run("x")
    res = [e.data for e in h.events if e.type.value == "tool.result"][0]
    assert res["ok"] and "Alpine" in res["content"] and (repo / "from_container.txt").read_text().strip() == "inside"
