"""Ignore-aware, incremental repository scanner and repository map (CTX-01..05)."""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from kodex.context.ignore import IgnoreRules, is_secret_name

LANG_BY_EXT = {
    ".py": "Python", ".pyi": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".jsx": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".cs": "C#", ".vb": "VB.NET", ".fs": "F#", ".java": "Java",
    ".kt": "Kotlin", ".scala": "Scala", ".go": "Go", ".rs": "Rust", ".c": "C", ".h": "C/C++", ".cpp": "C++",
    ".cc": "C++", ".hpp": "C++", ".rb": "Ruby", ".php": "PHP", ".swift": "Swift", ".m": "Objective-C",
    ".sql": "SQL", ".sh": "Shell", ".bash": "Shell", ".ps1": "PowerShell", ".psm1": "PowerShell", ".html": "HTML",
    ".css": "CSS", ".scss": "SCSS", ".vue": "Vue", ".svelte": "Svelte", ".dart": "Dart", ".lua": "Lua",
    ".r": "R", ".md": "Markdown", ".yaml": "YAML", ".yml": "YAML", ".json": "JSON", ".toml": "TOML",
    ".xml": "XML", ".cshtml": "Razor", ".razor": "Razor", ".tf": "Terraform", ".proto": "Protobuf",
}
NON_CODE = {"Markdown", "YAML", "JSON", "TOML", "XML", "HTML", "CSS", "SCSS"}

MANIFESTS = {
    "package.json": "Node.js", "pyproject.toml": "Python", "setup.py": "Python", "setup.cfg": "Python",
    "requirements.txt": "Python", "Pipfile": "Python", "go.mod": "Go", "Cargo.toml": "Rust", "pom.xml": "Maven",
    "build.gradle": "Gradle", "build.gradle.kts": "Gradle", "Gemfile": "Ruby", "composer.json": "PHP",
    "Makefile": "Make", "CMakeLists.txt": "CMake", "Dockerfile": "Docker", "docker-compose.yml": "Docker Compose",
    "compose.yaml": "Docker Compose", "global.json": ".NET", "Directory.Build.props": ".NET", "deno.json": "Deno",
    "tsconfig.json": "TypeScript", "angular.json": "Angular",
}
MANIFEST_EXTS = {".csproj": ".NET", ".sln": ".NET", ".fsproj": ".NET", ".vbproj": ".NET", ".sqlproj": "SQL Server"}
ENTRY_NAMES = {"main.py", "__main__.py", "app.py", "manage.py", "wsgi.py", "asgi.py", "server.py", "cli.py",
               "index.js", "index.ts", "main.js", "main.ts", "server.js", "server.ts", "app.js", "app.ts",
               "Program.cs", "Startup.cs", "main.go", "main.rs", "lib.rs", "Main.java", "Application.java",
               "index.php", "main.c", "main.cpp"}


@dataclass
class FileEntry:
    rel: str
    size: int
    mtime: float


@dataclass
class RepoMap:
    root: str
    files: int
    languages: list[tuple[str, int]]
    manifests: list[tuple[str, str]]
    entry_points: list[str]
    test_locations: list[str]
    top_dirs: list[tuple[str, int]]
    suggested_commands: dict[str, str] = field(default_factory=dict)
    truncated: bool = False

    def render(self, max_items: int = 15) -> str:
        lines = [f"Repository: {self.root} ({self.files} files indexed{', truncated' if self.truncated else ''})"]
        if not self.files:
            lines.append("The workspace is empty: this is a new project, so there is nothing to explore.")
        if self.languages:
            lines.append("Languages: " + ", ".join(f"{l} ({n})" for l, n in self.languages[:8]))
        if self.manifests:
            lines.append("Manifests: " + ", ".join(f"{p} [{k}]" for p, k in self.manifests[:max_items]))
        if self.entry_points:
            lines.append("Likely entry points: " + ", ".join(self.entry_points[:max_items]))
        if self.test_locations:
            lines.append("Tests: " + ", ".join(self.test_locations[:max_items]))
        if self.top_dirs:
            lines.append("Top-level: " + ", ".join(f"{d}/ ({n})" if n >= 0 else d for d, n in self.top_dirs[:25]))
        if self.suggested_commands:
            lines.append("Detected commands: " + "; ".join(f"{k}: `{v}`" for k, v in self.suggested_commands.items()))
        return "\n".join(lines)


