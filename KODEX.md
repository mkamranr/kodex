# KODEX.md: instructions for agents working on Kodex itself

## Overview
Python 3.11+ package in `src/kodex`. Read `docs/architecture.md` first. The runtime (`runtime/engine.py`) is the only agent loop: CLI (`cli/`) and local API (`server/`) must not re-implement it.

## Build and test
- Install: `python -m venv .venv && .venv/bin/pip install -e '.[dev]'`
- Test: `.venv/bin/python -m pytest -q`

## Conventions
- Typed Pydantic models for config and tool arguments; unknown keys are errors.
- Every tool: schema, validated args, bounded and redacted output, policy check via `ctx.authorize` before side effects.
- Security decisions live in `security/policy.py`, never in prompts.
- Tests use `kodex.testing.mock_server` (deterministic); no network in tests.

## Do not touch
- `packaging/offline/bundle/` (build output)
