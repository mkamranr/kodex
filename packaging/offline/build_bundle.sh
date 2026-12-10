#!/usr/bin/env bash
# Build an offline (air-gapped) installation bundle for Kodex.
#
# Run on a CONNECTED machine with the SAME OS, CPU architecture and Python minor
# version as the target machines (binary wheels such as pydantic-core are
# platform-specific). Transfer the resulting .tar.gz through your approved process.
#
#   packaging/offline/build_bundle.sh [--sign-key KEY] [python-executable]
#
#   --sign-key KEY   OpenSSH private key used to sign SHA256SUMS (or KODEX_SIGNING_KEY).
#                    Produces SHA256SUMS.sig; installers verify it with --pubkey KEY.pub.
set -euo pipefail
SIGN_KEY="${KODEX_SIGNING_KEY:-}"
PY="python3"
while [ $# -gt 0 ]; do
  case "$1" in
    --sign-key) SIGN_KEY="${2:?--sign-key needs a key file}"; shift ;;
    -*) echo "ERROR: unknown option $1" >&2; exit 2 ;;
    *) PY="$1" ;;
  esac
  shift
done
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/packaging/offline/bundle"
VER="$("$PY" -c 'import sys; print(f"{sys.version_info[0]}{sys.version_info[1]}")')"
PLAT="$("$PY" -c 'import sysconfig; print(sysconfig.get_platform().replace("-", "_").replace(".", "_"))')"
NAME="kodex-offline-py${VER}-${PLAT}"

rm -rf "$OUT/$NAME"
mkdir -p "$OUT/$NAME/wheels"
"$PY" -m pip wheel --quiet "$ROOT" --wheel-dir "$OUT/$NAME/wheels"
cp "$ROOT/packaging/offline/install.sh" "$ROOT/packaging/offline/install.ps1" "$OUT/$NAME/"
cp "$ROOT/README.md" "$OUT/$NAME/"
( cd "$OUT/$NAME/wheels" && sha256sum ./*.whl > ../SHA256SUMS 2>/dev/null || shasum -a 256 ./*.whl > ../SHA256SUMS )
if [ -n "$SIGN_KEY" ]; then
  ssh-keygen -Y sign -q -f "$SIGN_KEY" -n kodex-bundle "$OUT/$NAME/SHA256SUMS"
  echo "Signed: SHA256SUMS.sig (verify with install.sh --pubkey <key>.pub)"
else
  echo "WARNING: bundle is unsigned (pass --sign-key or set KODEX_SIGNING_KEY)." >&2
fi
tar -C "$OUT" -czf "$OUT/$NAME.tar.gz" "$NAME"
echo "Bundle: $OUT/$NAME.tar.gz"
