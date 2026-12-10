"""Local, offline environment checks shared by `kodex doctor`, `kodex diagnostics export` and the desktop
Logs panel (``GET /api/logs``). Nothing here touches the network."""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

from kodex import __version__
from kodex.config.loader import load_config
from kodex.config.models import KodexConfig
from kodex.shared.errors import ConfigError


def environment_checks(ws: Path | None, loader: Callable[[Path | None], KodexConfig] | None = None
                       ) -> tuple[list[dict[str, Any]], KodexConfig | None]:
    """``ok`` is True, False, or None (a warning). Returns the loaded config, or None when it is invalid."""
    from kodex.runtime.engine import running_as_admin
    from kodex.shared.util import kodex_home
    from kodex.tools.shell import default_shell_name
    out: list[dict[str, Any]] = []

    def add(good: bool | None, name: str, detail: str = "") -> None:
        out.append({"ok": good, "name": name, "detail": detail})

    add(sys.version_info >= (3, 11), "python", platform.python_version())
    add(True, "kodex", f"{__version__} ({kodex_home()})")
    add(bool(shutil.which("git")) or None, "git", shutil.which("git") or "not found (git features disabled)")
    add(bool(shutil.which("rg")) or None, "ripgrep", shutil.which("rg") or "not found (slower Python search fallback)")
    add(True, "shell", default_shell_name())
    admin = running_as_admin()
    add(None if admin else True, "privileges", "running as root/administrator: shell tools disabled unless "
        "execution.allow_root is set" if admin else "standard user")
    try:
        cfg = (loader or load_config)(ws)
    except ConfigError as e:
        add(False, "config", str(e))
        return out, None
    add(True, "config", f"{len(cfg.all_models())} model(s); profile {cfg.execution.permission_profile.value}")
    if cfg.admin:
        add(True, "admin policy", cfg.admin["path"] + (f" (enforced: {'; '.join(cfg.admin['notes'])})"
                                                      if cfg.admin["notes"] else ""))
    add(cfg.privacy.telemetry is False, "telemetry", "disabled (no outbound traffic)")
    if cfg.execution.sandbox == "container":
        from kodex.tools.shell import ContainerError, container_runtime
        try:
            prefix = container_runtime(cfg.execution.container.runtime)
            add(True, "sandbox", f"container {cfg.execution.container.image} via {prefix[0]} "
                f"(network: {cfg.execution.container.network})")
        except ContainerError as e:
            add(False, "sandbox", str(e))
    else:
        add(True, "sandbox", "native (commands run on this machine with your permissions)")
    net = cfg.privacy
    add(True, "network", "fetch_url disabled" if net.external_network == "disabled" else
        "fetch_url asks before every request" + (f"; hosts: {', '.join(net.allowed_hosts)}" if net.allowed_hosts
                                                 else "; any public host"))
    return out, cfg
