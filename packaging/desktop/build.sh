#!/usr/bin/env bash
# Build the Kodex desktop installers on macOS or Linux (Tauri 2).
#
#   packaging/desktop/build.sh [--sign-key KEY]
#
# Output: apps/desktop/src-tauri/target/release/bundle/... plus packaging/desktop/dist/ with
# copies of the installers, SHA256SUMS and (with --sign-key / KODEX_SIGNING_KEY) SHA256SUMS.sig.
#
# Code signing hooks (all optional, read from the environment; unsigned builds are fine for local use):
#   macOS   APPLE_SIGNING_IDENTITY             codesign identity, e.g. "Developer ID Application: Org (TEAMID)"
#           APPLE_ID, APPLE_PASSWORD, APPLE_TEAM_ID   notarization (app-specific password)
#           or APPLE_API_ISSUER, APPLE_API_KEY, APPLE_API_KEY_PATH   notarization with an App Store Connect key
#   Linux   no platform signing; use --sign-key so users can verify SHA256SUMS.
# Tauri reads the APPLE_* variables itself; this script only reports what will happen.
set -euo pipefail
SIGN_KEY="${KODEX_SIGNING_KEY:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --sign-key) SIGN_KEY="${2:?--sign-key needs a key file}"; shift ;;
    *) echo "ERROR: unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APP="$ROOT/apps/desktop"
DIST="$ROOT/packaging/desktop/dist"

case "$(uname -s)" in
  Darwin)
    BUNDLES="app,dmg"
    if [ -n "${APPLE_SIGNING_IDENTITY:-}" ]; then echo "macOS: signing as $APPLE_SIGNING_IDENTITY"
    else echo "WARNING: APPLE_SIGNING_IDENTITY not set: the app will be unsigned (Gatekeeper will warn)." >&2; fi
    if [ -n "${APPLE_ID:-}${APPLE_API_KEY:-}" ]; then echo "macOS: notarization enabled"
    else echo "WARNING: no notarization credentials: the dmg will not be notarized." >&2; fi
    ;;
  Linux) BUNDLES="appimage,deb" ;;
  *) echo "ERROR: use build.ps1 on Windows." >&2; exit 2 ;;
esac

(cd "$APP" && npm ci && npm run tauri build -- --bundles "$BUNDLES")

rm -rf "$DIST" && mkdir -p "$DIST"
find "$APP/src-tauri/target/release/bundle" -maxdepth 2 -type f \
  \( -name '*.dmg' -o -name '*.AppImage' -o -name '*.deb' \) -exec cp {} "$DIST/" \;
( cd "$DIST" && { sha256sum ./* 2>/dev/null || shasum -a 256 ./*; } > SHA256SUMS )
if [ -n "$SIGN_KEY" ]; then
  ssh-keygen -Y sign -q -f "$SIGN_KEY" -n kodex-bundle "$DIST/SHA256SUMS"
  echo "Signed: $DIST/SHA256SUMS.sig"
fi
echo "Installers: $DIST"
