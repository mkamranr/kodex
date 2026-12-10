"""Cross-platform managed process execution: timeouts, output limits, process-tree kill, env scrubbing."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from kodex.shared.util import is_windows, truncate_middle

SENSITIVE_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|PRIVATE|_PAT$)", re.I)
SAFE_ENV = {"PATH", "HOME", "USER", "USERNAME", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TEMP", "TMP",
            "SHELL", "PWD", "SYSTEMROOT", "SystemRoot", "COMSPEC", "ComSpec", "PATHEXT", "WINDIR", "windir",
            "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PROGRAMFILES", "ProgramFiles", "ProgramFiles(x86)",
            "ProgramData", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
            "OS", "JAVA_HOME", "DOTNET_ROOT", "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "NVM_DIR",
            "VIRTUAL_ENV", "CONDA_PREFIX", "PYENV_ROOT", "SDKROOT", "DEVELOPER_DIR", "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME", "XDG_DATA_HOME", "NODE_PATH", "PSModulePath"}


@dataclass
class ProcessResult:
    command: str
    exit_code: int | None
    output: str
    duration: float
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled


def scrubbed_env(extra_pass: list[str] | None = None) -> dict[str, str]:
    """Environment for child processes: no credentials unless explicitly passed through."""
    allowed = set(SAFE_ENV) | set(extra_pass or [])
    env = {k: v for k, v in os.environ.items()
           if (k in allowed or k.upper() in allowed or not SENSITIVE_ENV.search(k)) and not k.startswith("KODEX_")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat", "CI": env.get("CI", "1"),
                "NO_COLOR": "1", "PYTHONUNBUFFERED": "1", "DEBIAN_FRONTEND": "noninteractive",
                "KODEX_AGENT": "1"})
    return env


def shell_argv(command: str, shell: str | None = None) -> list[str]:
    if shell is None:
        if is_windows():
            shell = "pwsh" if shutil.which("pwsh") else "powershell"
        else:
            shell = "bash" if shutil.which("bash") else "sh"
    name = os.path.basename(shell).lower().removesuffix(".exe")
    if name in ("pwsh", "powershell"):
        return [shell, "-NoProfile", "-NonInteractive", "-Command", command]
    if name == "cmd":
        return [shell, "/d", "/s", "/c", command]
    return [shell, "-c", command]


def default_shell_name(shell: str | None = None) -> str:
    return os.path.basename(shell_argv("true", shell)[0])


async def run_process(command: str, cwd: Path, *, timeout: float, max_output_chars: int, shell: str | None = None,
                      env: dict[str, str] | None = None, cancel: asyncio.Event | None = None,
                      on_output: Callable[[str], Awaitable[None] | None] | None = None,
                      argv: list[str] | None = None) -> ProcessResult:
    """Run ``command`` through the shell, or run ``argv`` directly when given (``command`` is then a label)."""
    argv = argv or shell_argv(command, shell)
    kwargs: dict = {}
    if is_windows():
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True  # own process group so the whole tree can be killed
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, **kwargs)

    chunks: list[str] = []
    total = 0
    hard_cap = max_output_chars * 20  # stop buffering absurd output (head/tail kept)
    tail: list[str] = []

    async def pump() -> None:
        nonlocal total
        assert proc.stdout is not None
        while True:
            data = await proc.stdout.read(4096)
            if not data:
                return
            text = data.decode("utf-8", errors="replace")
            total += len(text)
            if total <= hard_cap:
                chunks.append(text)
            else:
                tail.append(text)
                if len(tail) > 64:
                    del tail[:32]
            if on_output:
                r = on_output(text)
                if asyncio.iscoroutine(r):
                    await r

    pump_task = asyncio.create_task(pump())
    waiters = [asyncio.create_task(proc.wait()), pump_task]
    cancel_task = asyncio.create_task(cancel.wait()) if cancel else None
    timed_out = cancelled = False
    try:
        done, _ = await asyncio.wait([waiters[0], *( [cancel_task] if cancel_task else [])], timeout=timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if waiters[0] not in done:
            if cancel_task and cancel_task in done:
                cancelled = True
            else:
                timed_out = True
            await kill_tree(proc)
        try:
            await asyncio.wait_for(pump_task, timeout=5)
        except asyncio.TimeoutError:
            pump_task.cancel()
    except asyncio.CancelledError:
        await kill_tree(proc)
        raise
    finally:
        if cancel_task:
            cancel_task.cancel()
    output = "".join(chunks) + ("".join(tail) if tail else "")
    truncated = len(output) > max_output_chars or bool(tail)
    output = truncate_middle(output, max_output_chars)
    return ProcessResult(command, proc.returncode if not (timed_out or cancelled) else None, output,
                         round(time.monotonic() - start, 2), timed_out, cancelled, truncated)


async def kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if is_windows():
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=10)
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
                return
            except asyncio.TimeoutError:
                os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError, subprocess.SubprocessError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        pass


# --------------------------------------------------------------------------------------- containers (TOOL-11)

# Variables forwarded into a container: Kodex's non-interactive settings plus execution.pass_env. Values are taken
# from the runtime CLI's environment (``-e NAME``), so they never appear in a process listing.
CONTAINER_ENV = ["CI", "NO_COLOR", "PYTHONUNBUFFERED", "DEBIAN_FRONTEND", "GIT_TERMINAL_PROMPT", "GIT_PAGER", "PAGER",
                 "KODEX_AGENT"]


class ContainerError(Exception):
    pass


def container_runtime(runtime: str) -> list[str]:
    """argv prefix for the container CLI: ``auto`` picks docker, then podman."""
    if runtime == "auto":
        for name in ("docker", "podman"):
            found = shutil.which(name)
            if found:
                return [found]
        raise ContainerError("execution.sandbox is 'container' but neither docker nor podman was found; install one "
                             "or set execution.sandbox: native")
    found = shutil.which(runtime) or (runtime if Path(runtime).is_file() else None)
    if not found:
        raise ContainerError(f"container runtime not found: {runtime}")
    return [found]


def container_argv(prefix: list[str], cfg, root: Path, cwd: Path, command: str, name: str,
                   pass_env: list[str]) -> list[str]:
    """``<runtime> run`` for one command: workspace mounted at cfg.workdir, no network unless configured."""
    rel = cwd.resolve().relative_to(root.resolve()).as_posix()
    workdir = cfg.workdir.rstrip("/") + ("" if rel in ("", ".") else "/" + rel)
    args = [*prefix, "run", "--rm", "--name", name, "--network", cfg.network, "-v", f"{root}:{cfg.workdir}",
            "-w", workdir]
    for m in cfg.extra_mounts:
        args += ["-v", m]
    user = cfg.user or (f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else None)
    if user:
        args += ["--user", user]
    if cfg.memory:
        args += ["--memory", cfg.memory]
    if cfg.cpus:
        args += ["--cpus", str(cfg.cpus)]
    for var in dict.fromkeys([*CONTAINER_ENV, *pass_env]):
        args += ["-e", var]
    return [*args, cfg.image, "sh", "-c", command]


async def kill_container(prefix: list[str], name: str, env: dict[str, str] | None = None) -> None:
    """Stop a container whose CLI process was killed (killing the client does not stop the container)."""
    try:
        proc = await asyncio.create_subprocess_exec(*prefix, "kill", name, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL, env=env)
        await asyncio.wait_for(proc.wait(), 15)
    except (OSError, asyncio.TimeoutError):
        pass
