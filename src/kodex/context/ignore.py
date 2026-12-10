"""Ignore rules: .gitignore (nested), .kodexignore, built-in excludes, secret files."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path

import pathspec

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".nox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".gradle", ".idea", ".vs", "dist", "build", "target", "bin", "obj", "out",
    ".next", ".nuxt", ".svelte-kit", ".turbo", ".cache", "coverage", ".coverage", "htmlcov", ".terraform",
    "bower_components", "vendor", "Pods", ".dart_tool", ".kodex",
}
# Files treated as sensitive: never sent to the model without explicit approval.
SECRET_PATTERNS = [
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa", "id_rsa*", "id_dsa*",
    "id_ecdsa*", "id_ed25519*", ".npmrc", ".pypirc", ".netrc", "_netrc", "credentials", "credentials.json",
    "*.kdbx", "secrets.*", "*.secret", ".htpasswd", "service-account*.json", "*.ovpn", "appsettings.*.local.json",
    ".git-credentials", "*.tfvars", "*.tfstate",
]
SECRET_ALLOW = {".env.example", ".env.sample", ".env.template", ".env.dist"}
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z",
    ".rar", ".jar", ".war", ".exe", ".dll", ".so", ".dylib", ".a", ".o", ".obj", ".pdb", ".class", ".pyc", ".pyo",
    ".whl", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".ttf", ".otf", ".woff", ".woff2", ".eot", ".db", ".sqlite",
    ".sqlite3", ".bin", ".dat", ".nupkg", ".snk", ".psd", ".mdf", ".ldf", ".bak",
}
GENERATED_PATTERNS = ["*.min.js", "*.min.css", "*.map", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                      "poetry.lock", "Cargo.lock", "*.Designer.cs", "*.g.cs", "*_pb2.py", "*.generated.*"]


def is_secret_name(name: str) -> bool:
    if name in SECRET_ALLOW:
        return False
    return any(fnmatch.fnmatch(name, p) for p in SECRET_PATTERNS)


def looks_binary(path: Path, sniff: int = 8192) -> bool:
    if path.suffix.lower() in BINARY_EXTS:
        return True
    try:
        with open(path, "rb") as f:
            chunk = f.read(sniff)
    except OSError:
        return True
    return b"\x00" in chunk


def _spec(lines: list[str]) -> pathspec.PathSpec:
    try:
        return pathspec.PathSpec.from_lines("gitignore", lines)
    except (KeyError, LookupError):  # older pathspec
        return pathspec.PathSpec.from_lines("gitwildmatch", lines)


class IgnoreRules:
    def __init__(self, root: Path, extra_patterns: list[str] | None = None, max_file_bytes: int = 1_000_000):
        self.root = root
        self.max_file_bytes = max_file_bytes
        self._specs: dict[str, pathspec.PathSpec] = {}  # dir rel path -> spec
        lines: list[str] = list(extra_patterns or [])
        kodexignore = root / ".kodexignore"
        if kodexignore.exists():
            lines += kodexignore.read_text(encoding="utf-8", errors="replace").splitlines()
        self._kodex_spec = _spec(lines)
        self._generated = _spec(GENERATED_PATTERNS)

    def _spec_for_dir(self, rel_dir: str) -> pathspec.PathSpec | None:
        if rel_dir not in self._specs:
            gi = self.root / rel_dir / ".gitignore" if rel_dir else self.root / ".gitignore"
            spec = None
            if gi.exists():
                try:
                    spec = _spec(gi.read_text(encoding="utf-8", errors="replace").splitlines())
                except Exception:  # noqa: BLE001 - malformed .gitignore shouldn't break scanning
                    spec = None
            self._specs[rel_dir] = spec  # type: ignore[assignment]
        return self._specs[rel_dir]

    def is_ignored(self, rel_path: str, is_dir: bool = False) -> bool:
        rel_path = rel_path.replace(os.sep, "/").strip("/")
        if not rel_path or rel_path == ".":
            return False
        parts = rel_path.split("/")
        if any(p in DEFAULT_EXCLUDE_DIRS for p in (parts if is_dir else parts[:-1])):
            return True
        probe = rel_path + ("/" if is_dir else "")
        if self._kodex_spec.match_file(probe):
            return True
        # Apply .gitignore files from root down to the containing directory.
        for depth in range(len(parts)):
            base = "/".join(parts[:depth])
            spec = self._spec_for_dir(base)
            if spec is not None:
                sub = "/".join(parts[depth:]) + ("/" if is_dir else "")
                if spec.match_file(sub):
                    return True
        return False

    def is_generated(self, rel_path: str) -> bool:
        return self._generated.match_file(rel_path)

    def exclusion_reason(self, path: Path) -> str | None:
        """Why a file should not be read into context by default (None = fine)."""
        if is_secret_name(path.name):
            return "sensitive"
        try:
            size = path.stat().st_size
        except OSError:
            return "unreadable"
        if size > self.max_file_bytes:
            return "too large"
        if looks_binary(path):
            return "binary"
        return None
