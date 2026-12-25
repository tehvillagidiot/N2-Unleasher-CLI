#!/usr/bin/env bash
# Build a Debian package (.deb) for N2-Unleasher (GUI suite) or N2-Unleasher-CLI.
# The package flavour is detected automatically:
#   n2_unleasher/gui.py present  -> n2-unleasher      (GTK3 GUI + CLI + helper)
#   n2_unleasher/gui.py absent   -> n2-unleasher-cli  (headless CLI + helper)
#
# Usage: packaging/build-deb.sh [OUTPUT_DIR]      (default: ./dist)
# Requires only dpkg-deb (part of dpkg); no root needed.

set -euo pipefail
umask 022

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-${SRC}/dist}"

VER="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "${SRC}/n2_unleasher/__init__.py")"
if [[ -z "${VER}" ]]; then
    echo "ERROR: could not read VERSION from n2_unleasher/__init__.py" >&2
    exit 1
fi

if [[ -f "${SRC}/n2_unleasher/gui.py" ]]; then
    PKG="n2-unleasher"
    GUI=1
    CONFLICT="n2-unleasher-cli"
    HOMEPAGE="https://github.com/tehvillagidiot/N2-Unleasher"
    DEPENDS="python3 (>= 3.9), python3-gi, gir1.2-gtk-3.0, gir1.2-gdkpixbuf-2.0, device-tree-compiler, pkexec | policykit-1, libgbm1, libegl1, libgles2"
    SUMMARY="GTK3 overclocking, monitoring and stress-test suite for ODROID S922X boards"
else
    PKG="n2-unleasher-cli"
    GUI=0
    CONFLICT="n2-unleasher"
    HOMEPAGE="https://github.com/tehvillagidiot/N2-Unleasher-CLI"
    DEPENDS="python3 (>= 3.9), device-tree-compiler, libgbm1, libegl1, libgles2"
    SUMMARY="Headless overclocking, monitoring and stress-test CLI for ODROID S922X boards"
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "${STAGE}"' EXIT
ROOT="${STAGE}/${PKG}_${VER}_all"
LIBDIR="/usr/lib/${PKG}"

install -d -m 755 \
    "${ROOT}/DEBIAN" \
    "${ROOT}${LIBDIR}" \
    "${ROOT}/usr/bin" \
    "${ROOT}/usr/share/doc/${PKG}" \
    "${ROOT}/usr/share/${PKG}/recovery"

# Python package
cp -r "${SRC}/n2_unleasher" "${ROOT}${LIBDIR}/"
find "${ROOT}${LIBDIR}" -name '__pycache__' -prune -exec rm -rf {} +
find "${ROOT}${LIBDIR}" -type d -exec chmod 755 {} +
find "${ROOT}${LIBDIR}" -type f -exec chmod 644 {} +

# Launchers resolve the library relative to their own location, so an
# extracted (dpkg-deb -x) tree can be tested without installing.
make_launcher() {
    local name="$1" module="$2"
    cat > "${ROOT}/usr/bin/${name}" <<EOF
#!/usr/bin/python3
import os
import sys

sys.dont_write_bytecode = True
_here = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(_here, "..", "lib", "${PKG}")))
from n2_unleasher.${module} import main  # noqa: E402

main()
EOF
    chmod 755 "${ROOT}/usr/bin/${name}"
}

make_launcher n2-unleasher-cli cli
make_launcher n2-unleasher-helper helper
if (( GUI == 1 )); then
    make_launcher n2-unleasher gui
    install -d -m 755 "${ROOT}/usr/share/applications"
    install -m 644 "${SRC}/desktop/n2-unleasher.desktop" "${ROOT}/usr/share/applications/n2-unleasher.desktop"
fi

# Recovery kit (Windows BL2 restore) and docs
install -m 644 "${SRC}/recovery/bl2.stock.bin" "${ROOT}/usr/share/${PKG}/recovery/"
install -m 644 "${SRC}/recovery/restore-bl2-sd.ps1" "${ROOT}/usr/share/${PKG}/recovery/"
install -m 644 "${SRC}/README.md" "${ROOT}/usr/share/doc/${PKG}/README.md"
cat > "${ROOT}/usr/share/doc/${PKG}/copyright" <<EOF
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: ${PKG}
Source: ${HOMEPAGE}

Files: *
Copyright: 2026 tehvillagidiot
License: MIT

Files: usr/share/${PKG}/recovery/bl2.stock.bin
Copyright: Hardkernel Co., Ltd. / Amlogic, Inc.
License: other
 Stock vendor BL2 bootloader image, redistributed unmodified for recovery
 purposes only. Subject to its original vendor/upstream terms.

License: MIT
$(sed -e 's/^$/./' -e 's/^/ /' "${SRC}/LICENSE")
EOF
chmod 644 "${ROOT}/usr/share/doc/${PKG}/copyright"

# Maintainer scripts: remove bytecode caches Python may create when run as root.
# Saved state in /var/lib/n2-unleasher (incl. the stock BL2 backup) is never removed.
cat > "${ROOT}/DEBIAN/prerm" <<EOF
#!/bin/sh
set -e
rm -rf "\${DPKG_ROOT:-}${LIBDIR}/n2_unleasher/__pycache__"
exit 0
EOF
chmod 755 "${ROOT}/DEBIAN/prerm"

SIZE_KB="$(du -sk --exclude=DEBIAN "${ROOT}" | cut -f1)"
cat > "${ROOT}/DEBIAN/control" <<EOF
Package: ${PKG}
Version: ${VER}
Section: utils
Priority: optional
Architecture: all
Maintainer: tehvillagidiot <tehvillagidiot@users.noreply.github.com>
Installed-Size: ${SIZE_KB}
Depends: ${DEPENDS}
Recommends: mlucas, systemd
Conflicts: ${CONFLICT}
Replaces: ${CONFLICT}
Homepage: ${HOMEPAGE}
Description: ${SUMMARY}
 Monitors, stress-tests and reversibly overclocks Amlogic S922X / G12B
 boards (ODROID-N2, N2+, N2L and GO Ultra): CPU and GPU overclocking via
 device-tree overlays, DDR4 BL2 frequency and timing straps, live
 telemetry, integrated Mlucas CPU/RAM and Mali-G52 3D GPU stress tests,
 and a Windows SD-card BL2 recovery kit.
EOF
chmod 644 "${ROOT}/DEBIAN/control"

( cd "${ROOT}" && find usr -type f -print0 | sort -z | xargs -0 md5sum ) > "${ROOT}/DEBIAN/md5sums"
chmod 644 "${ROOT}/DEBIAN/md5sums"

mkdir -p "${OUT}"
DEB="${OUT}/${PKG}_${VER}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "${ROOT}" "${DEB}" >/dev/null
echo "Built ${DEB}"
