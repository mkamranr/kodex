The first public release of Kodex, a local-first AI coding agent that runs on the models you host.

## Highlights

- **Agent loop.** Kodex inspects the repository, plans, edits, runs your tests, diagnoses failures and iterates. Plan-first mode asks for approval before any change.
- **Team mode.** A lead agent delegates to specialist agents. Each works in its own git worktree, and the results are merged back through review.
- **Diff review.** Revert individual hunks, send line comments back as revision requests, and roll back exactly, without ever overwriting your own edits.
- **Policy engine.** Every edit, command and network call is checked against the permission profile (`read-only`, `ask` or `auto`) outside the model.
- **Model support.**
  - Works with OpenAI Chat Completions, the OpenAI Responses API and Anthropic Messages endpoints.
  - Runs on vLLM, Ollama, LM Studio, llama.cpp and similar servers.
  - A per-model `thinking` setting keeps slow reasoning models working instead of deliberating.
- **Extensibility.** MCP tool servers, skills, workflow templates, a code index with optional language servers, and optional semantic search.
- **Two front ends.** A terminal CLI and a native desktop app (Tauri), sharing one runtime and one session history.

## Downloads

| File | What it is |
|---|---|
| `kodex-*.whl`, `kodex-*.tar.gz` | The Kodex runtime and CLI (Python 3.11+). It includes the web UI for `kodex desktop`. |
| `Kodex_*_x64-setup.exe`, `Kodex_*_x64_en-US.msi` | Desktop app for Windows |
| `Kodex_*_aarch64.dmg` | Desktop app for macOS (Apple silicon) |
| `Kodex_*_amd64.deb`, `Kodex_*_amd64.AppImage` | Desktop app for Linux |
| `SHA256SUMS` | Checksums for every file |

## Install

```bash
pip install kodex-0.1.0-py3-none-any.whl
kodex doctor
kodex models add --base-url http://127.0.0.1:8000/v1
```

The desktop app uses the `kodex` command it finds on your `PATH`, so install the Python package first.

The installers are not code-signed yet. Windows SmartScreen and macOS Gatekeeper will warn the first time you open the app. On macOS, right-click the app and choose **Open**.
