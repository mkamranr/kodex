"""Shell command risk classification (POSIX shells, cmd.exe and PowerShell).

The classifier is deliberately conservative: anything it does not recognise is
UNKNOWN and requires approval. It is a policy aid, not a sandbox — containers
and OS permissions provide isolation.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from enum import IntEnum


class Risk(IntEnum):
    READ = 0
    PROJECT = 1        # build / test / lint / run project code
    WRITE = 2          # modifies workspace files
    UNKNOWN = 3
    GIT_MUTATION = 4
    PACKAGE_INSTALL = 5
    NETWORK = 6
    DESTRUCTIVE = 7
    SYSTEM = 8
    PRIVILEGE = 9


@dataclass
class CommandAssessment:
    command: str
    risk: Risk
    reasons: list[str] = field(default_factory=list)
    segments: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.risk.name.lower().replace("_", "-")


READ_CMDS = {
    "ls", "dir", "cat", "head", "tail", "wc", "pwd", "echo", "printf", "which", "where", "whereis", "rg", "grep",
    "egrep", "fgrep", "ag", "tree", "file", "stat", "du", "df", "sort", "uniq", "cut", "diff", "cmp", "less", "more",
    "true", "false", "basename", "dirname", "realpath", "readlink", "date", "whoami", "uname", "hostname", "nl",
    "column", "jq", "yq", "sleep", "env", "printenv", "md5sum", "sha256sum", "shasum", "test", "[", "type", "findstr", "awk", "sed",
    "get-childitem", "gci", "get-content", "gc", "select-string", "sls", "get-item", "get-location", "test-path",
    "measure-object", "get-command", "write-output", "write-host", "resolve-path", "get-filehash", "format-list",
    "format-table", "select-object", "where-object", "sort-object", "ver", "set-location", "cd", "pushd", "popd",
}
PROJECT_CMDS = {
    "pytest", "tox", "nox", "ruff", "mypy", "pyright", "black", "isort", "flake8", "pylint", "coverage",
    "node", "tsc", "eslint", "prettier", "jest", "vitest", "mocha", "deno", "bun",
    "dotnet", "msbuild", "go", "gofmt", "cargo", "rustc", "rustfmt", "mvn", "mvnw", "gradle", "gradlew", "javac",
    "java", "make", "cmake", "ctest", "ninja", "gcc", "g++", "clang", "clang++", "phpunit", "rspec", "rake",
    "bundle", "swift", "xcodebuild", "sqlcmd", "python", "python3", "py", "ruby", "php", "perl", "sh", "bash",
    "pwsh", "powershell", "cmd", "nuget",
}
WRITE_CMDS = {"mkdir", "md", "touch", "cp", "copy", "xcopy", "robocopy", "mv", "move", "ren", "rename", "tee",
              "patch", "ln", "new-item", "ni", "copy-item", "cpi", "move-item", "mi", "rename-item", "set-content",
              "add-content", "out-file", "unzip", "tar", "gzip", "gunzip"}
DESTRUCTIVE_CMDS = {"rm", "rmdir", "rd", "del", "erase", "shred", "truncate", "dd", "mkfs", "format", "remove-item",
                    "ri", "clear-content", "wipe", "srm", "fdisk", "diskpart"}
NETWORK_CMDS = {"curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "telnet", "ftp", "ping",
                "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "socat", "nslookup", "dig", "certutil",
                "bitsadmin", "start-bitstransfer"}
PRIV_CMDS = {"sudo", "su", "doas", "runas", "pkexec", "gsudo"}
SYSTEM_CMDS = {"systemctl", "service", "shutdown", "reboot", "halt", "poweroff", "chown", "chgrp", "chmod", "mount",
               "umount", "reg", "regedit", "launchctl", "crontab", "iptables", "ufw", "netsh", "sc", "kill", "pkill",
               "killall", "taskkill", "stop-process", "set-itemproperty", "set-executionpolicy", "setx", "useradd",
               "usermod", "passwd", "net", "schtasks", "bcdedit", "sysctl", "modprobe", "export", "set", "alias"}
PKG_MANAGERS = {"apt", "apt-get", "yum", "dnf", "zypper", "pacman", "apk", "brew", "port", "choco", "winget", "scoop",
                "snap", "flatpak"}
WRAPPERS = {"env", "time", "nice", "nohup", "timeout", "stdbuf", "ionice", "command", "builtin", "exec", "xargs",
            "watch", "&", "call", "start"}

GIT_READ = {"status", "diff", "log", "show", "blame", "ls-files", "rev-parse", "describe", "shortlog", "grep",
            "ls-tree", "cat-file", "help", "version", "--version", "reflog", "whatchanged", "name-rev"}
GIT_NETWORK = {"push", "pull", "fetch", "clone", "ls-remote", "submodule"}
GIT_DESTRUCTIVE_PATTERNS = [
    re.compile(r"\breset\b.*--hard"), re.compile(r"\bclean\b"), re.compile(r"\bcheckout\b.*\s--\s"),
    re.compile(r"\bcheckout\s+\.(\s|$)"), re.compile(r"\brestore\b"), re.compile(r"\bbranch\b.*\s-D\b"),
    re.compile(r"\bstash\s+(drop|clear)\b"), re.compile(r"\bpush\b.*(--force|-f\b)"),
]

SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||&(?!&)|\n)\s*")
SUBST_RE = re.compile(r"\$\(|`|<\(|>\(")
REDIRECT_RE = re.compile(r"(?<![<>0-9&])(?:[0-9]?>>?|&>)\s*([^\s;&|]+)")


def _split_segments(command: str) -> list[str]:
    """Split on shell control operators, respecting simple quoting."""
    segments, buf, quote, i = [], [], None, 0
    while i < len(command):
        c = command[i]
        if quote:
            buf.append(c)
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i + 1])
                i += 1
        elif c in "'\"":
            quote = c
            buf.append(c)
        elif command.startswith(("&&", "||"), i):
            segments.append("".join(buf))
            buf = []
            i += 1
        elif c in ";|\n" or (c == "&" and not (buf and buf[-1] in "<>") and not command.startswith("&>", i)):
            segments.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


WIN_PATH_SEP = re.compile(r"\\(?=[\w.$~-])")


def _tokens(segment: str) -> list[str]:
    # Windows paths (C:\venv\Scripts\python.exe) would lose their backslashes to POSIX escaping. A backslash before
    # a path character escapes nothing meaningful in a POSIX shell either, so read it as a path separator.
    segment = WIN_PATH_SEP.sub("/", segment)
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _base(tok: str) -> str:
    name = re.split(r"[\\/]", tok)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def classify_segment(segment: str) -> tuple[Risk, list[str]]:
    toks = _tokens(segment)
    # drop leading VAR=value assignments and wrappers
    while toks and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]) or _base(toks[0]) in WRAPPERS):
        w = _base(toks[0])
        toks = toks[1:]
        if w == "timeout" and toks and re.match(r"^\d", toks[0]):
            toks = toks[1:]
        while w in {"env", "nice", "timeout", "xargs", "stdbuf"} and toks and toks[0].startswith("-"):
            toks = toks[1:]
    if not toks:
        return Risk.READ, []
    cmd = _base(toks[0])
    args = toks[1:]
    low = [a.lower() for a in args]
    joined = " ".join(args)

    if len(low) == 1 and low[0] in ("--version", "-v", "version") and cmd not in PRIV_CMDS | DESTRUCTIVE_CMDS:
        return Risk.READ, []  # version probes (python --version, node -v, dotnet --version)

    if cmd in PRIV_CMDS:
        return Risk.PRIVILEGE, [f"'{cmd}' escalates privileges"]
    if cmd in ("start-process",) and any(a.lower() == "runas" for a in args):
        return Risk.PRIVILEGE, ["Start-Process -Verb RunAs escalates privileges"]

    # Shells with an inline script: classify the inner command.
    if cmd in ("sh", "bash", "zsh", "dash", "ksh") and "-c" in args:
        inner = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
        return assess_command(inner).risk, [f"inline {cmd} script"]
    if cmd in ("pwsh", "powershell") and any(a in ("-command", "-c") for a in low):
        idx = next(i for i, a in enumerate(low) if a in ("-command", "-c"))
        return assess_command(" ".join(args[idx + 1:])).risk, [f"inline {cmd} script"]
    if cmd == "cmd" and any(a in ("/c", "/k") for a in low):
        idx = next(i for i, a in enumerate(low) if a in ("/c", "/k"))
        return assess_command(" ".join(args[idx + 1:])).risk, ["inline cmd script"]

    if cmd == "git":
        sub_idx = 0
        while sub_idx < len(args) and args[sub_idx].startswith("-"):
            sub_idx += 2 if args[sub_idx] in ("-C", "-c") else 1
        sub = args[sub_idx].lower() if sub_idx < len(args) else ""
        rest = " ".join(args[sub_idx:])
        if any(p.search(rest) for p in GIT_DESTRUCTIVE_PATTERNS):
            return Risk.DESTRUCTIVE, [f"'git {sub}' can discard work"]
        if sub in GIT_READ:
            return Risk.READ, []
        if sub == "branch" and not any(a.startswith("-") and a not in ("-a", "-r", "-v", "-vv", "--list", "--show-current")
                                       for a in args[sub_idx + 1:]) and len(args) <= sub_idx + 2 and \
                (len(args) == sub_idx + 1 or args[-1].startswith("-")):
            return Risk.READ, []
        if sub == "stash" and len(args) > sub_idx + 1 and args[sub_idx + 1] in ("list", "show"):
            return Risk.READ, []
        if sub == "remote" and (len(args) == sub_idx + 1 or args[sub_idx + 1] == "-v"):
            return Risk.READ, []
        if sub == "config" and any(a in ("--get", "--list", "-l") for a in args):
            return Risk.READ, []
        if sub in GIT_NETWORK:
            return Risk.NETWORK, [f"'git {sub}' uses the network"]
        return Risk.GIT_MUTATION, [f"'git {sub}' changes repository state"]

    if cmd in DESTRUCTIVE_CMDS:
        return Risk.DESTRUCTIVE, [f"'{cmd}' deletes or overwrites data"]
    if cmd == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok") for a in low):
        return Risk.DESTRUCTIVE, ["find with -delete/-exec"]
    if cmd == "sed" and any(a.startswith("-i") or a == "--in-place" for a in args):
        return Risk.WRITE, ["sed -i edits files"]
    if cmd in NETWORK_CMDS:
        return Risk.NETWORK, [f"'{cmd}' uses the network"]
    if cmd in PKG_MANAGERS:
        return Risk.PACKAGE_INSTALL if any(a in ("install", "add", "upgrade", "update", "remove") for a in low) \
            else Risk.SYSTEM, [f"system package manager '{cmd}'"]

    # Language package managers.
    if cmd in ("pip", "pip3", "uv", "poetry", "pipenv", "conda", "mamba", "gem", "composer"):
        if any(a in ("install", "add", "sync", "update", "upgrade", "uninstall", "remove", "lock") for a in low):
            return Risk.PACKAGE_INSTALL, [f"'{cmd} {' '.join(args[:2])}' installs packages (network)"]
        if cmd in ("uv", "poetry", "pipenv") and low[:1] == ["run"]:
            return classify_segment(" ".join(shlex.quote(a) for a in args[1:]))
        return Risk.READ if any(a in ("list", "show", "freeze", "--version", "check") for a in low) else Risk.UNKNOWN, []
    if cmd in ("npm", "yarn", "pnpm"):
        if not low or low[0] in ("install", "i", "ci", "add", "update", "upgrade", "remove", "uninstall", "rm",
                                 "dlx", "publish", "link", "exec"):
            if cmd == "yarn" and not low:
                return Risk.PACKAGE_INSTALL, ["yarn install"]
            return (Risk.PACKAGE_INSTALL if low and low[0] != "publish" else Risk.NETWORK), [f"'{cmd} {' '.join(args[:1])}'"]
        if low[0] in ("test", "t", "run", "run-script", "start", "build", "lint", "typecheck", "exec") or cmd == "yarn":
            return Risk.PROJECT, []
        if low[0] in ("ls", "list", "view", "outdated", "--version", "-v", "why", "audit"):
            return Risk.READ, []
        return Risk.UNKNOWN, []
    if cmd in ("npx", "pnpx", "bunx"):
        return Risk.PACKAGE_INSTALL, [f"'{cmd}' may download and run packages"]
    if cmd == "dotnet":
        if low[:2] == ["add", "package"] or (low[:1] and low[0] in ("restore", "tool", "workload", "nuget", "new")):
            return Risk.PACKAGE_INSTALL, ["dotnet restore/package operations use the network"]
        return Risk.PROJECT, []
    if cmd == "go" and low[:1] and low[0] in ("get", "install", "mod"):
        return Risk.PACKAGE_INSTALL, ["go get/install/mod use the network"]
    if cmd == "cargo" and low[:1] and low[0] in ("install", "add", "update", "publish", "fetch"):
        return Risk.PACKAGE_INSTALL, ["cargo package operation"]
    if cmd in ("python", "python3", "py") and len(low) >= 2 and low[0] == "-m":
        mod = low[1]
        if mod in ("pip", "ensurepip"):
            return classify_segment("pip " + " ".join(args[2:]))
        if mod in ("http.server", "smtpd"):
            return Risk.NETWORK, [f"python -m {mod} opens a network server"]
        return Risk.PROJECT, []
    if cmd in ("python", "python3", "py", "node", "ruby", "perl", "php", "deno", "bun") and \
            any(a in ("-c", "-e", "--eval", "-r") for a in low):
        return Risk.UNKNOWN, [f"inline {cmd} code"]
    if cmd in SYSTEM_CMDS:
        if cmd in ("set", "export", "alias") and not args:
            return Risk.READ, []
        if cmd == "chmod" and joined and not any(a.startswith("/") for a in args):
            return Risk.WRITE, ["chmod on workspace files"]
        return Risk.SYSTEM, [f"'{cmd}' changes system or process state"]
    if cmd in READ_CMDS:
        return Risk.READ, []
    if cmd == "find":
        return Risk.READ, []
    if cmd in WRITE_CMDS:
        return Risk.WRITE, []
    if cmd in PROJECT_CMDS:
        return Risk.PROJECT, []
    if toks[0].startswith(("./", ".\\")) or toks[0].endswith((".sh", ".ps1", ".bat", ".cmd")):
        return Risk.PROJECT, ["runs a project script"]
    return Risk.UNKNOWN, [f"unrecognised command '{cmd}'"]


def assess_command(command: str) -> CommandAssessment:
    command = command.strip()
    risk = Risk.READ
    reasons: list[str] = []
    if SUBST_RE.search(command):
        risk = Risk.UNKNOWN
        reasons.append("contains command substitution")
        for inner in _substitutions(command):
            sub = assess_command(inner)
            if sub.risk > risk:
                risk = sub.risk
            reasons.extend(sub.reasons)
    for m in REDIRECT_RE.finditer(command):
        target = m.group(1)
        if target.lower() not in ("/dev/null", "nul", "$null", "&1", "&2") and not target.startswith("&"):
            risk = max(risk, Risk.WRITE)
            reasons.append(f"redirects output to '{target}'")
    segments = _split_segments(command)
    for seg in segments:
        r, why = classify_segment(REDIRECT_RE.sub("", seg))
        if r > risk:
            risk = r
        reasons.extend(why)
    return CommandAssessment(command=command, risk=risk, reasons=reasons, segments=segments)


def _substitutions(command: str) -> list[str]:
    """Contents of $(...), <(...), >(...) and `...` (balanced parentheses)."""
    out: list[str] = []
    i = 0
    while i < len(command):
        if command.startswith(("$(", "<(", ">("), i):
            depth, j = 1, i + 2
            while j < len(command) and depth:
                depth += {"(": 1, ")": -1}.get(command[j], 0)
                j += 1
            out.append(command[i + 2 : j - 1])
            i = j
        elif command[i] == "`":
            j = command.find("`", i + 1)
            if j < 0:
                break
            out.append(command[i + 1 : j])
            i = j + 1
        else:
            i += 1
    return out


def redirect_targets(command: str) -> list[str]:
    return [m.group(1) for m in REDIRECT_RE.finditer(command) if not m.group(1).startswith("&")]


def matches_prefix(command: str, prefixes: list[str]) -> bool:
    """True if every segment of ``command`` starts with one of ``prefixes`` (token-aware)."""
    if not prefixes or SUBST_RE.search(command):
        return False
    segs = _split_segments(command)
    norm = [" ".join(_tokens(p)) for p in prefixes]

    def ok(seg: str) -> bool:
        s = " ".join(_tokens(seg))
        return any(s == p or s.startswith(p + " ") for p in norm)
    return bool(segs) and all(ok(s) for s in segs)


def matches_denied(command: str, prefixes: list[str]) -> str | None:
    norm = [" ".join(_tokens(p)) for p in prefixes]
    for seg in _split_segments(command):
        s = " ".join(_tokens(seg))
        for p in norm:
            if s == p or s.startswith(p + " "):
                return p
    return None
