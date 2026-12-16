Kodex 0.1.1 is a bug-fix release that makes long agent runs more reliable, especially on slower or self-hosted models.

## What's fixed

- **Test commands for new projects.** `run_tests` detects the test command when it runs. Before, a project created during the task (for example in an empty folder) failed with "No test command is configured or detected".
- **Project virtual environments.** The detected Python test command uses the project's `.venv` or `venv` interpreter when there is one. Broken packages in a global Python can no longer break the run. New Python projects are now built in a virtual environment.
- **Stalled agents.** An agent that keeps repeating the same action, or makes edits that change nothing, is asked to re-examine its assumptions after 3 such steps, with thinking turned on for that step. After 6 the task stops with an explanation instead of using up the whole step budget.
- **Failing tests.** When a test keeps failing after a fix, the agent checks whether the test's expected value is right before changing the code again.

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
pip install kodex-0.1.1-py3-none-any.whl
kodex doctor
kodex models add --base-url http://127.0.0.1:8000/v1
```

The desktop app uses the `kodex` command it finds on your `PATH`, so install the Python package first.

The installers are not code-signed yet. Windows SmartScreen and macOS Gatekeeper will warn the first time you open the app. On macOS, right-click the app and choose **Open**.

For everything in the first release, see [v0.1.0](https://github.com/mkamranr/kodex/releases/tag/v0.1.0).
