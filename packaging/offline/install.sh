#!/usr/bin/env bash
# Install Kodex from an offline bundle. No network access is used.
#
#   ./install.sh [--pubkey FILE] [--require-signature] [--skip-verify] [--verify-only] [install-dir]
#
#   --pubkey FILE         OpenSSH public key of the bundle signer, obtained out of band (or KODEX_BUNDLE_PUBKEY).
#                         The bundle's SHA256SUMS.sig must then be a valid signature by that key.
#   --require-signature   Fail unless a signature is verified (implied by --pubkey).
#   --skip-verify         Install without verifying checksums or signature (not recommended).
#   --verify-only         Verify the bundle and exit.
#   install-dir           Default: ~/.kodex/venv
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SKIP_VERIFY=0
VERIFY_ONLY=0
REQUIRE_SIG=0
PUBKEY="${KODEX_BUNDLE_PUBKEY:-}"
DEST=""
while [ $# -gt 0 ]; do
  case "$1" in
    --skip-verify) SKIP_VERIFY=1 ;;
    --verify-only) VERIFY_ONLY=1 ;;
    --require-signature) REQUIRE_SIG=1 ;;
    --pubkey) PUBKEY="${2:?--pubkey needs a file}"; shift ;;
    -*) echo "ERROR: unknown option $1" >&2; exit 2 ;;
    *) DEST="$1" ;;
  esac
  shift
done
DEST="${DEST:-$HOME/.kodex/venv}"
PY="${PYTHON:-python3}"
NAMESPACE="kodex-bundle"

fail() { echo "ERROR: $*" >&2; exit 1; }

if [ "$SKIP_VERIFY" -eq 1 ]; then
  echo "WARNING: verification skipped (--skip-verify)." >&2
else
  [ -f "$HERE/SHA256SUMS" ] || fail "SHA256SUMS is missing from the bundle."

  # 1. Signature over SHA256SUMS (authenticity), when a signer key is provided or required.
  if [ -n "$PUBKEY" ] || [ "$REQUIRE_SIG" -eq 1 ]; then
    [ -n "$PUBKEY" ] || fail "--require-signature needs --pubkey FILE (the signer's public key)."
    [ -f "$PUBKEY" ] || fail "public key not found: $PUBKEY"
    [ -f "$HERE/SHA256SUMS.sig" ] || fail "the bundle is not signed (SHA256SUMS.sig missing)."
    command -v ssh-keygen >/dev/null || fail "ssh-keygen (OpenSSH 8.0+) is needed to verify the signature."
    SIGNERS="$(mktemp)"
    trap 'rm -f "$SIGNERS"' EXIT
    printf 'kodex-signer namespaces="%s" %s\n' "$NAMESPACE" "$(cut -d' ' -f1,2 "$PUBKEY")" > "$SIGNERS"
    ssh-keygen -Y verify -f "$SIGNERS" -I kodex-signer -n "$NAMESPACE" -s "$HERE/SHA256SUMS.sig" \
      < "$HERE/SHA256SUMS" >/dev/null 2>&1 || fail "signature verification FAILED: do not install this bundle."
    echo "Signature verified." >&2
  elif [ -f "$HERE/SHA256SUMS.sig" ]; then
    echo "WARNING: the bundle is signed but no --pubkey was given, so the signature was not checked." >&2
  fi

  # 2. Every wheel must be listed (pip would install an unlisted wheel from the directory).
  for whl in "$HERE"/wheels/*.whl; do
    name="$(basename "$whl")"
    # Exact match on the file field ("<hash>  ./name" or "<hash> *name"); portable to BSD/macOS tools.
    awk -v n="$name" '{ f = $2; sub(/^\*/, "", f); sub(/^\.\//, "", f); if (f == n) found = 1 } END { exit !found }' \
      "$HERE/SHA256SUMS" || fail "wheel not listed in SHA256SUMS: $name"
  done

  # 3. Checksums (integrity).
  if command -v sha256sum >/dev/null; then
    (cd "$HERE/wheels" && sha256sum -c --quiet ../SHA256SUMS) || fail "checksum mismatch."
  elif command -v shasum >/dev/null; then
    (cd "$HERE/wheels" && shasum -a 256 -c --quiet ../SHA256SUMS) || fail "checksum mismatch."
  else
    echo "ERROR: neither sha256sum nor shasum is available to verify the bundle." >&2
    echo "Install one, or re-run with --skip-verify to install unverified wheels." >&2
    exit 1
  fi
  echo "Checksums verified." >&2
fi

[ "$VERIFY_ONLY" -eq 1 ] && exit 0
"$PY" -m venv "$DEST"
"$DEST/bin/python" -m pip install --quiet --no-index --find-links "$HERE/wheels" kodex
echo "Installed. Add to PATH:  export PATH=\"$DEST/bin:\$PATH\""
echo "Then run:  kodex doctor   and   kodex models add"
