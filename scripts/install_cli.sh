#!/usr/bin/env bash
# Install global `mia` command into ~/.local/bin/mia
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_PY="${APP_ROOT}/.venv/bin/python"
TARGET_DIR="${HOME}/.local/bin"
TARGET_BIN="${TARGET_DIR}/mia"

if [[ ! -x "${VENV_PY}" ]]; then
  echo "Error: ${VENV_PY} not found. Run 'uv sync' in ${APP_ROOT} first." >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}"
cat > "${TARGET_BIN}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
# Preserve caller's current working directory (never cd into MIA source tree)
if [[ "\${MIA_KEEP_PROXY:-0}" != "1" ]]; then
  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
fi
export PYTHONPATH="${APP_ROOT}\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${VENV_PY}" "${APP_ROOT}/agent.py" "\$@"
EOF
chmod +x "${TARGET_BIN}"
echo "Installed global command: ${TARGET_BIN} -> ${APP_ROOT}"
