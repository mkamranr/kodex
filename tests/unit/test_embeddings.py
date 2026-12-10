"""CTX-07: optional semantic search through a local /v1/embeddings endpoint."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import textwrap

import httpx
import pytest
import yaml

from kodex.config.loader import load_config, user_config_path
from kodex.config.models import EmbeddingsConfig, KodexConfig
from kodex.context.embeddings import SemanticSearch, chunk_text, vector_path
from kodex.context.ignore import IgnoreRules
from kodex.context.scanner import RepoScanner
from kodex.security.redaction import Redactor
from kodex.testing.mock_server import MockState, create_app
from tests.conftest import make_config

EMB = {"enabled": True, "provider": "mock", "model": "embed-small", "chunk_lines": 20, "overlap_lines": 5}


@pytest.fixture
def code(repo):
    (repo / "auth").mkdir()
    (repo / "auth" / "passwords.py").write_text(textwrap.dedent('''\
        import hashlib


        def hash_password(password, salt):
            """Hash a user password with a salt before storing it."""
            return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000)


        GITHUB = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        '''))
    (repo / "net").mkdir()
    (repo / "net" / "retry.py").write_text(textwrap.dedent('''\
        import time


        def retry_request(send, attempts=3):
            """Retry an http request with exponential backoff."""
            for i in range(attempts):
                try:
                    return send()
                except ConnectionError:
                    time.sleep(2 ** i)
        '''))
    (repo / "build.log").write_text("password hashing salt " * 50)  # ignored by .gitignore
    return repo


def config(**emb) -> KodexConfig:
    cfg = make_config("auto")
    cfg.context.embeddings = EmbeddingsConfig(**{**EMB, **emb})
    return cfg


def semantic(root, cfg, state: MockState) -> SemanticSearch:
    rules = IgnoreRules(root, cfg.context.extra_ignore)
    return SemanticSearch(root, RepoScanner(root, rules), cfg, transport=httpx.ASGITransport(app=create_app(state)),
                          redact=Redactor([]))


def test_chunk_text_windows():
    text = "\n".join(f"line {i}" for i in range(1, 46))
    chunks = chunk_text(text, 20, 5)
    assert [(s, e) for s, e, _ in chunks] == [(1, 20), (16, 35), (31, 45)]
    assert chunk_text("\n\n\n", 20, 5) == []
    assert chunk_text("one line", 20, 5) == [(1, 1, "one line")]


def test_config_requires_an_endpoint(kodex_home, monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="needs provider and model"):
        EmbeddingsConfig(enabled=True)
    with pytest.raises(ValueError, match="overlap_lines"):
        EmbeddingsConfig(chunk_lines=20, overlap_lines=20)
    base = {"providers": [{"id": "local", "base_url": "http://gpu.internal:8000/v1", "models": [{"id": "c", "model_name": "c"}]}]}
    with pytest.raises(ValueError, match="not a configured provider"):
        KodexConfig.model_validate({**base, "context": {"embeddings": {**EMB, "provider": "nope"}}})
    cfg = KodexConfig.model_validate({**base, "context": {"embeddings": {**EMB, "provider": "local"}}})
    assert cfg.embeddings_provider().id == "local"
    assert KodexConfig().embeddings_provider() is None  # off by default

    # An admin policy that removes the provider turns semantic search off rather than failing.
    user_config_path().write_text(yaml.safe_dump({**base, "context": {"embeddings": {**EMB, "provider": "local"}}}))
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"allowed_model_hosts": ["*.corp.example"]}))
    monkeypatch.setenv("KODEX_POLICY_FILE", str(policy))
    cfg = load_config(None)
    assert cfg.embeddings_provider() is None and "semantic search disabled" in " ".join(cfg.admin["notes"])


def test_index_is_incremental_redacted_and_holds_no_code(code):
    state = MockState()
    sem = semantic(code, config(), state)
    try:
        r = asyncio.run(sem.refresh())
        assert r["updated"] >= 4 and r["chunks"] >= 4
        sent = json.dumps([x["input"] for x in state.embedding_requests])
        assert "hash_password" in sent and "build.log" not in sent      # ignored file not embedded
        assert "supersecretvalue123" not in sent and ".env" not in sent  # secret file not embedded
        assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in sent      # redacted before it leaves
        assert {x["model"] for x in state.embedding_requests} == {"embed-small"}
        assert max(x["count"] for x in state.embedding_requests) <= 32  # batch_size

        assert asyncio.run(sem.refresh())["updated"] == 0  # nothing changed
        (code / "net" / "retry.py").write_text((code / "net" / "retry.py").read_text() + "\n# jitter\n")
        assert asyncio.run(sem.refresh(rescan=True))["updated"] == 1

        st = sem.index.stats()
        assert st["dims"] == 64 and st["model"] == "embed-small" and st["files"] >= 4
    finally:
        sem.close()
    db = sqlite3.connect(vector_path(code))
    dump = "\n".join(db.iterdump())
    db.close()
    assert "hash_password" not in dump and "retry_request" not in dump  # vectors and line ranges only


def test_search_ranks_by_meaning_and_filters_paths(code):
    state = MockState()
    sem = semantic(code, config(), state)
    try:
        hits, _ = asyncio.run(sem.search("hash the user password with salt", limit=3))
        assert hits[0]["path"] == "auth/passwords.py" and hits[0]["start"] == 1
        hits, _ = asyncio.run(sem.search("retry http request backoff", limit=3))
        assert hits[0]["path"] == "net/retry.py"
        hits, _ = asyncio.run(sem.search("hash the user password", limit=5, path="net"))
        assert hits and all(h["path"].startswith("net/") for h in hits)
    finally:
        sem.close()

    # Switching models rebuilds the store: vectors from different models are not comparable.
    sem = semantic(code, config(model="embed-large"), state)
    try:
        r = asyncio.run(sem.refresh())
        assert r["updated"] >= 4 and sem.index.stats()["model"] == "embed-large"
    finally:
        sem.close()


def test_agent_tool_only_when_enabled(harness, code):
    script = [{"tool_calls": [{"name": "semantic_search", "arguments": {"query": "hash the user password with salt"}}]},
              {"text": "In auth/passwords.py."}]
    h = harness(script)
    h.config.context.embeddings = EmbeddingsConfig(**EMB)
    s = h.session(code)
    res = asyncio.run(s.run("Where do we hash passwords?"))
    assert res.status == "completed", res.error
    out = next(e for e in h.events if e.type.value == "tool.result")
    assert out.data["ok"] and out.data["content"].splitlines()[1].startswith("auth/passwords.py:1-")
    assert "def hash_password" in out.data["content"]  # snippet read from the workspace
    tools = [t["function"]["name"] for t in h.state.requests[0]["tools"]]
    assert "semantic_search" in tools and "search" in tools

    h2 = harness([{"text": "ok"}])
    asyncio.run(h2.session(code).run("hi"))
    assert "semantic_search" not in [t["function"]["name"] for t in h2.state.requests[0]["tools"]]


def test_embedding_failure_falls_back_to_lexical(harness, code):
    script = [{"tool_calls": [{"name": "semantic_search", "arguments": {"query": "password hashing"}}]},
              {"text": "Used search instead."}]
    h = harness(script)
    h.config.context.embeddings = EmbeddingsConfig(**EMB)
    h.state.embedding_error = 503
    s = h.session(code)
    res = asyncio.run(s.run("find hashing"))
    assert res.status == "completed"
    out = next(e for e in h.events if e.type.value == "tool.result")
    assert out.data["ok"] is False and "Use search instead" in out.data["content"]


async def test_index_endpoints_report_and_rebuild_embeddings(tmp_path, code):
    from kodex.llm_gateway.gateway import ModelGateway
    from kodex.server.app import ServerState, create_app as server_app
    from kodex.sessions.store import SessionStore
    state = MockState()
    srv = ServerState("tok", SessionStore(tmp_path / "kodex-home" / "kodex.db"), config_loader=lambda ws: config(),
                      gateway_factory=lambda cfg: ModelGateway(cfg, transport=httpx.ASGITransport(app=create_app(state))))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server_app(srv)), base_url="http://127.0.0.1:8484",
                               headers={"Authorization": "Bearer tok"})
    info = (await client.get("/api/index", params={"project_path": str(code)})).json()
    assert info["embeddings"] == {"enabled": True, "provider": "mock", "model": "embed-small", "stats": None}
    r = (await client.post("/api/index/rebuild", json={"project_path": str(code), "embeddings": True})).json()
    assert r["result"]["embeddings"]["updated"] >= 4
    assert r["embeddings"]["stats"]["chunks"] >= 4