class RepoScanner:
    def __init__(self, root: Path, rules: IgnoreRules, max_files: int = 50_000):
        self.root = root
        self.rules = rules
        self.max_files = max_files
        self._cache: dict[str, FileEntry] | None = None
        self.truncated = False

    def scan(self, refresh: bool = False) -> dict[str, FileEntry]:
        if self._cache is not None and not refresh:
            return self._cache
        out: dict[str, FileEntry] = {}
        self.truncated = False
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            try:
                with os.scandir(self.root / rel_dir if rel_dir else self.root) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                try:
                    if e.is_symlink():
                        # Don't follow links during scanning (may escape the workspace).
                        continue
                    if e.is_dir():
                        if not self.rules.is_ignored(rel, is_dir=True):
                            stack.append(rel)
                        continue
                    if self.rules.is_ignored(rel):
                        continue
                    st = e.stat()
                except OSError:
                    continue
                out[rel] = FileEntry(rel, st.st_size, st.st_mtime)
                if len(out) >= self.max_files:
                    self.truncated = True
                    stack.clear()
                    break
        self._cache = out
        return out

    def invalidate(self, rel: str | None = None) -> None:
        if rel is None or self._cache is None:
            self._cache = None
        else:
            p = self.root / rel
            if p.is_file() and not self.rules.is_ignored(rel):
                st = p.stat()
                self._cache[rel] = FileEntry(rel, st.st_size, st.st_mtime)
            else:
                self._cache.pop(rel, None)

    def repo_map(self) -> RepoMap:
        files = self.scan()
        langs: Counter[str] = Counter()
        manifests: list[tuple[str, str]] = []
        entries: list[str] = []
        tests: set[str] = set()
        top: Counter[str] = Counter()
        for rel in files:
            name = rel.rsplit("/", 1)[-1]
            ext = os.path.splitext(name)[1].lower()
            if ext in LANG_BY_EXT:
                langs[LANG_BY_EXT[ext]] += 1
            if name in MANIFESTS:
                manifests.append((rel, MANIFESTS[name]))
            elif ext in MANIFEST_EXTS:
                manifests.append((rel, MANIFEST_EXTS[ext]))
            if name in ENTRY_NAMES and rel.count("/") <= 3:
                entries.append(rel)
            parts = rel.split("/")
            lower = [p.lower() for p in parts]
            for i, p in enumerate(lower[:-1]):
                if p in ("test", "tests", "__tests__", "spec", "specs") or p.endswith((".tests", ".test", "tests")):
                    tests.add("/".join(parts[: i + 1]) + "/")
                    break
            else:
                if name.startswith("test_") or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.js",
                                                              ".spec.ts", ".spec.js", "Tests.cs", "Test.java")):
                    tests.add(rel if "/" not in rel else rel.rsplit("/", 1)[0] + "/")
            top[parts[0] if len(parts) > 1 else "."] += 1
        code_langs = [(l, n) for l, n in langs.most_common() if l not in NON_CODE] + \
                     [(l, n) for l, n in langs.most_common() if l in NON_CODE]
        manifests.sort(key=lambda m: (m[0].count("/"), m[0]))
        top_dirs = sorted(((d, n) for d, n in top.items() if d != "."), key=lambda x: -x[1])
        return RepoMap(
            root=self.root.name, files=len(files), languages=code_langs, manifests=manifests,
            entry_points=sorted(entries, key=lambda r: (r.count("/"), r)), test_locations=sorted(tests)[:30],
            top_dirs=top_dirs, suggested_commands=detect_commands(self.root, [m[0] for m in manifests]),
            truncated=self.truncated,
        )


def project_python(root: Path) -> str:
    """The project's virtual environment interpreter (relative to ``root``) if it has one, else ``python``."""
    for env in (".venv", "venv"):
        if (root / env / "Scripts" / "python.exe").is_file():
            return f"{env}\\Scripts\\python.exe"
        if (root / env / "bin" / "python").exists():
            return f"{env}/bin/python"
    return "python"


def detect_commands(root: Path, manifests: list[str]) -> dict[str, str]:
    """Best-effort default build/test commands (KODEX.md / project config take precedence)."""
    cmds: dict[str, str] = {}
    names = {m.rsplit("/", 1)[-1] for m in manifests if "/" not in m}
    exts = {os.path.splitext(m)[1] for m in manifests}
    if "pyproject.toml" in names or "setup.py" in names or "requirements.txt" in names:
        cmds["test"] = f"{project_python(root)} -m pytest -q"
    if "package.json" in names:
        try:
            import json
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if "test" in scripts:
                cmds.setdefault("test", "npm test")
            if "build" in scripts:
                cmds["build"] = "npm run build"
            if "lint" in scripts:
                cmds["lint"] = "npm run lint"
        except (OSError, ValueError):
            pass
    if ".sln" in exts or ".csproj" in exts:
        cmds.setdefault("build", "dotnet build")
        cmds.setdefault("test", "dotnet test")
    if "go.mod" in names:
        cmds.setdefault("test", "go test ./...")
        cmds.setdefault("build", "go build ./...")
    if "Cargo.toml" in names:
        cmds.setdefault("test", "cargo test")
        cmds.setdefault("build", "cargo build")
    if "pom.xml" in names:
        cmds.setdefault("test", "mvn -q test")
    if "build.gradle" in names or "build.gradle.kts" in names:
        cmds.setdefault("test", "./gradlew test" if (root / "gradlew").exists() else "gradle test")
    if "Makefile" in names and "test" not in cmds:
        try:
            if "\ntest:" in "\n" + (root / "Makefile").read_text(encoding="utf-8", errors="replace"):
                cmds["test"] = "make test"
        except OSError:
            pass
    return cmds


__all__ = ["RepoScanner", "RepoMap", "FileEntry", "is_secret_name"]
