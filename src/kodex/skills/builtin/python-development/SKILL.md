---
name: python-development
description: Conventions for working in Python codebases
languages: [Python]
manifests: [Python]
keywords: [python, pytest, django, fastapi, flask]
---
- Match the project's existing style, layout and tooling (look at pyproject.toml, setup.cfg, tox.ini, ruff/black/flake8/mypy config) before writing code. Do not introduce a new formatter, linter or dependency unless asked.
- Respect the declared Python version (`requires-python`); avoid syntax or stdlib APIs newer than it.
- Prefer small, typed functions. Add type hints to new code when the module already uses them.
- Raise specific exceptions; never swallow errors with a bare `except:`. Keep error messages actionable.
- Use `pathlib` for paths, context managers for files/resources, and `subprocess.run([...], check=True)` with a list (no `shell=True`) for commands.
- Tests: find the existing framework (usually pytest). Put new tests next to similar ones, reuse fixtures from `conftest.py`, and run the narrowest relevant subset first (`pytest path/to/test_file.py -q`), then the wider suite.
- For async code, do not block the event loop (no `time.sleep`, no synchronous network calls inside `async def`).
- Never hardcode secrets; read configuration from the environment or the project's settings module.
