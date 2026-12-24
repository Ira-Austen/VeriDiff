#!/usr/bin/env bash
set -euo pipefail

# VeriDiff Offline Service Entrypoint (§7.1 & §7.5)
MODE=""
DEVICE=""
SMALL_BACKEND=""
MINERU_MODEL_DIR=""
CONFIG_PATH=""
ALLOW_INSECURE_LAN_HTTP=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --local) MODE="local"; shift ;;
    --lan) MODE="lan"; shift ;;
    --device) DEVICE="$2"; shift 2 ;;
    --small-backend) SMALL_BACKEND="$2"; shift 2 ;;
    --mineru-model-dir) MINERU_MODEL_DIR="$2"; shift 2 ;;
    --config) CONFIG_PATH="$2"; shift 2 ;;
    --allow-insecure-lan-http) ALLOW_INSECURE_LAN_HTTP=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$CONFIG_PATH" ]]; then
  CONFIG_PATH="./config/${MODE:-local}.yaml"
fi

export MINERU_TELEMETRY_DISABLED=1
export VERIDIFF_MODE="$MODE"
export VERIDIFF_DEVICE="$DEVICE"
export VERIDIFF_SMALL_BACKEND="$SMALL_BACKEND"
export VERIDIFF_MINERU_MODEL_DIR="$MINERU_MODEL_DIR"
export VERIDIFF_CONFIG="$CONFIG_PATH"
export VERIDIFF_ALLOW_INSECURE_LAN_HTTP="$ALLOW_INSECURE_LAN_HTTP"

if [[ "$MODE" == "lan" && "$ALLOW_INSECURE_LAN_HTTP" -eq 1 ]]; then
  echo "WARNING: Starting LAN mode over unencrypted HTTP (--allow-insecure-lan-http)."
  echo "Only proceed on an air-gapped, physically controlled internal network."
fi

PYTHON_BIN="${VERIDIFF_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x ./python/bin/python3.11 ]]; then
    PYTHON_BIN=./python/bin/python3.11
  elif [[ -x .venv/bin/python ]]; then
    PYTHON_BIN=.venv/bin/python
  else
    PYTHON_BIN=python3
  fi
fi

echo "[VeriDiff] mode=${MODE:-config} device=${DEVICE:-config} config=${CONFIG_PATH}"
exec "$PYTHON_BIN" -m backend.main
