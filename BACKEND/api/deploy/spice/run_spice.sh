#!/usr/bin/env bash
# Spice runtime for compose. Boots a stub spicepod if the shared volume is
# empty, then restarts spiced when the API rewrites spicepod.yaml / secrets.
#
# Pods-watcher is off by default: Docker hosts often hit inotify limits.
# Set SPICE_PODS_WATCHER=1 to enable it.
set -euo pipefail

cd /app
mkdir -p /app/tmp /app/.spice

if [[ ! -f spicepod.yaml ]]; then
  cat > spicepod.yaml <<'EOF'
version: v2
kind: Spicepod
name: proactive_groups
secrets:
- from: env
  name: env
  params:
    file_path: ./.env
datasets: []
EOF
  echo "[spice] wrote stub spicepod.yaml"
fi

if [[ ! -f .env ]]; then
  touch .env
fi

SPICE_BIN="${SPICE_BIN:-/usr/local/bin/spiced}"
SPICE_ARGS=(--http 0.0.0.0:8090)
if [[ "${SPICE_PODS_WATCHER:-0}" == "1" ]]; then
  SPICE_ARGS=(--pods-watcher-enabled "${SPICE_ARGS[@]}")
fi

file_stamp() {
  stat -c %Y "$1" 2>/dev/null || echo ""
}

start_spice() {
  echo "[spice] starting ${SPICE_BIN} ${SPICE_ARGS[*]}"
  "${SPICE_BIN}" "${SPICE_ARGS[@]}" &
  SPICE_PID=$!
}

stop_spice() {
  if [[ -n "${SPICE_PID:-}" ]] && kill -0 "${SPICE_PID}" 2>/dev/null; then
    echo "[spice] stopping pid=${SPICE_PID}"
    kill "${SPICE_PID}" 2>/dev/null || true
    wait "${SPICE_PID}" 2>/dev/null || true
  fi
}

trap 'stop_spice; exit 0' INT TERM

start_spice

LAST_YAML="$(file_stamp spicepod.yaml)"
LAST_ENV="$(file_stamp .env)"
LAST_MARK="$(file_stamp .spice_secrets_changed)"

while true; do
  CUR_YAML="$(file_stamp spicepod.yaml)"
  CUR_ENV="$(file_stamp .env)"
  CUR_MARK="$(file_stamp .spice_secrets_changed)"
  if [[ "$CUR_YAML" != "$LAST_YAML" || "$CUR_ENV" != "$LAST_ENV" || "$CUR_MARK" != "$LAST_MARK" ]]; then
    LAST_YAML="$CUR_YAML"
    LAST_ENV="$CUR_ENV"
    LAST_MARK="$CUR_MARK"
    echo "[spice] spicepod/secrets changed — restarting"
    stop_spice
    sleep 1
    start_spice
  elif ! kill -0 "${SPICE_PID}" 2>/dev/null; then
    echo "[spice] exited — restarting"
    start_spice
  fi
  sleep 2
done
