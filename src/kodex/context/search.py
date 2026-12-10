"""Lexical code search: ripgrep when available, pure-Python fallback otherwise."""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from kodex.context.ignore import DEFAULT_EXCLUDE_DIRS, IgnoreRules, is_secret_name, looks_binary
from kodex.context.scanner import RepoScanner


@dataclass
class SearchHit:
    path: str
    line: int
    text: str


@dataclass
class SearchResult:
    hits: list[SearchHit]
    truncated: bool
    engine: str


def search(scanner: RepoScanner, pattern: str, *, path: str = "", glob: str | None = None, regex: bool = True,
           case_sensitive: bool = False, max_results: int = 100, timeout: float = 30.0) -> SearchResult:
    rg = shutil.which("rg")
    if rg:
        try:
            return _search_rg(rg, scanner, pattern, path, glob, regex, case_sensitive, max_results, timeout)
        except (subprocess.SubprocessError, OSError):
            pass
    return _search_py(scanner, pattern, path, glob, regex, case_sensitive, max_results)


def _allowed(rules: IgnoreRules, root: Path, rel: str) -> bool:
    if rules.is_ignored(rel):
        return False
    return not is_secret_name(rel.rsplit("/", 1)[-1])


def _search_rg(rg, scanner, pattern, path, glob, regex, case_sensitive, max_results, timeout) -> SearchResult:
    root = scanner.root
    args = [rg, "--json", "--max-columns", "400", "--max-filesize", str(scanner.rules.max_file_bytes),
            "--no-follow"]
    for d in sorted(DEFAULT_EXCLUDE_DIRS):
        args += ["-g", f"!**/{d}/**"]
    if not case_sensitive:
        args.append("-i")
    if not regex:
        args.append("-F")
    if glob:
        args += ["-g", glob]
    args += ["-e", pattern, "--", path or "."]
    proc = subprocess.run(args, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if proc.returncode not in (0, 1):
        raise subprocess.SubprocessError(proc.stderr.decode("utf-8", "replace"))
    hits: list[SearchHit] = []
    truncated = False
    for raw in proc.stdout.splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if ev.get("type") != "match":
            continue
        d = ev["data"]
        # ripgrep prints native separators (".\\src\\a.py" on Windows); normalise before the ignore/secret checks.
        rel = (d["path"].get("text") or "").replace("\\", "/").removeprefix("./")
        if not _allowed(scanner.rules, root, rel):
            continue
        text = (d["lines"].get("text") or "").rstrip("\n")
        hits.append(SearchHit(rel, d["line_number"], text[:400]))
        if len(hits) >= max_results:
            truncated = True
            break
    return SearchResult(hits, truncated, "ripgrep")


def _search_py(scanner, pattern, path, glob, regex, case_sensitive, max_results) -> SearchResult:
    flags = 0 if case_sensitive else re.IGNORECASE
    rx = re.compile(pattern if regex else re.escape(pattern), flags)
    hits: list[SearchHit] = []
    prefix = path.strip("./").rstrip("/")
    for rel in sorted(scanner.scan()):
        if prefix and not (rel == prefix or rel.startswith(prefix + "/")):
            continue
        if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(rel.rsplit("/", 1)[-1], glob)):
            continue
        p = scanner.root / rel
        if scanner.rules.exclusion_reason(p) or looks_binary(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if rx.search(line):
                        hits.append(SearchHit(rel, i, line.rstrip("\n")[:400]))
                        if len(hits) >= max_results:
                            return SearchResult(hits, True, "python")
        except OSError:
            continue
    return SearchResult(hits, False, "python")
