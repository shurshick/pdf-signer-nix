#!/usr/bin/env bash
set -euo pipefail

VERSION="${VERSION:-0.3.0}"
ARTIFACTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/artifacts"

test -x "${ARTIFACTS}/pdf-signer-nix"
test -f "${ARTIFACTS}/pdf-signer-nix_${VERSION}_amd64.deb"
RPM="pdf-signer-nix-${VERSION}-${RELEASE:-1}.x86_64.rpm"
test -s "${ARTIFACTS}/${RPM}"
"${ARTIFACTS}/pdf-signer-nix" --version | grep -Fxq "${VERSION}"
dpkg-deb -c "${ARTIFACTS}/pdf-signer-nix_${VERSION}_amd64.deb" > "${ARTIFACTS}/deb-contents.txt"
grep -q '/usr/bin/pdf-signer-nix' "${ARTIFACTS}/deb-contents.txt"
rm -f "${ARTIFACTS}/deb-contents.txt"
(cd "${ARTIFACTS}" && sha256sum pdf-signer-nix "pdf-signer-nix_${VERSION}_amd64.deb" "${RPM}" > SHA256SUMS.txt)
cat "${ARTIFACTS}/SHA256SUMS.txt"
