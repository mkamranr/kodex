"""Configuration discovery and precedence.

Precedence (lowest → highest):
  1. built-in defaults
  2. user config      ~/.kodex/config.yaml   (or $KODEX_HOME/config.yaml)
  3. project config   <repo>/.kodex/config.yaml — restricted to ProjectConfig and
                      may only *tighten* security settings
  4. environment      KODEX_MODEL, KODEX_PERMISSION
  5. CLI flags
  6. admin policy     /etc/kodex/policy.yaml, %ProgramData%\\kodex\\policy.yaml or $KODEX_POLICY_FILE,
                      applied last; it can only tighten and wins over everything above

Secrets are never read from YAML: providers name an environment variable.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from kodex.config.models import AdminPolicy, KodexConfig, PermissionProfile, ProjectConfig
from kodex.shared.errors import ConfigError
from kodex.shared.util import kodex_home

SECRET_KEY_RE = re.compile(r"(api[_-]?key|token|secret|password)$", re.I)


def user_config_path() -> Path:
    return Path(kodex_home()) / "config.yaml"


def project_config_path(workspace: Path) -> Path:
    return workspace / ".kodex" / "config.yaml"


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def _reject_inline_secrets(data: Any, path: Path, trail: str = "") -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            here = f"{trail}.{k}" if trail else str(k)
            if isinstance(k, str) and SECRET_KEY_RE.search(k) and not k.endswith("_env") and isinstance(v, str) and v:
                raise ConfigError(
                    f"{path}: '{here}' looks like an inline secret. Put the value in an environment "
                    f"variable and reference it with '{k}_env' (secrets must not live in config files)."
                )
            _reject_inline_secrets(v, path, here)
    elif isinstance(data, list):
        for i, v in enumerate(data):
            _reject_inline_secrets(v, path, f"{trail}[{i}]")


def _format_validation(path: Path, err: ValidationError) -> str:
    lines = [f"{path}: invalid configuration"]
    for e in err.errors():
        loc = ".".join(str(x) for x in e["loc"])
        lines.append(f"  - {loc}: {e['msg']}")
    return "\n".join(lines)


def load_config(
    workspace: Path | None = None,
    *,
    user_path: Path | None = None,
    model: str | None = None,
    permission: str | None = None,
) -> KodexConfig:
    upath = user_path or user_config_path()
    raw: dict[str, Any] = {}
    if upath.exists():
        raw = _read_yaml(upath)
        _reject_inline_secrets(raw, upath)
    try:
        cfg = KodexConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(_format_validation(upath, e)) from None

    if workspace is not None:
        ppath = project_config_path(workspace)
        if ppath.exists():
            praw = _read_yaml(ppath)
            _reject_inline_secrets(praw, ppath)
            try:
                project = ProjectConfig.model_validate(praw)
            except ValidationError as e:
                raise ConfigError(_format_validation(ppath, e)
                                  + "\n  (project config may only set: " + ", ".join(ProjectConfig.model_fields) + ")") from None
            cfg.project = project
            if project.permission_profile and project.permission_profile.rank < cfg.execution.permission_profile.rank:
                cfg.execution.permission_profile = project.permission_profile
            cfg.execution.denied_commands = [*cfg.execution.denied_commands, *project.denied_commands]
            cfg.context.extra_ignore = [*cfg.context.extra_ignore, *project.ignore]
            cfg.skills.disabled = [*cfg.skills.disabled, *project.disabled_skills]

    env_model = os.environ.get("KODEX_MODEL")
    env_perm = os.environ.get("KODEX_PERMISSION")
    if model or env_model:
        cfg.default_model = model or env_model
    if permission or env_perm:
        try:
            cfg.execution.permission_profile = PermissionProfile.parse(permission or env_perm or "")
        except ValueError:
            raise ConfigError(f"Unknown permission profile '{permission or env_perm}'. Use read-only, ask or auto.") from None

    admin = load_admin_policy()
    if admin is not None:
        apply_admin_policy(cfg, *admin)

    if cfg.default_model is None and cfg.all_models():
        p, m = cfg.all_models()[0]
        cfg.default_model = m.id
    return cfg


# ------------------------------------------------------------------------------------------ admin policy

def admin_policy_path() -> Path:
    """KODEX_POLICY_FILE, else %ProgramData%/kodex/policy.yaml (Windows) or /etc/kodex/policy.yaml."""
    env = os.environ.get("KODEX_POLICY_FILE")
    if env:
        return Path(env)
    if os.name == "nt":
        return Path(os.environ.get("ProgramData") or "C:/ProgramData") / "kodex" / "policy.yaml"
    return Path("/etc/kodex/policy.yaml")


def load_admin_policy() -> tuple[AdminPolicy, Path] | None:
    """The machine policy, or None. An unreadable or invalid policy is an error: Kodex fails closed."""
    path = admin_policy_path()
    if not path.is_file():
        return None
    raw = _read_yaml(path)
    try:
        return AdminPolicy.model_validate(raw), path
    except ValidationError as e:
        raise ConfigError(_format_validation(path, e) + "\n  (admin policy; ask your administrator)") from None


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    return (urlsplit(url).hostname or "").lower()


def apply_admin_policy(cfg: KodexConfig, policy: AdminPolicy, path: Path) -> list[str]:
    """Tighten ``cfg`` in place. Returns human-readable notes about what was enforced."""
    import fnmatch
    notes: list[str] = []
    ex = cfg.execution
    cap = policy.max_permission_profile
    if cap is not None and ex.permission_profile.rank > cap.rank:
        notes.append(f"permission profile limited to {cap.value} (was {ex.permission_profile.value})")
        ex.permission_profile = cap
    if policy.denied_commands:
        ex.denied_commands = [*ex.denied_commands, *policy.denied_commands]
    if not policy.allow_trusted_commands and ex.trusted_commands:
        notes.append(f"ignoring {len(ex.trusted_commands)} trusted command(s)")
        ex.trusted_commands = []
    if policy.forbid_root and ex.allow_root:
        notes.append("execution.allow_root disabled")
        ex.allow_root = False
    if policy.require_container and ex.sandbox != "container":
        image = ex.container.image or policy.container_image
        if not image:
            raise ConfigError(f"{path}: the admin policy requires container execution, but no image is configured "
                              "(set execution.container.image)")
        ex.container.image = image
        ex.sandbox = "container"
        notes.append(f"commands run in a container ({image})")
    pv = cfg.privacy
    if policy.external_network == "disabled" and pv.external_network != "disabled":
        pv.external_network = "disabled"
        notes.append("fetch_url disabled")
    if policy.allowed_hosts is not None:
        before = list(pv.allowed_hosts)
        if before:
            pv.allowed_hosts = [h for h in before if any(fnmatch.fnmatch(h.lower(), p.lower())
                                                         for p in policy.allowed_hosts)]
        else:
            pv.allowed_hosts = list(policy.allowed_hosts)
        if not pv.allowed_hosts:
            pv.external_network = "disabled"
            notes.append("fetch_url disabled (no allowed hosts)")
    if policy.allowed_mcp_servers is not None:
        removed = [s.id for s in cfg.mcp_servers if s.id not in policy.allowed_mcp_servers]
        cfg.mcp_servers = [s for s in cfg.mcp_servers if s.id in policy.allowed_mcp_servers]
        if removed:
            notes.append(f"MCP servers not allowed: {', '.join(removed)}")
    if policy.allowed_lsp_servers is not None:
        removed = [s.id for s in cfg.lsp_servers if s.id not in policy.allowed_lsp_servers]
        cfg.lsp_servers = [s for s in cfg.lsp_servers if s.id in policy.allowed_lsp_servers]
        if removed:
            notes.append(f"language servers not allowed: {', '.join(removed)}")
    if policy.disabled_skills:
        cfg.skills.disabled = [*cfg.skills.disabled, *policy.disabled_skills]
        cfg.skills.enabled = [s for s in cfg.skills.enabled if s not in policy.disabled_skills]
    if not policy.project_skills and cfg.skills.project_skills:
        cfg.skills.project_skills = False
        notes.append("repository skills disabled")
    if policy.allowed_model_hosts is not None:
        kept, dropped = [], []
        for p in cfg.providers:
            ok = any(fnmatch.fnmatch(_host(p.base_url), pat.lower()) for pat in policy.allowed_model_hosts)
            (kept if ok else dropped).append(p)
        if dropped:
            cfg.providers = kept
            notes.append(f"model providers not allowed: {', '.join(p.id for p in dropped)}")
            known = {m.id for _, m in cfg.all_models()}
            if cfg.default_model and cfg.default_model.rpartition("/")[2] not in known:
                cfg.default_model = None
            cfg.agent_routes = {r: m for r, m in cfg.agent_routes.items() if m.rpartition("/")[2] in known}
            if cfg.context.embeddings.enabled and cfg.embeddings_provider() is None:
                cfg.context.embeddings.enabled = False
                notes.append("semantic search disabled (its provider is not allowed)")
    cfg._admin = {"path": str(path), "policy": policy.model_dump(mode="json", exclude_defaults=True), "notes": notes}
    return notes


def cap_profile(cfg: KodexConfig, profile: PermissionProfile) -> PermissionProfile:
    """``profile`` limited by the admin policy (if any)."""
    cap = (cfg.admin or {}).get("policy", {}).get("max_permission_profile")
    if cap and profile.rank > PermissionProfile(cap).rank:
        return PermissionProfile(cap)
    return profile


def save_user_config(cfg_dict: dict[str, Any], path: Path | None = None) -> Path:
    path = path or user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _reject_inline_secrets(cfg_dict, path)
    KodexConfig.model_validate(cfg_dict)  # validate before writing
    path.write_text(yaml.safe_dump(cfg_dict, sort_keys=False), encoding="utf-8")
    return path


def provider_api_key(provider_api_key_env: str | None) -> str | None:
    if not provider_api_key_env:
        return None
    return os.environ.get(provider_api_key_env)


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_refs(value: str) -> str:
    return _ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value)


def secret_values(cfg: KodexConfig) -> list[str]:
    """Values that must be redacted wherever they appear."""
    out: list[str] = []
    for p in cfg.providers:
        if p.api_key_env and os.environ.get(p.api_key_env):
            out.append(os.environ[p.api_key_env])
        for v in p.headers.values():
            for name in _ENV_REF.findall(v):
                if os.environ.get(name):
                    out.append(os.environ[name])
    for srv in cfg.mcp_servers:  # credentials handed to MCP servers must not leak into transcripts either
        for name in [*srv.headers_env.values(), *srv.env_allow]:
            if os.environ.get(name):
                out.append(os.environ[name])
    return [s for s in out if len(s) >= 6]


SAMPLE_CONFIG = """\
# Kodex user configuration. Secrets do NOT belong here: reference environment variables.
default_model: local-coder

