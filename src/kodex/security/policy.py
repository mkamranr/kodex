"""Policy engine: decides allow / ask / deny for every consequential action.

The policy lives outside the model. Nothing the model, a skill, KODEX.md or
repository content says can change a decision; only user configuration and
explicit user approvals can.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import fnmatch

from kodex.config.models import ExecutionConfig, PermissionProfile, PrivacyConfig
from kodex.security.commands import CommandAssessment, Risk, assess_command, matches_denied, matches_prefix


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class ActionKind(str, Enum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    SHELL = "shell"
    READ_SENSITIVE = "read_sensitive"
    EXTERNAL_TOOL = "external_tool"  # a tool provided by an MCP server
    NETWORK = "network"  # an outbound request made by Kodex itself (fetch_url); target is the host


@dataclass
class Action:
    kind: ActionKind
    tool: str
    summary: str
    target: str | None = None
    command: str | None = None
    assessment: CommandAssessment | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def session_key(self) -> str:
        """Key used for 'approve for the rest of this session'."""
        if self.kind == ActionKind.SHELL:
            return f"shell:{self.command}"
        if self.kind in (ActionKind.WRITE,):
            return "write:*"
        return f"{self.kind.value}:{self.target}"


@dataclass
class PolicyResult:
    decision: Decision
    reason: str
    risk: str | None = None


ALWAYS_DENY = [
    "rm -rf /", "rm -rf /*", "rm -rf ~", "rm -fr /", "mkfs", "format c:", ":(){ :|:& };:", "dd if=/dev/zero of=/dev/",
    "shutdown", "reboot", "Remove-Item -Recurse -Force C:\\",
]


class PolicyEngine:
    def __init__(self, execution: ExecutionConfig, *, is_root: bool = False, privacy: PrivacyConfig | None = None):
        # Note: commands declared by the repository (project config, detected package.json scripts, ...) are
        # deliberately NOT trusted here: repository content must never loosen policy.
        self.execution = execution
        self.privacy = privacy or PrivacyConfig()
        self.is_root = is_root
        self.session_grants: set[str] = set()

    @property
    def profile(self) -> PermissionProfile:
        return self.execution.permission_profile

    def grant_for_session(self, action: Action) -> None:
        self.session_grants.add(action.session_key())

    def assess_shell(self, command: str) -> CommandAssessment:
        return assess_command(command)

    def evaluate(self, action: Action) -> PolicyResult:
        profile = self.profile
        if action.kind == ActionKind.READ:
            return PolicyResult(Decision.ALLOW, "reading inside the workspace")

        if action.kind == ActionKind.READ_SENSITIVE:
            if profile == PermissionProfile.READ_ONLY:
                return PolicyResult(Decision.DENY, "file looks sensitive (secrets/credentials); excluded by default")
            return self._ask_or_granted(action, "file looks sensitive (secrets/credentials)")

        if action.kind in (ActionKind.WRITE, ActionKind.DELETE):
            if profile == PermissionProfile.READ_ONLY:
                return PolicyResult(Decision.DENY, "permission profile is read-only")
            if action.kind == ActionKind.DELETE:
                return self._ask_or_granted(action, "deleting files always requires approval")
            if profile == PermissionProfile.AUTO:
                return PolicyResult(Decision.ALLOW, "workspace edits allowed in auto profile")
            return self._ask_or_granted(action, "file edits require approval in 'ask' profile")

        if action.kind == ActionKind.SHELL:
            cmd = action.command or ""
            a = action.assessment or assess_command(cmd)
            action.assessment = a
            denied = matches_denied(cmd, [*ALWAYS_DENY, *self.execution.denied_commands])
            if denied:
                return PolicyResult(Decision.DENY, f"command matches denied pattern '{denied}'", a.label)
            if self.is_root and not self.execution.allow_root:
                return PolicyResult(Decision.DENY, "Kodex is running as root/administrator; shell execution is disabled "
                                    "(set execution.allow_root: true to override)", a.label)
            why = "; ".join(a.reasons) or a.label
            if profile == PermissionProfile.READ_ONLY:
                if a.risk == Risk.READ:
                    return PolicyResult(Decision.ALLOW, "read-only command", a.label)
                return PolicyResult(Decision.DENY, f"permission profile is read-only ({why})", a.label)
            if a.risk >= Risk.PRIVILEGE:
                return self._ask_or_granted(action, f"privilege escalation ({why})", a.label)
            if a.risk == Risk.READ:
                return PolicyResult(Decision.ALLOW, "read-only command", a.label)
            if a.risk <= Risk.UNKNOWN and matches_prefix(cmd, self.execution.trusted_commands):
                return PolicyResult(Decision.ALLOW, "trusted command (user config)", a.label)
            if profile == PermissionProfile.AUTO and a.risk in (Risk.PROJECT, Risk.WRITE):
                return PolicyResult(Decision.ALLOW, f"{a.label} command allowed in auto profile", a.label)
            return self._ask_or_granted(action, why, a.label)

        if action.kind == ActionKind.NETWORK:
            if self.privacy.external_network != "ask":
                return PolicyResult(Decision.DENY, "external network access is disabled (privacy.external_network)")
            host = (action.target or "").lower()
            allowed = self.privacy.allowed_hosts
            if allowed and not any(fnmatch.fnmatch(host, pat.lower()) for pat in allowed):
                return PolicyResult(Decision.DENY, f"host {host} is not in privacy.allowed_hosts")
            # Fetching never changes the workspace, but it sends a request out: always the user's call.
            return self._ask_or_granted(action, f"outbound request to {host}")

        if action.kind == ActionKind.EXTERNAL_TOOL:
            # What an external tool does is unknown to Kodex, so it is never allowed without the user, except a tool
            # the server marks read-only on a server the *user* configured with trust: auto_read, in auto profile.
            if profile == PermissionProfile.READ_ONLY:
                return PolicyResult(Decision.DENY, "external (MCP) tools are disabled in the read-only profile")
            if profile == PermissionProfile.AUTO and action.details.get("auto_read"):
                return PolicyResult(Decision.ALLOW, "read-only tool on a server trusted with auto_read (user config)")
            return self._ask_or_granted(action, "external (MCP) tools require approval")

        return PolicyResult(Decision.ASK, "unclassified action")

    def _ask_or_granted(self, action: Action, reason: str, risk: str | None = None) -> PolicyResult:
        if action.session_key() in self.session_grants:
            return PolicyResult(Decision.ALLOW, "approved earlier in this session", risk)
        return PolicyResult(Decision.ASK, reason, risk)
