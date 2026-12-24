#!/bin/bash
# One dsh headless shot: run the instruction, keep output + session logs.
# Usage: dsh-run.sh <instruction-file> [timeout-seconds] [logs-dir]
set -uo pipefail

TASK_FILE="${1:?instruction file}"
TIMEOUT_SEC="${2:-}"
LOGS="${3:-/tmp/dsh-logs}"

export DSH_HOME="${DSH_HOME:-/opt/dsh-home}"
# hy4 fix: eval containers lack bubblewrap and run kernel 5.4 (no Landlock), so
# the default workspace-write bash sandbox fails closed on every command.
# Run unconfined to match the other harnesses (penguin/pi/codex).
export DSH_PERMISSION_MODE="${DSH_PERMISSION_MODE:-danger-full-access}"
mkdir -p "$LOGS"

task="$(cat "$TASK_FILE")"

# hy4 fix3: one wall-clock deadline covers the whole trial, including the
# empty-turn retry below. The first shot and its retry share the same budget:
# the retry only receives whatever time is left and is skipped once expired.
DEADLINE_NS=""
if [ -n "$TIMEOUT_SEC" ]; then
  DEADLINE_NS=$(( $(date +%s%N) + TIMEOUT_SEC * 1000000000 ))
fi

remaining_sec() {
  # Seconds left on the shared deadline with millisecond precision; 0 = expired.
  # Anything under 1 ms is reported as expired: the value below is truncated to
  # milliseconds, and "0.000" would make GNU timeout disable the limit instead
  # of treating the budget as exhausted.
  local left_ns
  if [ -z "$DEADLINE_NS" ]; then
    echo ""
    return
  fi
  left_ns=$(( DEADLINE_NS - $(date +%s%N) ))
  if [ "$left_ns" -lt 1000000 ]; then
    echo "0"
    return
  fi
  printf '%d.%03d' $(( left_ns / 1000000000 )) $(( (left_ns % 1000000000) / 1000000 ))
}

run_shot() {
  # dsh --profile headless prints the final answer; stderr is non-empty on failure.
  if [ -n "$DEADLINE_NS" ]; then
    local left
    left="$(remaining_sec)"
    if [ "$left" = "0" ]; then
      return 124
    fi
    timeout -k 30 "$left" dsh --profile headless "$task"
  else
    dsh --profile headless "$task"
  fi
}

echo "[dsh-run] starting headless shot at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"
run_shot > "$LOGS/dsh-out-1.txt" 2> "$LOGS/dsh-err-1.txt"
rc=$?
echo "[dsh-run] shot rc=$rc at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"

# Retry once on a fully empty turn (measured dsh failure mode in community runs).
# The retry shares the deadline set above, so it cannot extend the trial budget.
if [ ! -s "$LOGS/dsh-out-1.txt" ] && [ "$rc" -eq 0 ]; then
  left="$(remaining_sec)"
  if [ "$left" = "0" ]; then
    echo "[dsh-run] empty turn - budget exhausted, not retrying" >> "$LOGS/dsh-run.log"
  else
    echo "[dsh-run] empty turn - retrying once (${left:-unbounded}s budget left)" >> "$LOGS/dsh-run.log"
    run_shot > "$LOGS/dsh-out-2.txt" 2> "$LOGS/dsh-err-2.txt"
    rc=$?
    echo "[dsh-run] retry rc=$rc at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"
  fi
fi

cp -r "$DSH_HOME/sessions" "$LOGS/" 2>/dev/null || true

# hy4 fix2: do not mask agent-side execution failures as valid 0-score trials.
# rc=124/137 means the wall-clock budget was exhausted while dsh was still
# working; per task contract the partial workspace is graded, so keep exit 0.
# Any other non-zero rc (429 quota, DNS/network, crash) must surface as a
# trial exception so it is excluded from valid stats and can be retried.
if [ "$rc" -ne 0 ] && [ "$rc" -ne 124 ] && [ "$rc" -ne 137 ]; then
  echo "[dsh-run] failing trial with rc=$rc" >> "$LOGS/dsh-run.log"
  exit "$rc"
fi
exit 0
