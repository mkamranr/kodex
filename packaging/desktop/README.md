# Desktop installers

The desktop app (`apps/desktop`) is a Tauri 2 shell around the same `kodex serve` runtime as the CLI.
The installers contain the shell only. The Python runtime is installed separately: with `pip install kodex`, or
from the signed offline bundle (`packaging/offline`). At startup the shell looks for `kodex` in this order:
1. `KODEX_BIN`
2. Next to the app executable (`kodex`, or `kodex-runtime/{bin,Scripts}/kodex`)
3. `~/.kodex/venv`, where the offline installer puts it by default
4. `PATH`

| Platform | Script | Output | Platform signing |
|---|---|---|---|
| Windows 10/11 | `build.ps1` | `.msi` (WiX) and NSIS `-setup.exe` | Authenticode via `KODEX_WINDOWS_CERT_THUMBPRINT` (+ `KODEX_WINDOWS_TIMESTAMP_URL`) or `KODEX_WINDOWS_SIGN_COMMAND` (`%1` = file) |
| macOS 13+ | `build.sh` | `.app` and `.dmg` | `APPLE_SIGNING_IDENTITY` for codesign (hardened runtime); `APPLE_ID`/`APPLE_PASSWORD`/`APPLE_TEAM_ID` or `APPLE_API_*` for notarization |
| Linux | `build.sh` | AppImage and `.deb` | none (verify `SHA256SUMS.sig`) |

Requirements: Node 20+, a stable Rust toolchain and the Tauri prerequisites:
- Windows: WebView2 and MSVC build tools.
- macOS: Xcode command line tools.
- Linux: `libwebkit2gtk-4.1-dev`, `librsvg2-dev`, `patchelf`.

Each script copies the installers to `packaging/desktop/dist/` and writes a `SHA256SUMS` file there. With `--sign-key KEY` (`-SignKey` in PowerShell) or `KODEX_SIGNING_KEY`, it also writes `SHA256SUMS.sig`. That signature uses the same OpenSSH key and namespace (`kodex-bundle`) as the offline bundle, so users verify both the same way:

```bash
printf 'kodex-signer namespaces="kodex-bundle" %s\n' "$(cut -d' ' -f1,2 kodex-signing.pub)" > signers
ssh-keygen -Y verify -f signers -I kodex-signer -n kodex-bundle -s SHA256SUMS.sig < SHA256SUMS
sha256sum -c SHA256SUMS
```

Create the signing key once with `ssh-keygen -t ed25519 -f kodex-signing -C "kodex release"`. Keep the private key in your secret store, and publish `kodex-signing.pub` through a separate channel from the downloads.

## CI matrix

`ci-matrix.example.yml` is a GitHub Actions workflow that shows the release matrix. Copy it to `.github/workflows/` and supply the secrets:
- Tests: pytest, plus `tsc` and vitest for the desktop app.
- Desktop installers: Windows, macOS arm64 and x86_64, and Linux.
- Offline bundles: each OS with Python 3.11 and 3.12. Binary wheels are platform-specific.

It is not enabled in this repository because the signing identities belong to whoever publishes Kodex.
