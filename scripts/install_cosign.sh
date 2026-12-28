#!/usr/bin/env bash
set -euo pipefail

COSIGN_VERSION="v3.1.7"
COSIGN_SHA256="51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe"
COSIGN_URL="https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64"

tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

curl -fsSL --retry 3 --retry-delay 2 -o "${tmpdir}/cosign" "${COSIGN_URL}"
echo "${COSIGN_SHA256}  ${tmpdir}/cosign" | sha256sum -c -
sudo install -m 0755 "${tmpdir}/cosign" /usr/local/bin/cosign
cosign version
