#!/bin/bash
# Runs every (scenario x policy) experiment: starts the right controller,
# runs experiment.py inside Mininet, stops the controller, saves the logs.
#
# Usage:   ./run_experiments.sh [repetitions]            (default 1)
# Subset:  POLICIES="static aware" SCENARIOS="linkfail" ./run_experiments.sh 1
# Smoke:   TIME_SCALE=0.25 ./run_experiments.sh 1        (4x faster, for testing)
#
# Needs sudo for Mininet; run "sudo -v" first so the password prompt does not
# interrupt a long run.  The controller itself runs as your normal user.

cd "$(dirname "$0")" || exit 1
REPS=${1:-1}
POLICIES=${POLICIES:-"static rr least aware"}
SCENARIOS=${SCENARIOS:-"normal congestion linkfail serverfail"}
TIME_SCALE=${TIME_SCALE:-1}
PORT=6633
export METRICS_FILE=/tmp/cds_metrics.jsonl

RYU=$(command -v ryu-manager || echo "$HOME/.local/bin/ryu-manager")
[ -x "$RYU" ] || { echo "ryu-manager not found (see README: installation)"; exit 1; }
sudo -v || exit 1

failed=()
for scen in $SCENARIOS; do
  for pol in $POLICIES; do
    for run in $(seq 1 "$REPS"); do
      echo "=== scenario=$scen policy=$pol run=$run ==="
      sudo mn -c >/dev/null 2>&1
      rm -f "$METRICS_FILE"
      POLICY=$pol "$RYU" --ofp-tcp-listen-port $PORT controller.py \
          > "/tmp/ryu_${pol}.log" 2>&1 &
      RYU_PID=$!
      for _ in $(seq 1 20); do                       # wait until it listens
        ss -ltn 2>/dev/null | grep -q ":$PORT " && break
        sleep 0.5
      done
      if ! kill -0 $RYU_PID 2>/dev/null; then
        echo "controller failed to start; see /tmp/ryu_${pol}.log"
        failed+=("$scen/$pol/run$run"); continue
      fi
      sudo env METRICS_FILE="$METRICS_FILE" python3 experiment.py \
          --policy "$pol" --scenario "$scen" --run "$run" \
          --time-scale "$TIME_SCALE" || failed+=("$scen/$pol/run$run")
      kill $RYU_PID 2>/dev/null; wait $RYU_PID 2>/dev/null
      cp "/tmp/ryu_${pol}.log" "results/$scen/$pol/run$run/controller.log" 2>/dev/null
      sudo mn -c >/dev/null 2>&1
    done
  done
done

echo
if [ ${#failed[@]} -eq 0 ]; then
  echo "All experiments finished. Next: python3 analyze.py"
else
  echo "These runs failed: ${failed[*]}"
fi
