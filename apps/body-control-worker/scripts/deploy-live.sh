#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
AINEKIO_ROOT="$(cd "$WORKER_DIR/../.." && pwd)"
METAHUMAN_ROOT="$(cd "$AINEKIO_ROOT/../metahuman" 2>/dev/null && pwd || true)"
DATA_DIR="${AINEKIO_GATEWAY_DATA_DIR:-$AINEKIO_ROOT/build/gateway/physical}"

cd "$WORKER_DIR"

echo "1/3 Verifying simulator static bundle..."
if [[ ! -f "$AINEKIO_ROOT/apps/simulator/dist/index.html" ]]; then
  (cd "$AINEKIO_ROOT/apps/simulator" && pnpm --config.pm-on-fail=ignore build)
fi

echo "2/3 Deploying Cloudflare Worker + BodyControlHub Durable Object to body.ainek.io..."
npx wrangler deploy

echo "3/3 Syncing encrypted bootstrap secrets (password verifier, robot tokens, adapter token, room key)..."
ADAPTER_TOKEN="${MH_ENVIRONMENT_ADAPTER_TOKEN:-${AINEKIO_ENVIRONMENT_ADAPTER_TOKEN:-}}"
if [[ -z "$ADAPTER_TOKEN" && -n "$METAHUMAN_ROOT" && -f "$METAHUMAN_ROOT/.env" ]]; then
  ADAPTER_TOKEN="$(python3 -c '
import pathlib
for line in pathlib.Path("'"$METAHUMAN_ROOT"'/.env").read_text().splitlines():
    if line.startswith("MH_ENVIRONMENT_ADAPTER_TOKEN="):
        print(line.split("=", 1)[1].strip().strip("\"").strip("\x27"))
        break
')"
fi

if [[ -n "$ADAPTER_TOKEN" ]]; then
  printf '%s' "$ADAPTER_TOKEN" | npx wrangler secret put ENVIRONMENT_ADAPTER_TOKEN >/dev/null
  echo "  ✓ ENVIRONMENT_ADAPTER_TOKEN synced"
fi

if [[ -f "$DATA_DIR/dashboard-auth.json" ]]; then
  npx wrangler secret put BOOTSTRAP_AUTH_VERIFIER_JSON < "$DATA_DIR/dashboard-auth.json" >/dev/null
  echo "  ✓ BOOTSTRAP_AUTH_VERIFIER_JSON synced"
fi

if [[ -f "$DATA_DIR/robot-tokens.json" ]]; then
  npx wrangler secret put BOOTSTRAP_ROBOT_TOKENS_JSON < "$DATA_DIR/robot-tokens.json" >/dev/null
  echo "  ✓ BOOTSTRAP_ROBOT_TOKENS_JSON synced"
fi

if [[ -f "$DATA_DIR/sensing-controls.json" ]]; then
  SIM_JSON="$(python3 -c '
import json, pathlib
d = json.loads(pathlib.Path("'"$DATA_DIR"'/sensing-controls.json").read_text())
sim = d.get("simulation") or {}
print(json.dumps({
    "model": sim.get("model", "v2"),
    "level": sim.get("level", "v2_lab"),
    "mp": sim.get("mp", "host"),
    "room": sim.get("room", "ainekio-world"),
    "room_key": sim.get("room_key", ""),
    "name": sim.get("display_name", "Ainekio"),
    "auto_standby": sim.get("auto_standby", True),
    "standby_resume_delay_s": sim.get("standby_resume_delay_s", 10.0),
}))
')"
  printf '%s' "$SIM_JSON" | npx wrangler secret put BOOTSTRAP_SIMULATION_JSON >/dev/null
  echo "  ✓ BOOTSTRAP_SIMULATION_JSON synced"
fi

echo "Done! https://body.ainek.io is live 24/7 on Cloudflare Workers + Durable Objects."
