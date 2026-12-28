#!/usr/bin/env bash
set -euo pipefail

COSIGN_VERSION="v2.6.6"
COSIGN_SHA256="5fa3aa8eb78b8bdb29f129ee080a7581b411fa2240e270174f8b0ce18ef78905"
COSIGN_URL="https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64"

tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

curl -fsSL --retry 3 --retry-delay 2 -o "${tmpdir}/cosign" "${COSIGN_URL}"
echo "${COSIGN_SHA256}  ${tmpdir}/cosign" | sha256sum -c -
sudo install -m 0755 "${tmpdir}/cosign" /usr/local/bin/cosign
cosign version
