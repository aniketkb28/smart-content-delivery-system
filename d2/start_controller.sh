#!/bin/bash
# Starts the Ryu controller for manual runs / demos.
# Usage: ./start_controller.sh [policy]      policy = static | rr | least | aware
# Optional env: REBALANCE=0|1  HB_MODE=udp|file  POLL=1.0  HB_TIMEOUT=2.0
cd "$(dirname "$0")" || exit 1
export POLICY=${1:-aware}
export METRICS_FILE=${METRICS_FILE:-/tmp/cds_metrics.jsonl}
RYU=$(command -v ryu-manager || echo "$HOME/.local/bin/ryu-manager")
rm -f "$METRICS_FILE"
echo "Starting Ryu controller: policy=$POLICY (listening on 6633)"
exec "$RYU" --ofp-tcp-listen-port 6633 controller.py
