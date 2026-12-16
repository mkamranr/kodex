<div align="center">

<img src="docs/assets/logo.svg" alt="Kodex logo" width="96" height="96">

# Kodex

**A local-first AI coding agent that runs on the models you host.**

Kodex reads your repository, plans, edits files, runs your tests and hands you a reviewable diff,<br>
with every action checked by a policy engine that lives outside the model.

[![CI](https://github.com/mkamranr/kodex/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mkamranr/kodex/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mkamranr/kodex?sort=semver)](https://github.com/mkamranr/kodex/releases/latest)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-555)](#installation)
[![Desktop: Tauri 2](https://img.shields.io/badge/desktop-Tauri%202-24C8DB?logo=tauri&logoColor=white)](apps/desktop)
[![OpenAI-compatible](https://img.shields.io/badge/models-OpenAI--compatible-412991)](docs/configuration.md)
[![MCP](https://img.shields.io/badge/MCP-supported-5bb2bd)](docs/configuration.md#mcp-servers)
[![Telemetry: none](https://img.shields.io/badge/telemetry-none-2ea44f)](docs/security.md)

[Features](#features) · [Installation](#installation) · [Quick start](#quick-start) · [Desktop app](#desktop-app) · [Documentation](#documentation)

<br>

<img src="docs/assets/screenshot-review.png" alt="Kodex desktop app: agent timeline, test results and diff review" width="900">

</div>

## Why Kodex

- **Your models, your network.** Works with vLLM, Ollama, LM Studio, llama.cpp or any OpenAI-compatible endpoint. No cloud account, no telemetry, and it installs in air-gapped environments.
- **Safe by construction.** Edits, commands and network access go through a permission policy enforced by the runtime, not by the model. Every change is snapshotted and can be rolled back.
- **Honest results.** The final summary is written by the runtime: the files that changed and the real exit code of every test or build command.

## Features

| | |
|---|---|
| **Agent loop** | Inspects, plans, edits, runs tests, diagnoses failures and iterates. Plan-first mode lets you approve before any change. |
| **Team mode** | A lead agent delegates to specialists (implementer, tester, reviewer and more), each in an isolated git worktree, merged back through review. |
| **Diff review** | Per-hunk revert, line comments sent back as revision requests, and exact rollback that never overwrites your own edits. |
| **Code intelligence** | Persistent symbol index, `find_symbol` / `find_references`, optional language servers and optional semantic search. |
| **Extensible** | MCP tool servers, skills (reusable guidance), and workflow templates for repeatable multi-agent tasks. |
| **Enterprise ready** | Admin policy that can only tighten settings, container execution, signed offline bundles and redacted audit trails. |
| **Two front ends** | A terminal CLI and a native desktop app, sharing one runtime and one session history. |

## Installation

Kodex needs **Python 3.11+** and **git**. [ripgrep](https://github.com/BurntSushi/ripgrep) is recommended for fast search.

**From a release.** Download the wheel from the [latest release](https://github.com/mkamranr/kodex/releases/latest):

```bash
pip install kodex-0.1.1-py3-none-any.whl
kodex doctor                       # checks the installation
```

**From source:**

```bash
git clone https://github.com/mkamranr/kodex.git
cd kodex
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e .
kodex doctor                       # checks the installation
```

For machines without internet access, see [offline installation](packaging/offline). Desktop installers are built with the scripts in [packaging/desktop](packaging/desktop/README.md).

## Quick start

```bash
# Connect a model endpoint (models are discovered from /v1/models)
kodex models add --base-url http://127.0.0.1:8000/v1
kodex models test

# Work on a repository
cd ~/src/my-project
kodex                                            # interactive session
kodex "Fix the failing customer repository tests"
kodex --plan "Add pagination to the search API"  # plan, approve, then implement
kodex review --base main                         # read-only review of a branch
```

Serving a model with vLLM and native tool calling:

```bash
vllm serve Qwen/Qwen3-Coder-30B-A3B-Instruct --enable-auto-tool-choice --tool-call-parser qwen3_coder
```

No tool parser on your server? Kodex recovers tool calls written as text, or can drive the model entirely through a text protocol.

## Desktop app

The desktop app is a native front end to the same runtime. It shows a live timeline of what the agent reads, runs and changes, an approval dock for each action, and a side-by-side diff review.

<div align="center">
<img src="docs/assets/screenshot-approval.png" alt="Approval dock asking before a command runs" width="820">
</div>

Installers for Windows, macOS and Linux are attached to each [release](https://github.com/mkamranr/kodex/releases/latest). The app runs the `kodex` command from your `PATH`, so install the Python package first.

```bash
kodex desktop                                       # browser mode, no native install
cd apps/desktop && npm ci && npm run tauri build    # build the native app yourself (requires Rust)
```

## Permission profiles

| Action | `read-only` | `ask` (default) | `auto` |
|---|:---:|:---:|:---:|
| Read and search the workspace | ✔ | ✔ | ✔ |
| Edit or create files | ✖ | ask | ✔ |
| Build and test commands | ✖ | ask | ✔ |
| Destructive, network, install or unknown commands | ✖ | ask | ask |
| Paths outside the workspace, secrets, `.git/` writes | ✖ | ✖ | ✖ |

Repository settings can only tighten the policy, never loosen it. Details in [docs/security.md](docs/security.md).

## Configuration

`~/.kodex/config.yaml` (run `kodex config init` for a commented sample):

```yaml
default_model: local-coder
providers:
  - id: local-vllm
    base_url: http://127.0.0.1:8000/v1
    api_key_env: KODEX_LOCAL_API_KEY     # the variable name, never the key itself
    models:
      - id: local-coder
        model_name: Qwen/Qwen3-Coder-30B-A3B-Instruct
        context_window: 65536
        thinking: low                  # reasoning models: off | low | medium | high
execution:
  permission_profile: ask
  trusted_commands: ["npm test", "dotnet build"]
```

Per project, `KODEX.md` holds instructions and conventions, and `.kodex/config.yaml` holds test, build and lint commands.

## Documentation

| Guide | Contents |
|---|---|
| [Command-line reference](docs/cli.md) | Every command, slash commands and exit codes |
| [Configuration](docs/configuration.md) | Providers, routing, skills, workflows, MCP, code index, admin policy |
| [Security model](docs/security.md) | Trust boundaries, enforcement points, sandboxing, audit |
| [Architecture](docs/architecture.md) | Runtime, tools, context engine and front ends |
| [Runtime API](docs/runtime-api.md) | The local HTTP/SSE API used by the desktop app |

## Development

```bash
pip install -e ".[dev]"
pytest -q                                   # unit, integration and end-to-end tests
cd apps/desktop && npm ci && npm test       # desktop UI tests
kodex mock-server --script script.json      # deterministic model server for demos and tests
```

## License

Kodex is licensed under the [Apache License 2.0](LICENSE).
