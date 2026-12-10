import pytest
import yaml

from kodex.config.loader import load_config, secret_values
from kodex.config.models import PermissionProfile
from kodex.llm_gateway.types import ChatMessage, ToolCall
from kodex.runtime.budget import ELIDED, fit_history, repair_transcript
from kodex.shared.errors import ConfigError

USER = {
    "default_model": "a",
    "providers": [{"id": "p", "base_url": "http://h:8000/v1/", "api_key_env": "MY_KEY",
                   "headers": {"X-Tenant": "${TENANT_TOKEN}"},
                   "models": [{"id": "a", "model_name": "org/model-a"}, {"id": "b", "model_name": "org/model-b"}]}],
    "agent_routes": {"reviewer": "b"},
    "execution": {"permission_profile": "auto"},
}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


def test_user_config_and_routes(kodex_home):
    write(kodex_home / "config.yaml", USER)
    cfg = load_config()
    assert cfg.providers[0].base_url == "http://h:8000/v1"
    assert cfg.model_for_role("reviewer") == "b" and cfg.model_for_role("implementer") == "a"
    assert cfg.find_model("p/b")[1].model_name == "org/model-b"
    assert cfg.find_model("org/model-a")[1].id == "a"
    with pytest.raises(KeyError):
        cfg.find_model("nope")


def test_project_config_can_only_tighten(kodex_home, tmp_path):
    write(kodex_home / "config.yaml", USER)
    ws = tmp_path / "ws"
    write(ws / ".kodex" / "config.yaml", {"permission_profile": "read-only", "test_command": "make test",
                                          "denied_commands": ["make deploy"]})
    cfg = load_config(ws)
    assert cfg.execution.permission_profile == PermissionProfile.READ_ONLY
    assert cfg.project.test_command == "make test" and "make deploy" in cfg.execution.denied_commands

    write(ws / ".kodex" / "config.yaml", {"permission_profile": "auto"})
    write(kodex_home / "config.yaml", {**USER, "execution": {"permission_profile": "ask"}})
    assert load_config(ws).execution.permission_profile == PermissionProfile.ASK  # not loosened


def test_project_config_cannot_set_providers_or_trust(kodex_home, tmp_path):
    ws = tmp_path / "ws"
    write(ws / ".kodex" / "config.yaml", {"trusted_commands": ["rm"]})
    with pytest.raises(ConfigError, match="project config may only set"):
        load_config(ws)


def test_unknown_keys_and_inline_secrets_rejected(kodex_home):
    write(kodex_home / "config.yaml", {**USER, "colour": "blue"})
    with pytest.raises(ConfigError, match="colour"):
        load_config()
    bad = {**USER, "providers": [{**USER["providers"][0], "token": "abc123"}]}
    write(kodex_home / "config.yaml", bad)
    with pytest.raises(ConfigError, match="inline secret"):
        load_config()


def test_env_and_cli_overrides(kodex_home, monkeypatch):
    write(kodex_home / "config.yaml", USER)
    monkeypatch.setenv("KODEX_PERMISSION", "read-only")
    assert load_config().execution.permission_profile == PermissionProfile.READ_ONLY
    assert load_config(permission="ask").execution.permission_profile == PermissionProfile.ASK
    assert load_config(model="b").default_model == "b"
    with pytest.raises(ConfigError):
        load_config(permission="yolo")


def test_secret_values_collected(kodex_home, monkeypatch):
    write(kodex_home / "config.yaml", USER)
    monkeypatch.setenv("MY_KEY", "key-1234567")
    monkeypatch.setenv("TENANT_TOKEN", "tenant-99999")
    assert set(secret_values(load_config())) == {"key-1234567", "tenant-99999"}


def _conv(n_steps, size=4000):
    msgs = [ChatMessage("user", "do the thing")]
    for i in range(n_steps):
        msgs.append(ChatMessage("assistant", None, [ToolCall(f"c{i}", "read_file", "{}")]))
        msgs.append(ChatMessage("tool", "x" * size, tool_call_id=f"c{i}", name="read_file"))
    return msgs


def test_fit_history_elides_old_tool_output_first():
    msgs = _conv(20)
    fitted, stats = fit_history(msgs, budget=12_000)
    assert stats["elided_tool_results"] > 0 and stats["dropped_messages"] == 0
    assert fitted[0].content == "do the thing"
    assert fitted[-1].content == "x" * 4000  # most recent output intact
    assert sum(1 for m in fitted if m.content == ELIDED) == stats["elided_tool_results"]


def test_fit_history_drops_old_units_but_keeps_request_and_pairs():
    msgs = _conv(5) + [ChatMessage("assistant", "summary")] + [ChatMessage("user", "next task")] + _conv(30)[1:]
    fitted, stats = fit_history(msgs, budget=9_000)
    assert stats["dropped_messages"] > 0
    assert fitted[0].role == "user" and "omitted" in fitted[0].content
    ids_called = {t.id for m in fitted if m.role == "assistant" for t in m.tool_calls}
    ids_answered = {m.tool_call_id for m in fitted if m.role == "tool"}
    assert ids_called == ids_answered
    assert any(m.content == "next task" for m in fitted)


def test_repair_transcript():
    msgs = [ChatMessage("user", "x"), ChatMessage("assistant", None, [ToolCall("a", "t", "{}"), ToolCall("b", "t", "{}")]),
            ChatMessage("tool", "ok", tool_call_id="a", name="t"), ChatMessage("user", "y")]
    fixed = repair_transcript(msgs)
    assert [m.role for m in fixed] == ["user", "assistant", "tool", "tool", "user"]
    assert fixed[3].tool_call_id == "b" and "interrupted" in fixed[3].content


def test_add_model_keeps_one_provider_per_protocol(kodex_home):
    from kodex.config.loader import add_model_to_user_config
    url = "http://127.0.0.1:8000/v1"
    add_model_to_user_config(base_url=url, model_name="org/coder", model_id="chat")
    add_model_to_user_config(base_url=url, model_name="org/coder", model_id="msgs", protocol="anthropic-messages")
    add_model_to_user_config(base_url=url, model_name="org/coder-2", model_id="chat2")  # joins the chat provider
    cfg = load_config(None)
    by_protocol = {p.protocol: [m.id for m in p.models] for p in cfg.providers}
    assert by_protocol == {"openai-chat-completions": ["chat", "chat2"], "anthropic-messages": ["msgs"]}
    with pytest.raises(ConfigError):
        add_model_to_user_config(base_url=url, model_name="x", model_id="bad", protocol="nope")
