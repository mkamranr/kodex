from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from kodex.config.models import KodexConfig, PermissionProfile
from kodex.llm_gateway.gateway import ModelGateway
from kodex.runtime.approvals import approve_all
from kodex.runtime.engine import KodexRuntime
from kodex.sessions.store import SessionStore
from kodex.testing.mock_server import MockState, create_app


@pytest.fixture(autouse=True)
def kodex_home(tmp_path, monkeypatch):
    home = tmp_path / "kodex-home"
    home.mkdir()
    monkeypatch.setenv("KODEX_HOME", str(home))
    monkeypatch.setenv("KODEX_POLICY_FILE", str(tmp_path / "no-admin-policy.yaml"))  # never the machine policy
    for var in ("KODEX_MODEL", "KODEX_PERMISSION"):
        monkeypatch.delenv(var, raising=False)
    return home


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    (root / "calc").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "calc" / "__init__.py").write_text("")
    (root / "calc" / "ops.py").write_text(textwrap.dedent('''\
        def add(a, b):
            return a + b


        def sub(a, b):
            return a + b  # BUG
        '''))
    (root / "tests" / "test_ops.py").write_text(textwrap.dedent('''\
        from calc.ops import add, sub


        def test_add():
            assert add(2, 3) == 5


        def test_sub():
            assert sub(5, 3) == 2
        '''))
    (root / "pyproject.toml").write_text('[project]\nname = "calc"\nversion = "0.1.0"\n')
    (root / ".gitignore").write_text("*.log\n")
    (root / ".env").write_text("API_TOKEN=supersecretvalue123\n")
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def make_config(profile: str = "auto", **execution) -> KodexConfig:
    cfg = KodexConfig.model_validate({
        "default_model": "mock-coder",
        "providers": [{"id": "mock", "base_url": "http://mock.local/v1", "max_retries": 2,
                       "models": [{"id": "mock-coder", "model_name": "mock-coder", "context_window": 32768,
                                   "max_output_tokens": 2048}]}],
        "execution": {"permission_profile": profile, "allow_root": True, **execution},
    })
    cfg.project.test_command = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    return cfg


class Harness:
    def __init__(self, tmp_path: Path, script: list[dict], profile: str = "auto", approver=approve_all, **execution):
        self.state = MockState(script=list(script))
        self.app = create_app(self.state)
        self.config = make_config(profile, **execution)
        self.db = tmp_path / "kodex-home" / "kodex.db"
        self.store = SessionStore(self.db)
        self.gateway = ModelGateway(self.config, transport=httpx.ASGITransport(app=self.app))
        self.runtime = KodexRuntime(self.config, self.store, self.gateway)
        self.approver = approver
        self.events = []

    def session(self, repo: Path, **kw):
        s = self.runtime.open_session(repo, approver=self.approver, **kw)
        s.bus.subscribe(lambda ev: self.events.append(ev))
        return s

    def event_types(self):
        return [e.type.value for e in self.events]


@pytest.fixture
def harness(tmp_path):
    def make(script, **kw) -> Harness:
        return Harness(tmp_path, script, **kw)
    return make
