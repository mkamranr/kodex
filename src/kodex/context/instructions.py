"""Project instructions (KODEX.md). Guidance only: they can never change policy."""

from __future__ import annotations

from pathlib import Path

from kodex.shared.util import kodex_home

MAX_INSTRUCTION_CHARS = 20_000
NAMES = ("KODEX.md", ".kodex/KODEX.md")


def load_instructions(workspace: Path) -> list[tuple[str, str]]:
    """Return [(source, text)] for user-level then project-level instructions."""
    out: list[tuple[str, str]] = []
    user = Path(kodex_home()) / "KODEX.md"
    if user.exists():
        out.append(("~/.kodex/KODEX.md", user.read_text(encoding="utf-8", errors="replace")[:MAX_INSTRUCTION_CHARS]))
    for name in NAMES:
        p = workspace / name
        if p.exists() and p.is_file():
            out.append((name, p.read_text(encoding="utf-8", errors="replace")[:MAX_INSTRUCTION_CHARS]))
            break
    return out


KODEX_MD_TEMPLATE = """\
# KODEX.md — project instructions for Kodex

These instructions guide the agent. They cannot grant permissions or change security policy.

## Overview
<!-- What this repository is, main components, where to start reading. -->

## Build and test
- Build: `{build}`
- Test: `{test}`

## Conventions
<!-- Coding standards, naming, error handling, patterns to follow or avoid. -->

## Do not touch
<!-- Generated code, vendored folders, files that must not be edited. -->
"""
