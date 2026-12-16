"""Black-box tests: the real `kodex` executable against a mock model server over HTTP."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

KODEX = [sys.executable, "-m", "kodex.cli.main"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, timeout: float = 15) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(port)


@pytest.fixture
def env(kodex_home, tmp_path):
    e = dict(os.environ)
    e["KODEX_HOME"] = str(kodex_home)
    e.pop("HTTPS_PROXY", None)
    e.pop("HTTP_PROXY", None)
    return e


def start_mock(tmp_path, env, script) -> tuple[subprocess.Popen, int]:
    port = free_port()
    sp = tmp_path / f"script-{port}.json"
    sp.write_text(json.dumps(script))
    proc = subprocess.Popen([*KODEX, "mock-server", "--script", str(sp), "--port", str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    wait_port(port)
    return proc, port


def write_config(home: Path, port: int, profile: str = "auto") -> None:
    (home / "config.yaml").write_text(yaml.safe_dump({
        "default_model": "coder",
        "providers": [{"id": "mock", "base_url": f"http://127.0.0.1:{port}/v1",
                       "models": [{"id": "coder", "model_name": "mock-coder", "context_window": 32768,
                                   "max_output_tokens": 2048}]}],
        "execution": {"permission_profile": profile, "allow_root": True},
    }))


FIX_SCRIPT = [
    {"text": "Looking at the code.", "tool_calls": [{"name": "read_file", "arguments": {"path": "calc/ops.py"}}]},
    {"tool_calls": [{"name": "edit_file", "arguments": {"path": "calc/ops.py", "old_text": "return a + b  # BUG",
                                                       "new_text": "return a - b"}}]},
    {"tool_calls": [{"name": "run_command", "arguments": {"command": f"{sys.executable} -m pytest -q -p no:cacheprovider"}}]},
    {"text": "Fixed sub(); 2 tests pass."},
]


def test_print_mode_fix_diff_rollback(tmp_path, env, repo, kodex_home):
    mock, port = start_mock(tmp_path, env, FIX_SCRIPT)
    try:
        write_config(kodex_home, port)
        r = subprocess.run([*KODEX, "-p", "Fix the failing test", "-C", str(repo)], env=env, capture_output=True,
                           encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "Fixed sub(); 2 tests pass."
        assert "edit_file(calc/ops.py)" in r.stderr and "passed" in r.stderr
        assert "return a - b" in (repo / "calc/ops.py").read_text()

        d = subprocess.run([*KODEX, "diff", "--raw", "-C", str(repo)], env=env, capture_output=True, encoding="utf-8")
        assert "+    return a - b" in d.stdout and d.stdout.startswith("--- a/calc/ops.py")

        s = subprocess.run([*KODEX, "sessions", "list", "-C", str(repo)], env=env, capture_output=True, encoding="utf-8")
        assert "completed" in s.stdout

        rb = subprocess.run([*KODEX, "rollback", "-y", "-C", str(repo)], env=env, capture_output=True, encoding="utf-8")
        assert rb.returncode == 0 and "calc/ops.py" in rb.stdout
        assert "# BUG" in (repo / "calc/ops.py").read_text()
    finally:
        mock.terminate()


def test_json_mode_and_noninteractive_denial(tmp_path, env, repo, kodex_home):
    script = [{"tool_calls": [{"name": "run_command", "arguments": {"command": "curl http://example.com"}}]},
              {"text": "Could not fetch; network is not permitted."}]
    mock, port = start_mock(tmp_path, env, script)
    try:
        write_config(kodex_home, port)
        r = subprocess.run([*KODEX, "--json", "fetch example.com", "-C", str(repo)], env=env, capture_output=True,
                           encoding="utf-8", timeout=60)
        events = [json.loads(l) for l in r.stdout.splitlines()]
        types = [e["type"] for e in events]
        assert "approval.requested" in types and "summary" in types
        result = next(e for e in events if e["type"] == "tool.result")
        assert not result["data"]["ok"] and "denied" in result["data"]["content"]
        assert r.returncode == 0
    finally:
        mock.terminate()


def test_validation_failure_exit_code(tmp_path, env, repo, kodex_home):
    script = [{"tool_calls": [{"name": "run_command", "arguments": {"command": f"{sys.executable} -m pytest -q -p no:cacheprovider"}}]},
              {"text": "Tests fail."}]
    mock, port = start_mock(tmp_path, env, script)
    try:
        write_config(kodex_home, port)
        r = subprocess.run([*KODEX, "-p", "run tests", "-C", str(repo)], env=env, capture_output=True, encoding="utf-8",
                           timeout=60)
        assert r.returncode == 3, r.stderr
        assert "validation FAILED" in r.stderr
    finally:
        mock.terminate()


def test_sessions_and_diagnostics_export(tmp_path, env, repo, kodex_home):
    env = {**env, "PYTHONIOENCODING": "utf-8"}  # CLI glyphs (●, ✔) on Windows cp1252 pipes
    import zipfile
    from kodex.sessions.store import SessionStore
    mock, port = start_mock(tmp_path, env, FIX_SCRIPT)
    try:
        write_config(kodex_home, port)
        r = subprocess.run([*KODEX, "-p", "Fix the failing test", "-C", str(repo)], env=env, capture_output=True,
                           encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
    finally:
        mock.terminate()
    sid = SessionStore(kodex_home / "kodex.db").list_sessions(str(repo.resolve()), limit=1)[0].id

    show = subprocess.run([*KODEX, "sessions", "show", sid], env=env, capture_output=True, encoding="utf-8")
    assert show.returncode == 0 and f"usage: {len(FIX_SCRIPT)} request(s)" in show.stdout

    out = tmp_path / "s.json"
    ex = subprocess.run([*KODEX, "sessions", "export", sid, "-o", str(out)], env=env, capture_output=True, encoding="utf-8")
    assert ex.returncode == 0, ex.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["usage"]["requests"] == len(FIX_SCRIPT)

    zpath = tmp_path / "diag.zip"
    d = subprocess.run([*KODEX, "diagnostics", "export", "-o", str(zpath), "-C", str(repo)], env=env,
                       capture_output=True, encoding="utf-8")
    assert d.returncode == 0, d.stderr
    assert "environment.json" in d.stdout and "Nothing was uploaded" in d.stdout
    with zipfile.ZipFile(zpath) as zf:
        assert f"sessions/{sid}.json" in zf.namelist()
        env_info = json.loads(zf.read("environment.json"))
        assert any(c["name"] == "config" and c["ok"] for c in env_info["checks"])


def test_models_test_command(tmp_path, env, kodex_home):
    script = [{"text": "pong"}, {"text": "1 2 3 4 5"},
              {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Paris"}}]}, {"text": '{"ok": true}'}]
    mock, port = start_mock(tmp_path, env, script)
    try:
        write_config(kodex_home, port)
        r = subprocess.run([*KODEX, "models", "test"], env=env, capture_output=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Usable for agent tasks" in r.stdout
    finally:
        mock.terminate()


def test_config_rejects_inline_secret(env, kodex_home):
    (kodex_home / "config.yaml").write_text("providers:\n  - id: x\n    base_url: http://h/v1\n    api_key: sk-abc\n")
    r = subprocess.run([*KODEX, "config", "validate"], env=env, capture_output=True, encoding="utf-8")
    assert r.returncode == 1 and "inline secret" in r.stderr


def test_no_model_configured_message(env, repo):
    r = subprocess.run([*KODEX, "-p", "hi", "-C", str(repo)], env=env, capture_output=True, encoding="utf-8")
    assert r.returncode == 1 and "kodex models add" in r.stderr


def test_serve_sse_end_to_end(tmp_path, env, repo, kodex_home):
    mock, mport = start_mock(tmp_path, env, [
        {"tool_calls": [{"name": "list_dir", "arguments": {}}]}, {"text": "Two packages: calc and tests."}])
    port = free_port()
    env = {**env, "KODEX_API_TOKEN": "tok-123"}
    write_config(kodex_home, mport)
    # Shut down the way the desktop app does (closing stdin): terminate() is a hard kill on Windows, which would
    # skip the runtime.json cleanup this test checks.
    server = subprocess.Popen([*KODEX, "serve", "--port", str(port), "--exit-with-stdin"], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8")
    try:
        wait_port(port)
        runtime = json.loads((kodex_home / "runtime.json").read_text())
        assert runtime["token"] == "tok-123"
        if os.name != "nt":  # NTFS has no POSIX modes; the file lives in the user's profile there
            assert oct((kodex_home / "runtime.json").stat().st_mode)[-3:] == "600"
        base = f"http://127.0.0.1:{port}"
        h = {"Authorization": "Bearer tok-123"}
        with httpx.Client(base_url=base, headers=h, timeout=20, trust_env=False) as c:
            sid = c.post("/api/sessions", json={"project_path": str(repo)}).json()["id"]
            seen = []
            with c.stream("GET", f"/api/sessions/{sid}/events", params={"token": "tok-123"}, headers={}) as stream:
                assert c.post(f"/api/sessions/{sid}/messages", json={"prompt": "describe layout"}).status_code == 202
                for line in stream.iter_lines():
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        seen.append(ev["type"])
                        if ev["type"] == "turn.completed":
                            break
            assert {"turn.started", "message.delta", "tool.call", "tool.result", "summary"} <= set(seen)
            detail = c.get(f"/api/sessions/{sid}").json()
            assert detail["last_result"]["text"] == "Two packages: calc and tests."
    finally:
        server.stdin.close()
        try:
            server.wait(15)
        except subprocess.TimeoutExpired:
            server.kill()
            raise
        mock.terminate()
    assert not (kodex_home / "runtime.json").exists()


def test_serve_as_desktop_backend_does_not_hang(env, repo, kodex_home):
    """The desktop shell starts `serve --exit-with-stdin` with stdin as an open pipe. Subprocesses (git, rg) must not
    inherit it: on Windows that blocked behind the parent-watch thread's pending read and hung /api/projects/info."""
    port = free_port()
    server = subprocess.Popen([*KODEX, "serve", "--host", "127.0.0.1", "--port", str(port), "--exit-with-stdin"],
                              env={**env, "KODEX_API_TOKEN": "tok"}, stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(port)
        c = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": "Bearer tok"}, timeout=20)
        info = c.get("/api/projects/info", params={"path": str(repo)})
        assert info.status_code == 200 and info.json()["git"]["is_repo"]
        assert c.get("/api/sessions", params={"project_path": str(repo)}).status_code == 200
        server.stdin.close()  # the desktop app exiting
        assert server.wait(timeout=20) == 0
        assert not (kodex_home / "runtime.json").exists()
    finally:
        if server.poll() is None:
            server.kill()
