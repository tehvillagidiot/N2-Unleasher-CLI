#!/usr/bin/env bash
# Native Debian / Ubuntu / Armbian headless installer for N2-Unleasher-CLI.
# Default: user-space install into ~/.local/bin (no sudo required).
# Pass --system with sudo to install system-wide into /usr/local/bin.

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEM_INSTALL=0
for arg in "$@"; do
    case "${arg}" in
        --system)
            SYSTEM_INSTALL=1
            ;;
        -h|--help)
            echo "Usage: $0 [--system]"
            echo "  --system  Install system-wide into /usr/local/bin (requires sudo)"
            exit 0
            ;;
        *)
            echo "ERROR: Unknown option: ${arg}" >&2
            exit 1
            ;;
    esac
done

if (( SYSTEM_INSTALL == 1 )); then
    if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
        echo "ERROR: --system requires sudo / root." >&2
        exit 1
    fi
    BIN_DIR="/usr/local/bin"
    APP_DIR="/usr/local/share/n2-unleasher-cli"
else
    BIN_DIR="${HOME}/.local/bin"
    APP_DIR="${HOME}/.local/share/n2-unleasher-cli"
fi

echo "Installing N2-Unleasher-CLI (headless, zero-GTK)..."
echo "  Source  : ${SRC_DIR}"
echo "  App dir : ${APP_DIR}"
echo "  Bin dir : ${BIN_DIR}"

mkdir -p "${BIN_DIR}" "${APP_DIR}"

if [[ "${SRC_DIR}" != "${APP_DIR}" ]]; then
    rm -rf "${APP_DIR}/n2_unleasher"
    cp -r "${SRC_DIR}/n2_unleasher" "${APP_DIR}/"
    cp -f "${SRC_DIR}/README.md" "${APP_DIR}/" 2>/dev/null || true
fi

cat > "${BIN_DIR}/n2-unleasher-cli" <<EOF
#!/usr/bin/env python3
import sys
sys.path.insert(0, "${APP_DIR}")
from n2_unleasher.cli import main
main()
EOF

cat > "${BIN_DIR}/n2-unleasher-helper" <<EOF
#!/usr/bin/env python3
import sys
sys.path.insert(0, "${APP_DIR}")
from n2_unleasher.helper import main
main()
EOF

chmod 755 "${BIN_DIR}/n2-unleasher-cli" "${BIN_DIR}/n2-unleasher-helper"

echo "N2-Unleasher-CLI installed successfully!"
echo "Run interactive menu : sudo ${BIN_DIR}/n2-unleasher-cli"
echo "Run live monitor     : ${BIN_DIR}/n2-unleasher-cli monitor --interval 500"
echo "Run self-test        : ${BIN_DIR}/n2-unleasher-cli --selftest"
