#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

source "$SCRIPT_DIR/gateway-env.sh"
ainekio_load_environment "$REPO_ROOT"

DATA_DIR="${AINEKIO_GATEWAY_DATA_DIR:-$REPO_ROOT/build/gateway/physical}"
GATEWAY_PYTHON="${AINEKIO_PYTHON:-$REPO_ROOT/.venv/bin/python3}"
export PYTHONPATH="$REPO_ROOT/Master:$REPO_ROOT/Slave/software${PYTHONPATH:+:$PYTHONPATH}"

if [[ -z "${AINEKIO_ENVIRONMENT_ADAPTER_TOKEN:-}" && -n "${MH_ENVIRONMENT_ADAPTER_TOKEN:-}" ]]; then
  export AINEKIO_ENVIRONMENT_ADAPTER_TOKEN="$MH_ENVIRONMENT_ADAPTER_TOKEN"
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user start ainekio-freestyle-api.service >/dev/null 2>&1 || true
  systemctl --user start ainekio-neural-gait.service >/dev/null 2>&1 || true
fi

exec "$GATEWAY_PYTHON" -m gateway.cloud_uplink --data-dir "$DATA_DIR" "$@"
