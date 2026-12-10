"""Phase 4G: admin policy, config sync, TLS serve options, metrics export, editable settings, signed bundles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from kodex.config.loader import (cap_profile, load_config, merge_bundle, read_bundle, update_user_config,
                                 user_config_path)
from kodex.config.models import PermissionProfile
from kodex.server.app import ServerState, check_serve_options, create_app
from kodex.sessions.report import metrics_summary
from kodex.sessions.store import SessionStore
from kodex.shared.errors import ConfigError

ROOT = Path(__file__).resolve().parents[2]

USER = {
    "default_model": "coder",
    "providers": [
        {"id": "local", "base_url": "http://gpu.internal:8000/v1", "models": [{"id": "coder", "model_name": "q"}]},
        {"id": "cloud", "base_url": "https://api.example.com/v1", "models": [{"id": "big", "model_name": "b"}]},
    ],
    "agent_routes": {"reviewer": "big"},
    "execution": {"permission_profile": "auto", "trusted_commands": ["npm test"], "allow_root": True},
    "privacy": {"external_network": "ask", "allowed_hosts": ["docs.python.org", "evil.example.org"]},
    "mcp_servers": [{"id": "jira", "command": "jira-mcp"}, {"id": "files", "command": "files-mcp"}],
}


def write_user(data: dict) -> Path:
    p = user_config_path()
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "policy.yaml"
    monkeypatch.setenv("KODEX_POLICY_FILE", str(path))

    def write(data: dict) -> Path:
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path
    return write


# ----------------------------------------------------------------------------------------------- admin policy

def test_admin_policy_tightens_every_source(policy, tmp_path):
    write_user(USER)
    policy({"max_permission_profile": "ask", "denied_commands": ["curl"], "allow_trusted_commands": False,
            "forbid_root": True, "allowed_hosts": ["*.python.org"], "allowed_mcp_servers": ["files"],
            "allowed_model_hosts": ["*.internal"], "project_skills": False, "disabled_skills": ["code-review"]})
    cfg = load_config(None)
    ex = cfg.execution
    assert ex.permission_profile == PermissionProfile.ASK
    assert "curl" in ex.denied_commands and ex.trusted_commands == [] and ex.allow_root is False
    assert cfg.privacy.allowed_hosts == ["docs.python.org"]
    assert [s.id for s in cfg.mcp_servers] == ["files"]
    assert [p.id for p in cfg.providers] == ["local"]
    assert "reviewer" not in cfg.agent_routes  # routed to a removed provider
    assert cfg.skills.project_skills is False and "code-review" in cfg.skills.disabled
    assert cfg.admin and cfg.admin["path"].endswith("policy.yaml")
    notes = " ".join(cfg.admin["notes"])
    assert "limited to ask" in notes and "jira" in notes and "cloud" in notes

    # The environment and CLI flags cannot loosen it either.
    assert load_config(None, permission="auto").execution.permission_profile == PermissionProfile.ASK
    assert cap_profile(cfg, PermissionProfile.AUTO) == PermissionProfile.ASK


def test_project_config_cannot_undo_admin_policy(policy, repo):
    write_user(USER)
    policy({"external_network": "disabled", "denied_commands": ["rm -rf"]})
    (repo / ".kodex").mkdir()
    (repo / ".kodex" / "config.yaml").write_text("denied_commands: [docker]\n")
    cfg = load_config(repo)
    assert cfg.privacy.external_network == "disabled"
    assert {"rm -rf", "docker"} <= set(cfg.execution.denied_commands)


def test_admin_policy_requires_container(policy):
    write_user(USER)
    policy({"require_container": True})
    with pytest.raises(ConfigError, match="requires container execution"):
        load_config(None)
    policy({"require_container": True, "container_image": "python:3.12-slim"})
    cfg = load_config(None)
    assert cfg.execution.sandbox == "container" and cfg.execution.container.image == "python:3.12-slim"


def test_invalid_admin_policy_fails_closed(policy):
    write_user(USER)
    policy({"max_permission_profile": "anything-goes"})
    with pytest.raises(ConfigError, match="admin policy"):
        load_config(None)
    policy({"unknown_rule": True})
    with pytest.raises(ConfigError):
        load_config(None)


def test_session_cannot_exceed_admin_cap(policy, repo):
    from kodex.runtime.engine import KodexRuntime
    write_user(USER)
    policy({"max_permission_profile": "read-only"})
    cfg = load_config(repo)
    s = KodexRuntime(cfg, SessionStore(":memory:")).open_session(repo)
    with pytest.raises(ValueError, match="administrator"):
        s.set_permission_profile(PermissionProfile.AUTO)
    s.set_permission_profile(PermissionProfile.READ_ONLY)


# ---------------------------------------------------------------------------------------------- serve options

def test_serve_options_require_tls_for_remote(tmp_path):
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x")
    key.write_text("y")
    ok = dict(tls_cert=None, tls_key=None, insecure=False)
    assert check_serve_options("127.0.0.1", allow_remote=False, **ok) is None
    assert "allow-remote" in check_serve_options("0.0.0.0", allow_remote=False, **ok)
    assert "without TLS" in check_serve_options("0.0.0.0", allow_remote=True, **ok)
    assert check_serve_options("0.0.0.0", allow_remote=True, tls_cert=cert, tls_key=key, insecure=False) is None
    assert check_serve_options("0.0.0.0", allow_remote=True, tls_cert=None, tls_key=None, insecure=True) is None
    assert "together" in check_serve_options("127.0.0.1", allow_remote=False, tls_cert=cert, tls_key=None, insecure=False)
    assert "not found" in check_serve_options("127.0.0.1", allow_remote=False, tls_cert=cert,
                                              tls_key=tmp_path / "missing.pem", insecure=False)


# ------------------------------------------------------------------------------------------------ config sync

BUNDLE = {"providers": [{"id": "team", "base_url": "http://llm.corp:8000/v1",
                         "api_key_env": "CORP_LLM_KEY", "models": [{"id": "corp-coder", "model_name": "c"}]}],
          "agent_routes": {"tester": "corp-coder"}, "default_model": "corp-coder"}


def test_read_bundle_accepts_only_model_settings(tmp_path):
    good = tmp_path / "team.yaml"
    good.write_text(yaml.safe_dump(BUNDLE))
    assert read_bundle(str(good))["providers"][0]["id"] == "team"
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({**BUNDLE, "execution": {"permission_profile": "auto"}}))
    with pytest.raises(ConfigError, match="may only contain"):
        read_bundle(str(bad))
    secret = tmp_path / "secret.yaml"
    secret.write_text(yaml.safe_dump({"providers": [{"id": "x", "base_url": "http://a/v1", "api_key": "sk-123",
                                                     "models": []}]}))
    with pytest.raises(ConfigError, match="inline secret"):
        read_bundle(str(secret))
    with pytest.raises(ConfigError, match="https"):
        read_bundle("http://config.corp/team.yaml")


def test_read_bundle_over_https():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/team.yaml":
            return httpx.Response(200, text=yaml.safe_dump(BUNDLE))
        return httpx.Response(404)
    t = httpx.MockTransport(handler)
    assert read_bundle("https://config.corp/team.yaml", transport=t)["default_model"] == "corp-coder"
    with pytest.raises(ConfigError, match="HTTP 404"):
        read_bundle("https://config.corp/missing.yaml", transport=t)


def test_merge_bundle_keeps_user_choices():
    merged, changes = merge_bundle(USER, BUNDLE)
    assert [p["id"] for p in merged["providers"]] == ["local", "cloud", "team"]
    assert merged["agent_routes"] == {"reviewer": "big", "tester": "corp-coder"}
    assert merged["default_model"] == "coder"  # not replaced without override_default
    assert any("add provider team" in c for c in changes)
    merged, changes = merge_bundle(USER, BUNDLE, override_default=True)
    assert merged["default_model"] == "corp-coder"
    again, changes = merge_bundle(merged, BUNDLE, override_default=True)
    assert changes == []


def test_config_sync_cli(tmp_path):
    from kodex.cli.main import app
    upath = write_user(USER)
    src = tmp_path / "team.yaml"
    src.write_text(yaml.safe_dump(BUNDLE))
    runner = CliRunner()
    r = runner.invoke(app, ["config", "sync", "--from", str(src), "--dry-run"])
    assert r.exit_code == 0 and "add provider team" in r.output
    assert "team" not in upath.read_text()
    r = runner.invoke(app, ["config", "sync", "--from", str(src)], input="n\n")
    assert r.exit_code == 1 and "team" not in upath.read_text()
    r = runner.invoke(app, ["config", "sync", "--from", str(src), "--yes"])
    assert r.exit_code == 0, r.output
    assert "corp-coder" in upath.read_text()
    assert upath.with_suffix(".yaml.bak").is_file()
    assert "Already up to date" in runner.invoke(app, ["config", "sync", "--from", str(src), "--yes"]).output


# -------------------------------------------------------------------------------------------------- metrics

def _seed(store: SessionStore, project: str = "/secret/project") -> str:
    rec = store.create_session(project, model="m", role="orchestrator", permission_profile="ask")
    sid = rec.id
    store.append_event(sid, "tool.result", {"name": "read_file", "ok": True, "content": "TOP SECRET CODE"})
    store.append_event(sid, "tool.result", {"name": "run_command", "ok": False})
    store.append_event(sid, "approval.requested", {"summary": "run rm"})
    store.append_event(sid, "approval.decided", {"choice": "deny"})
    store.append_event(sid, "policy.denied", {"summary": "rm -rf /", "reason": "denied"})
    store.append_event(sid, "model.response", {"model": "local/coder", "usage": {"prompt_tokens": 100,
                                                                                 "completion_tokens": 20}})
    store.append_event(sid, "summary", {"status": "completed", "validation_status": "passed",
                                        "text": "I changed /secret/project/app.py"})
    return sid


def test_metrics_summary_counts_without_content(tmp_path):
    store = SessionStore(tmp_path / "m.db")
    _seed(store)
    m = metrics_summary(store)
    assert m["tasks"] == {"total": 1, "by_status": {"completed": 1}, "completion_rate": 1.0}
    assert m["validation"] == {"passed": 1}
    assert m["approvals"]["requested"] == 1 and m["approvals"]["deny"] == 1 and m["policy_denials"] == 1
    assert m["tool_calls"]["total"] == 2 and m["tool_calls"]["failure_rate"] == 0.5
    assert m["model"]["total_tokens"] == 120
    text = json.dumps(m)
    for leaked in ("secret", "TOP SECRET", "app.py", "rm -rf"):
        assert leaked not in text
    assert metrics_summary(store, since=9e12)["tasks"]["total"] == 0


def test_metrics_export_cli(tmp_path, kodex_home):
    from kodex.cli.main import app
    store = SessionStore(kodex_home / "kodex.db")
    _seed(store)
    store.close()
    out = tmp_path / "metrics.json"
    r = CliRunner().invoke(app, ["metrics", "export", "-o", str(out)])
    assert r.exit_code == 0, r.output
    data = json.loads(out.read_text())
    assert data["kind"] == "kodex-metrics" and data["sessions"] == 1


# ------------------------------------------------------------------------------------- editable user settings

def test_update_user_config_validates_and_respects_policy(policy):
    upath = write_user(USER)
    path, changed = update_user_config({"permission_profile": "read-only", "trusted_commands": [" make test ", ""],
                                        "agent_routes": {"tester": "coder", "reviewer": None},
                                        "team": {"enabled": True, "agents": {"tester": {"max_steps": 12}}}})
    assert path == upath and set(changed) == {"permission_profile", "trusted_commands", "agent_routes", "team"}
    raw = yaml.safe_load(upath.read_text())
    assert raw["execution"]["permission_profile"] == "read-only"
    assert raw["execution"]["trusted_commands"] == ["make test"]
    assert raw["agent_routes"] == {"tester": "coder"}
    assert raw["team"] == {"enabled": True, "agents": {"tester": {"max_steps": 12}}}
    assert raw["providers"] == USER["providers"]  # untouched

    update_user_config({"team": {"agents": {"tester": None}}})
    assert yaml.safe_load(upath.read_text())["team"] == {"enabled": True, "agents": {}}

    for bad, err in [({"execution": {}}, ValueError), ({"agent_routes": {"tester": "nope"}}, KeyError),
                     ({"agent_routes": {"wizard": "coder"}}, ValueError), ({"permission_profile": "yolo"}, ValueError),
                     ({"team": {"max_tasks_per_delegation": 99}}, ConfigError)]:
        before = upath.read_text()
        with pytest.raises(err):
            update_user_config(bad)
        assert upath.read_text() == before

    policy({"max_permission_profile": "ask", "allow_trusted_commands": False})
    with pytest.raises(ValueError, match="admin policy"):
        update_user_config({"permission_profile": "auto"})
    with pytest.raises(ValueError, match="trusted commands"):
        update_user_config({"trusted_commands": ["npm test"]})
    update_user_config({"permission_profile": "ask", "trusted_commands": []})


@pytest.fixture
def server(tmp_path):
    state = ServerState("tok", SessionStore(tmp_path / "kodex-home" / "kodex.db"))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    return client, state


async def test_patch_config_endpoint(server, policy):
    client, _ = server
    write_user(USER)
    r = await client.patch("/api/config", json={"permission_profile": "ask", "denied_commands": ["docker"],
                                                "agent_routes": {"tester": "coder"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["permission_profile"] == "ask" and body["agent_routes"]["tester"] == "coder"
    assert "docker" in body["execution"]["denied_commands"]
    assert set(body["changed"]) == {"permission_profile", "denied_commands", "agent_routes"}

    assert (await client.patch("/api/config", json={"providers": []})).status_code == 400
    assert (await client.patch("/api/config", json={"agent_routes": {"tester": "nope"}})).status_code == 400

    policy({"max_permission_profile": "ask"})
    r = await client.patch("/api/config", json={"permission_profile": "auto"})
    assert r.status_code == 400 and "admin policy" in r.json()["detail"]
    cfg = (await client.get("/api/config")).json()
    assert cfg["admin_policy"]["policy"] == {"max_permission_profile": "ask"}
    assert (await client.patch("/api/config", json={}, headers={"Authorization": "Bearer wrong"})).status_code == 401


async def test_logs_endpoint(server, repo):
    client, state = server
    write_user(USER)
    rec = state.store.create_session(str(repo.resolve()), model="m", role="orchestrator", permission_profile="ask")
    state.store.append_event(rec.id, "warning", {"message": "Context trimmed to fit the model window"})
    state.store.append_event(rec.id, "policy.denied", {"summary": "Run: rm -rf /", "reason": "denied command"})
    state.store.append_event(rec.id, "tool.result", {"name": "read_file", "ok": True})
    other = state.store.create_session(str(repo.parent), model="m", role="orchestrator", permission_profile="ask")
    state.store.append_event(other.id, "error", {"message": "elsewhere"})

    data = (await client.get("/api/logs", params={"project_path": str(repo)})).json()
    names = {c["name"] for c in data["checks"]}
    assert {"python", "config", "sandbox", "network"} <= names
    assert [e["level"] for e in data["events"]] == ["denied", "warning"]
    assert data["events"][0]["message"] == "Run: rm -rf /: denied command"
    everything = (await client.get("/api/logs")).json()["events"]
    assert [e["message"] for e in everything][0] == "elsewhere" and len(everything) == 3


# -------------------------------------------------------------------------------------------- signed bundles

def _bash() -> str | None:
    if os.name == "nt":  # Git for Windows' bash (System32\bash.exe would be WSL, with different paths)
        git = shutil.which("git")
        for parent in Path(git).resolve().parents if git else []:
            if (parent / "bin" / "bash.exe").is_file():
                return str(parent / "bin" / "bash.exe")
        return None
    return shutil.which("bash")


@pytest.mark.skipif(not (_bash() and shutil.which("ssh-keygen") and (shutil.which("sha256sum") or shutil.which("shasum")
                                                                     or os.name == "nt")),
                    reason="needs bash, ssh-keygen and sha256sum")
def test_install_sh_rejects_tampered_or_unsigned_bundle(tmp_path):
    bash, keygen = _bash(), shutil.which("ssh-keygen")
    b = tmp_path / "bundle"
    (b / "wheels").mkdir(parents=True)
    shutil.copy(ROOT / "packaging" / "offline" / "install.sh", b / "install.sh")
    whl = b / "wheels" / "kodex-0-py3-none-any.whl"
    whl.write_bytes(b"wheel")
    import hashlib

    def resum() -> None:
        lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.name}\n" for p in sorted((b / "wheels").iterdir())]
        (b / "SHA256SUMS").write_text("".join(lines), newline="\n")

    def sign() -> None:
        (b / "SHA256SUMS.sig").unlink(missing_ok=True)
        subprocess.run([keygen, "-Y", "sign", "-q", "-f", str(tmp_path / "k"), "-n", "kodex-bundle",
                        str(b / "SHA256SUMS")], check=True, capture_output=True)

    def verify(*extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([bash, (b / "install.sh").as_posix(), "--verify-only", *extra],
                              capture_output=True, text=True)

    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "k")], check=True, capture_output=True)
    pub = (tmp_path / "k.pub").as_posix()
    resum()
    sign()
    assert verify("--pubkey", pub).returncode == 0

    whl.write_bytes(b"tampered")
    assert "checksum" in verify("--pubkey", pub).stderr  # signature still valid, checksum fails
    resum()
    assert "signature verification FAILED" in verify("--pubkey", pub).stderr  # re-summed without the key

    sign()
    (b / "wheels" / "extra-1-py3-none-any.whl").write_bytes(b"x")
    assert "not listed" in verify("--pubkey", pub).stderr
    (b / "wheels" / "extra-1-py3-none-any.whl").unlink()

    (b / "SHA256SUMS.sig").unlink()
    assert "not signed" in verify("--pubkey", pub).stderr
    assert "needs --pubkey" in verify("--require-signature").stderr
    assert verify().returncode == 0  # checksums only, as before
