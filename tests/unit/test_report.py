"""Usage aggregation (LLM-12) and redacted export bundles (§13)."""

import json
import zipfile

from kodex.security.redaction import Redactor
from kodex.sessions.report import diagnostics_bundle, session_bundle, usage_summary
from kodex.sessions.store import SessionStore
from tests.conftest import make_config


def _resp(model, seconds, usage=None, task_id=None):
    data = {"model": model, "finish_reason": "stop", "seconds": seconds, "usage": usage, "tool_calls": 0}
    if task_id:
        data["task_id"] = task_id
    return {"type": "model.response", "data": data}


def test_usage_summary_totals_per_model_task_and_missing_usage():
    events = [
        _resp("mock/mock-coder", 1.5, {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}),
        _resp("mock/mock-coder", 0.5, {"prompt_tokens": 50, "completion_tokens": 10}, task_id="t1"),
        _resp("mock/mock-coder", 0.25, None, task_id="t1"),
        {"type": "tool.call", "data": {"tool": "read_file"}},
    ]
    u = usage_summary(events)
    assert (u["requests"], u["prompt_tokens"], u["completion_tokens"], u["total_tokens"]) == (3, 150, 30, 180)
    assert u["requests_without_usage"] == 1 and u["model_seconds"] == 2.25
    assert u["by_task"]["t1"]["requests"] == 2 and u["by_task"]["t1"]["total_tokens"] == 60
    assert u["estimated_cost"] is None and u["cost_complete"] is False


def test_usage_cost_estimate_only_for_priced_models():
    cfg = make_config()
    cfg.providers[0].models[0].cost_per_1k_input = 1.0
    cfg.providers[0].models[0].cost_per_1k_output = 2.0
    events = [_resp("mock/mock-coder", 1, {"prompt_tokens": 1000, "completion_tokens": 500}),
              _resp("other/unknown", 1, {"prompt_tokens": 10, "completion_tokens": 10})]
    u = usage_summary(events, cfg)
    assert u["by_model"]["mock/mock-coder"]["estimated_cost"] == 2.0
    assert u["by_model"]["other/unknown"]["estimated_cost"] is None
    assert u["estimated_cost"] == 2.0 and u["cost_complete"] is False


def _store_with_session(tmp_path):
    store = SessionStore(tmp_path / "k.db")
    rec = store.create_session(str(tmp_path), model="mock/mock-coder", role="orchestrator", permission_profile="ask")
    store.append_event(rec.id, "turn.started", {"prompt": "fix it, key sk-abcdefghijklmnopqrstuvwxyz123"})
    store.append_event(rec.id, "model.response", _resp("mock/mock-coder", 1,
                                                       {"prompt_tokens": 7, "completion_tokens": 3})["data"])
    return store, store.get_session(rec.id)


def test_session_bundle_omits_content_by_default(tmp_path):
    store, rec = _store_with_session(tmp_path)
    b = session_bundle(store, rec, make_config())
    started = next(e for e in b["events"] if e["type"] == "turn.started")
    assert started["data"]["prompt"].startswith("[omitted:")
    assert b["transcript"] == "omitted" and b["usage"]["total_tokens"] == 10
    full = session_bundle(store, rec, make_config(), include_transcript=True)
    assert "sk-abc" in json.dumps(full)  # caller is responsible for redaction


def test_diagnostics_bundle_is_redacted_zip(tmp_path):
    store, rec = _store_with_session(tmp_path)
    out = tmp_path / "diag.zip"
    names = diagnostics_bundle(out, cfg=make_config(), store=store, redact=Redactor(["topsecretvalue"]),
                               checks=[{"ok": True, "name": "git", "detail": "topsecretvalue"}],
                               project=str(tmp_path), include_transcript=True)
    assert {"environment.json", "config.json", "sessions.json", f"sessions/{rec.id}.json"} <= set(names)
    with zipfile.ZipFile(out) as zf:
        blob = "".join(zf.read(n).decode() for n in zf.namelist())
    assert "topsecretvalue" not in blob and "sk-abcdefghijklmnop" not in blob
    assert "[REDACTED" in blob