providers:
  - id: local-vllm
    protocol: openai-chat-completions
    base_url: http://127.0.0.1:8000/v1
    api_key_env: KODEX_LOCAL_API_KEY   # optional
    timeout_seconds: 180
    models:
      - id: local-coder
        model_name: Qwen/Qwen3-Coder-30B-A3B-Instruct
        context_window: 65536
        max_output_tokens: 8192
        tool_call_mode: auto          # native | text | auto
        capabilities:
          streaming: true
          tools: true

agent_routes: {}                      # e.g. {reviewer: other-model}

execution:
  permission_profile: ask             # read-only | ask | auto
  shell_timeout_seconds: 120
  max_output_chars: 30000
  trusted_commands: []                # e.g. ["npm test", "dotnet build"]

privacy:
  telemetry: false
  external_network: disabled
"""


def add_model_to_user_config(*, base_url: str, model_name: str, model_id: str | None = None,
                             provider_id: str | None = None, api_key_env: str | None = None,
                             context_window: int = 32768, max_output_tokens: int | None = None,
                             tool_call_mode: str = "auto", make_default: bool = True, thinking: str = "default",
                             protocol: str = "openai-chat-completions",
                             path: Path | None = None) -> tuple[str, Path]:
    """Add (or replace) a model under the provider with ``base_url`` in the user config. Returns (model_id, path)."""
    from urllib.parse import urlparse

    base_url = base_url.strip().rstrip("/")
    model_id = model_id or re.sub(r"[^a-z0-9]+", "-", model_name.split("/")[-1].lower()).strip("-") or "model"
    max_output_tokens = max_output_tokens or min(8192, context_window // 4)
    host = urlparse(base_url).hostname or "local"
    provider_id = provider_id or ("local" if host in ("127.0.0.1", "localhost", "::1") else host.split(".")[0])
    path = path or user_config_path()
    raw: dict[str, Any] = (_read_yaml(path) if path.exists() else {}) or {}
    providers = raw.setdefault("providers", [])
    # One server may expose several protocols under the same base URL (e.g. vLLM), so match on both.
    prov = next((p for p in providers if str(p.get("base_url", "")).rstrip("/") == base_url
                 and p.get("protocol", "openai-chat-completions") == protocol), None)
    if prov is None:
        existing = {p.get("id") for p in providers}
        pid, n = provider_id, 2
        while pid in existing:
            pid, n = f"{provider_id}-{n}", n + 1
        prov = {"id": pid, "protocol": protocol, "base_url": base_url, "models": []}
        if api_key_env:
            prov["api_key_env"] = api_key_env
        providers.append(prov)
    prov["models"] = [m for m in prov.get("models", []) if m.get("id") != model_id]
    prov["models"].append({"id": model_id, "model_name": model_name, "context_window": context_window,
                           "max_output_tokens": max_output_tokens, "tool_call_mode": tool_call_mode,
                           **({"thinking": thinking} if thinking != "default" else {})})
    if make_default or not raw.get("default_model"):
        raw["default_model"] = model_id
    try:
        save_user_config(raw, path)
    except ValidationError as e:
        raise ConfigError(_format_validation(path, e)) from None
    return model_id, path


def set_default_model(model_id: str, path: Path | None = None) -> None:
    path = path or user_config_path()
    raw = (_read_yaml(path) if path.exists() else {}) or {}
    cfg = KodexConfig.model_validate(raw)
    cfg.find_model(model_id)
    raw["default_model"] = model_id
    save_user_config(raw, path)


# Settings the desktop app may edit (spec §12.1). Everything else stays a config-file edit.
EDITABLE_KEYS = ("permission_profile", "trusted_commands", "denied_commands", "plan_approval", "agent_routes",
                 "team")


def update_user_config(patch: dict[str, Any], path: Path | None = None) -> tuple[Path, list[str]]:
    """Apply a settings patch to the user config file and return ``(path, changed keys)``.

    Validated against the full schema before writing, and refused when the admin policy forbids it (it
    would otherwise be silently undone at load time). ``agent_routes`` entries set to null or "" are removed.
    ``team`` is merged one level deep (``team.agents.<role>`` replaces that role's limits).
    """
    from kodex.agents.roles import ROLES
    unknown = sorted(set(patch) - set(EDITABLE_KEYS))
    if unknown:
        raise ValueError(f"not editable here: {', '.join(unknown)} (edit {path or user_config_path()} instead)")
    path = path or user_config_path()
    raw = (_read_yaml(path) if path.exists() else {}) or {}
    ex = raw.setdefault("execution", {})
    changed: list[str] = []
    admin = load_admin_policy()
    policy = admin[0] if admin else None

    if "permission_profile" in patch:
        prof = PermissionProfile.parse(str(patch["permission_profile"]))
        cap = policy.max_permission_profile if policy else None
        if cap is not None and prof.rank > cap.rank:
            raise ValueError(f"the admin policy limits the permission profile to {cap.value}")
        ex["permission_profile"] = prof.value
        changed.append("permission_profile")
    for key in ("trusted_commands", "denied_commands"):
        if key in patch:
            vals = patch[key]
            if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
                raise ValueError(f"{key} must be a list of strings")
            vals = [v.strip() for v in vals if v.strip()]
            if key == "trusted_commands" and vals and policy and not policy.allow_trusted_commands:
                raise ValueError("the admin policy does not allow trusted commands")
            ex[key] = vals
            changed.append(key)
    if "plan_approval" in patch:
        ex["plan_approval"] = bool(patch["plan_approval"])
        changed.append("plan_approval")
    if "agent_routes" in patch:
        routes = dict(raw.get("agent_routes") or {})
        if not isinstance(patch["agent_routes"], dict):
            raise ValueError("agent_routes must be a mapping of role to model id")
        known = KodexConfig.model_validate({k: v for k, v in raw.items() if k != "agent_routes"})
        for role, ref in patch["agent_routes"].items():
            if role not in ROLES:
                raise ValueError(f"unknown role '{role}'. Available: {', '.join(ROLES)}")
            if ref in (None, ""):
                routes.pop(role, None)
                continue
            known.find_model(str(ref))  # raises KeyError for unknown models
            routes[role] = str(ref)
        raw["agent_routes"] = routes
        changed.append("agent_routes")
    if "team" in patch:
        if not isinstance(patch["team"], dict):
            raise ValueError("team must be a mapping")
        team = dict(raw.get("team") or {})
        for k, v in patch["team"].items():
            if k == "agents" and isinstance(v, dict):
                agents = dict(team.get("agents") or {})
                for role, limits in v.items():
                    if role not in ROLES:
                        raise ValueError(f"unknown role '{role}'")
                    if limits:
                        agents[role] = {lk: lv for lk, lv in dict(limits).items() if lv is not None}
                    else:
                        agents.pop(role, None)
                team["agents"] = {r: lim for r, lim in agents.items() if lim}
            else:
                team[k] = v
        raw["team"] = team
        changed.append("team")
    if not ex:
        raw.pop("execution")
    try:
        KodexConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(_format_validation(path, e)) from None
    save_user_config(raw, path)
    return path, changed


# ------------------------------------------------------------------------------------------- config sync

SYNC_KEYS = ("providers", "agent_routes", "fallback_models", "default_model")
MAX_BUNDLE_BYTES = 1_000_000


def read_bundle(source: str, *, transport: Any = None) -> dict[str, Any]:
    """A shared settings bundle from a file or an https URL. Only model settings are accepted."""
    if source.startswith(("http://", "https://")):
        if not source.startswith("https://"):
            raise ConfigError("config bundles must be fetched over https")
        import httpx
        try:
            with httpx.Client(transport=transport, timeout=20, trust_env=False, follow_redirects=False) as c:
                r = c.get(source)
        except httpx.HTTPError as e:
            raise ConfigError(f"cannot fetch {source}: {e}") from None
        if r.status_code != 200:
            raise ConfigError(f"cannot fetch {source}: HTTP {r.status_code}")
        if len(r.content) > MAX_BUNDLE_BYTES:
            raise ConfigError(f"{source} is larger than {MAX_BUNDLE_BYTES} bytes")
        text, where = r.text, Path(source.rsplit("/", 1)[-1] or "bundle.yaml")
    else:
        where = Path(source).expanduser()
        if not where.is_file():
            raise ConfigError(f"no such file: {where}")
        text = where.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{source}: invalid YAML: {e}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{source}: expected a mapping at the top level")
    extra = sorted(set(data) - set(SYNC_KEYS))
    if extra:
        raise ConfigError(f"{source}: a shared bundle may only contain {', '.join(SYNC_KEYS)} (found: {', '.join(extra)})")
    _reject_inline_secrets(data, where)
    try:
        KodexConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_format_validation(where, e)) from None
    return data


def merge_bundle(user: dict[str, Any], bundle: dict[str, Any], *, override_default: bool = False
                 ) -> tuple[dict[str, Any], list[str]]:
    """User config with the bundle merged in (providers by id, routes by role). Returns (config, change list)."""
    import copy
    out = copy.deepcopy(user)
    changes: list[str] = []
    providers = {p.get("id"): p for p in out.get("providers", [])}
    for p in bundle.get("providers", []):
        if p.get("id") in providers:
            if providers[p["id"]] != p:
                changes.append(f"update provider {p['id']} ({p.get('base_url')})")
        else:
            changes.append(f"add provider {p['id']} ({p.get('base_url')}, {len(p.get('models', []))} model(s))")
        providers[p["id"]] = p
    if bundle.get("providers"):
        out["providers"] = list(providers.values())
    for key in ("agent_routes", "fallback_models"):
        for k, v in (bundle.get(key) or {}).items():
            if (out.get(key) or {}).get(k) != v:
                changes.append(f"set {key}.{k} = {v}")
                out.setdefault(key, {})[k] = v
    if bundle.get("default_model") and (override_default or not out.get("default_model")) \
            and out.get("default_model") != bundle["default_model"]:
        changes.append(f"set default_model = {bundle['default_model']}")
        out["default_model"] = bundle["default_model"]
    KodexConfig.model_validate(out)
    return out, changes
