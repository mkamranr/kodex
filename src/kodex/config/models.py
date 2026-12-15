"""Typed configuration. See docs/configuration.md for precedence rules."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


class Strict(BaseModel):
    # Unknown keys are reported instead of silently ignored (spec §11).
    model_config = ConfigDict(extra="forbid")


class PermissionProfile(str, Enum):
    READ_ONLY = "read-only"
    ASK = "ask"
    AUTO = "auto"  # "controlled autonomous"

    @property
    def rank(self) -> int:
        return {"read-only": 0, "ask": 1, "auto": 2}[self.value]

    @classmethod
    def parse(cls, value: str) -> "PermissionProfile":
        aliases = {"readonly": "read-only", "read_only": "read-only", "ro": "read-only",
                   "autonomous": "auto", "controlled-autonomous": "auto"}
        return cls(aliases.get(value.lower(), value.lower()))


class ToolCallMode(str, Enum):
    NATIVE = "native"  # OpenAI `tools` / `tool_calls`
    TEXT = "text"      # Kodex text protocol for models/servers without tool calling
    AUTO = "auto"      # native, falling back to parsing tool calls out of text


ThinkingLevel = Literal["default", "off", "low", "medium", "high"]


class ModelCapabilities(Strict):
    streaming: bool = True
    tools: bool = True
    parallel_tool_calls: bool = True
    json_mode: bool = False
    system_role: bool = True  # some chat templates reject a "system" role


class ModelConfig(Strict):
    id: str = Field(description="Kodex-local name used in routes and --model")
    model_name: str = Field(description="Model ID as exposed by the server")
    context_window: int = 32768
    max_output_tokens: int = 4096
    temperature: float | None = 0.2
    top_p: float | None = None
    tool_call_mode: ToolCallMode = ToolCallMode.AUTO
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    thinking: ThinkingLevel = Field(default="default", description=(
        "Reasoning control for thinking models: off disables thinking (chat_template_kwargs.enable_thinking=false), "
        "low/medium/high set reasoning effort, default sends nothing. extra_body overrides it."))
    extra_body: dict[str, Any] = Field(default_factory=dict, description="Merged into every request (e.g. vLLM chat_template_kwargs)")
    cost_per_1k_input: float | None = Field(default=None, ge=0, description="Optional, for local cost estimates only")
    cost_per_1k_output: float | None = Field(default=None, ge=0, description="Optional, for local cost estimates only")

    @field_validator("thinking", mode="before")
    @classmethod
    def _yaml_off(cls, v: Any) -> Any:
        # YAML 1.1 reads a bare `off` as false; accept it rather than rejecting `thinking: off`.
        return "off" if v is False else v

    @model_validator(mode="after")
    def _limits(self) -> "ModelConfig":
        if self.max_output_tokens >= self.context_window:
            raise ValueError(f"model {self.id}: max_output_tokens must be smaller than context_window")
        return self


ProtocolName = Literal["openai-chat-completions", "openai-responses", "anthropic-messages"]
PROTOCOLS: tuple[str, ...] = ("openai-chat-completions", "openai-responses", "anthropic-messages")


class ProviderConfig(Strict):
    id: str
    protocol: ProtocolName = "openai-chat-completions"
    base_url: str
    api_key_env: str | None = Field(default=None, description="Environment variable holding the API key")
    headers: dict[str, str] = Field(default_factory=dict, description="Values may reference ${ENV_VAR}")
    timeout_seconds: float = 180.0
    connect_timeout_seconds: float = 10.0
    verify_tls: bool = True
    ca_bundle: str | None = None
    max_retries: int = 2
    models: list[ModelConfig] = Field(default_factory=list)

    @field_validator("base_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        return v


class ContainerConfig(Strict):
    """Container execution for shell commands (TOOL-11). Used when execution.sandbox is 'container'."""
    runtime: str = Field(default="auto", description="auto (docker, then podman), docker, podman, or a path")
    image: str = Field(default="", description="Image with the project's toolchain, e.g. python:3.12-slim")
    network: Literal["none", "bridge"] = Field(default="none", description="none: no network inside the container")
    extra_mounts: list[str] = Field(default_factory=list,
                                    description="Additional host:container[:ro] mounts, e.g. a package cache")
    memory: str | None = Field(default=None, description="Memory limit, e.g. 4g")
    cpus: float | None = Field(default=None, gt=0)
    user: str | None = Field(default=None, description="--user value; default on POSIX is your uid:gid")
    workdir: str = Field(default="/work", pattern=r"^/[^:]*$", description="Where the workspace is mounted")


class ExecutionConfig(Strict):
    permission_profile: PermissionProfile = PermissionProfile.ASK
    workspace_only: bool = True
    shell: str | None = Field(default=None, description="Shell override, e.g. bash, pwsh, powershell, cmd")
    shell_timeout_seconds: float = 120.0
    max_output_chars: int = 30000
    max_parallel_agents: int = 2
    max_steps: int = 40
    max_consecutive_tool_errors: int = 5
    trusted_commands: list[str] = Field(default_factory=list, description="Command prefixes allowed without approval in 'ask'")
    denied_commands: list[str] = Field(default_factory=list, description="Command prefixes always denied")
    allow_root: bool = False
    plan_approval: bool = False
    pass_env: list[str] = Field(default_factory=list, description="Extra env vars exposed to shell commands")
    sandbox: Literal["native", "container"] = Field(
        default="native", description="native: run commands on this machine; container: inside execution.container")
    container: ContainerConfig = Field(default_factory=ContainerConfig)

    @model_validator(mode="after")
    def _container_needs_image(self) -> "ExecutionConfig":
        if self.sandbox == "container" and not self.container.image:
            raise ValueError("execution.sandbox is 'container' but execution.container.image is not set")
        return self


class EmbeddingsConfig(Strict):
    """Optional semantic search (CTX-07) through an OpenAI-compatible /v1/embeddings endpoint. Off by default;
    lexical search never depends on it."""
    enabled: bool = False
    provider: str | None = Field(default=None, description="Id of a configured provider whose base_url, key, "
                                 "headers and TLS settings are used for /embeddings")
    model: str | None = Field(default=None, description="Embedding model name sent to the endpoint")
    chunk_lines: int = Field(default=60, ge=10, le=400, description="Lines per embedded chunk")
    overlap_lines: int = Field(default=10, ge=0, le=100)
    batch_size: int = Field(default=32, ge=1, le=512, description="Chunks per /embeddings request")
    max_files: int = Field(default=5000, ge=1, description="Files embedded at most (largest repositories)")
    max_file_bytes: int = Field(default=200_000, ge=1000)

    @model_validator(mode="after")
    def _needs_endpoint(self) -> "EmbeddingsConfig":
        if self.enabled and not (self.provider and self.model):
            raise ValueError("context.embeddings needs provider and model when enabled")
        if self.overlap_lines >= self.chunk_lines:
            raise ValueError("context.embeddings.overlap_lines must be smaller than chunk_lines")
        return self


class ContextConfig(Strict):
    max_file_bytes: int = 1_000_000
    max_read_lines: int = 2000
    extra_ignore: list[str] = Field(default_factory=list)
    output_reserve_ratio: float = 0.1  # safety margin of the context window
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)


class PrivacyConfig(Strict):
    telemetry: Literal[False] = False
    external_network: Literal["disabled", "ask"] = "disabled"
    allowed_hosts: list[str] = Field(default_factory=list, description="Hosts fetch_url may reach (globs such as "
                                     "*.python.org); empty allows any public host. Every fetch still asks.")


class AgentLimits(Strict):
    """Per-role budget for delegated agents (spec AGT-09). Unset values fall back to the team/execution defaults."""
    max_steps: int | None = Field(default=None, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, ge=1000, description="Prompt + completion tokens across the agent's "
                                   "requests; only enforced when the server reports usage")


class TeamConfig(Strict):
    """Multi-agent ("team") mode: the orchestrator may delegate subtasks to specialist agents."""
    enabled: bool = Field(default=False, description="Default for new tasks; --team / the desktop toggle override it")
    max_tasks_per_delegation: int = Field(default=8, ge=1, le=32)
    agent_timeout_seconds: float = Field(default=1800, gt=0)
    isolation: Literal["worktree", "shared"] = Field(
        default="worktree", description="worktree: writers work in disposable git worktrees and their patches are "
        "merged back; shared: writers take turns in the real workspace (also used when the project is not a git repo)")
    agents: dict[str, AgentLimits] = Field(default_factory=dict)


class SkillsConfig(Strict):
    """Skills (spec §7.8) are guidance text only; nothing here can change permissions."""
    auto: bool = Field(default=True, description="Select skills automatically by repository language and prompt")
    enabled: list[str] = Field(default_factory=list, description="Skills included in every task")
    disabled: list[str] = Field(default_factory=list, description="Skills never used, even when requested")
    max_auto: int = Field(default=3, ge=0, le=10, description="Cap on automatically selected skills per task")
    project_skills: bool = Field(default=True, description="Load skills from the repository's .kodex/skills")


class LspServerConfig(Strict):
    """A language server used for exact references (TOOL-08). User config only."""
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    command: str
    args: list[str] = Field(default_factory=list)
    languages: list[str] = Field(min_length=1, description="Language names as in the repo map, e.g. Python, TypeScript")
    env_allow: list[str] = Field(default_factory=list)
    initialization_options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    timeout_seconds: float = Field(default=30, gt=0, le=600)
    startup_timeout_seconds: float = Field(default=60, gt=0, le=600)


class McpServerConfig(Strict):
    """An MCP tool server (TOOL-09). User config only: a repository can never start processes this way."""
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    command: str | None = Field(default=None, description="Executable for the stdio transport")
    args: list[str] = Field(default_factory=list)
    env_allow: list[str] = Field(default_factory=list,
                                 description="Environment variables passed through despite credential scrubbing")
    env: dict[str, str] = Field(default_factory=dict, description="Extra non-secret environment variables")
    url: str | None = Field(default=None, description="Endpoint for the streamable HTTP transport")
    headers_env: dict[str, str] = Field(default_factory=dict,
                                        description="HTTP header name -> environment variable holding its value")
    enabled: bool = True
    trust: Literal["ask", "auto_read"] = Field(
        default="ask", description="auto_read: tools the server marks read-only run without asking in auto profile")
    tools: list[str] | None = Field(default=None, description="Only expose these tools (default: all)")
    disabled_tools: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=60, gt=0, le=3600)
    startup_timeout_seconds: float = Field(default=30, gt=0, le=600)

    @model_validator(mode="after")
    def _one_transport(self) -> "McpServerConfig":
        if bool(self.command) == bool(self.url):
            raise ValueError(f"MCP server '{self.id}': set exactly one of 'command' (stdio) or 'url' (HTTP)")
        if self.url and not self.url.startswith(("http://", "https://")):
            raise ValueError(f"MCP server '{self.id}': url must be http(s)")
        return self


class AdminPolicy(Strict):
    """Machine-wide policy from an administrator (/etc/kodex/policy.yaml, or %ProgramData%/kodex/policy.yaml on Windows).

    Applied after every other source. Every rule can only remove capabilities, never add them."""
    max_permission_profile: PermissionProfile | None = Field(
        default=None, description="Loosest profile anyone may use (read-only < ask < auto)")
    denied_commands: list[str] = Field(default_factory=list, description="Added to every user's denied commands")
    allow_trusted_commands: bool = Field(default=True, description="false: users' trusted_commands are ignored")
    forbid_root: bool = Field(default=False, description="Never run shell commands as root/administrator")
    external_network: Literal["disabled", "ask"] | None = Field(default=None, description="disabled turns fetch_url off")
    allowed_hosts: list[str] | None = Field(default=None, description="fetch_url may only reach these hosts")
    require_container: bool = Field(default=False, description="Commands must run in a container")
    container_image: str | None = Field(default=None, description="Image to use when the user has none")
    allowed_mcp_servers: list[str] | None = Field(default=None, description="MCP server ids allowed (empty: none)")
    allowed_lsp_servers: list[str] | None = Field(default=None, description="Language server ids allowed")
    disabled_skills: list[str] = Field(default_factory=list)
    project_skills: bool = Field(default=True, description="false: repositories cannot supply skills")
    allowed_model_hosts: list[str] | None = Field(
        default=None, description="Model providers must be on these hosts (globs); others are removed")


class KodexConfig(Strict):
    default_model: str | None = None
    providers: list[ProviderConfig] = Field(default_factory=list)
    agent_routes: dict[str, str] = Field(default_factory=dict)
    fallback_models: dict[str, list[str]] = Field(default_factory=dict)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    team: TeamConfig = Field(default_factory=TeamConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)
    lsp_servers: list[LspServerConfig] = Field(default_factory=list)
    project: "ProjectConfig" = Field(default_factory=lambda: ProjectConfig())
    # Set by the loader when an admin policy applies: {"path", "policy", "notes"}. Not configurable.
    _admin: dict[str, Any] | None = PrivateAttr(default=None)

    @property
    def admin(self) -> dict[str, Any] | None:
        return self._admin

    @field_validator("mcp_servers")
    @classmethod
    def _unique_mcp_ids(cls, v: list[McpServerConfig]) -> list[McpServerConfig]:
        ids = [s.id for s in v]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate MCP server ids: {', '.join(dupes)}")
        return v

    @model_validator(mode="after")
    def _embeddings_provider_exists(self) -> "KodexConfig":
        emb = self.context.embeddings
        if emb.enabled and emb.provider not in {p.id for p in self.providers}:
            raise ValueError(f"context.embeddings.provider '{emb.provider}' is not a configured provider id")
        return self

    def embeddings_provider(self) -> ProviderConfig | None:
        """The provider used for embeddings, or None when semantic search is off or unavailable."""
        emb = self.context.embeddings
        if not emb.enabled:
            return None
        return next((p for p in self.providers if p.id == emb.provider), None)

    def all_models(self) -> list[tuple[ProviderConfig, ModelConfig]]:
        return [(p, m) for p in self.providers for m in p.models]

    def find_model(self, ref: str) -> tuple[ProviderConfig, ModelConfig]:
        """Resolve 'model-id' or 'provider/model-id'."""
        provider_id, _, model_id = ref.rpartition("/")
        matches = [(p, m) for p, m in self.all_models()
                   if m.id == model_id and (not provider_id or p.id == provider_id)]
        if not matches and provider_id:
            # allow raw model_name containing slashes, e.g. Qwen/Qwen3-Coder
            matches = [(p, m) for p, m in self.all_models() if m.model_name == ref or m.id == ref]
        if not matches:
            known = ", ".join(f"{p.id}/{m.id}" for p, m in self.all_models()) or "none configured"
            raise KeyError(f"Unknown model '{ref}'. Known models: {known}")
        if len(matches) > 1:
            raise KeyError(f"Model '{ref}' is ambiguous; use provider/model")
        return matches[0]

    def model_for_role(self, role: str) -> str | None:
        return self.agent_routes.get(role) or self.default_model


class ProjectConfig(Strict):
    """Settings a repository may declare in .kodex/config.yaml.

    Deliberately narrow: a repository can describe how to build and test itself
    and tighten (never loosen) security policy.
    """

    test_command: str | None = None
    build_command: str | None = None
    lint_command: str | None = None
    ignore: list[str] = Field(default_factory=list)
    permission_profile: PermissionProfile | None = None  # may only tighten
    denied_commands: list[str] = Field(default_factory=list)
    disabled_skills: list[str] = Field(default_factory=list)  # may only remove skills, never add them


KodexConfig.model_rebuild()
