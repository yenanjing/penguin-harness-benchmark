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

run_shot() {
  # dsh --profile headless prints the final answer; stderr is non-empty on failure.
  if [ -n "$TIMEOUT_SEC" ]; then
    timeout -k 30 "$TIMEOUT_SEC" dsh --profile headless "$task"
  else
    dsh --profile headless "$task"
  fi
}

echo "[dsh-run] starting headless shot at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"
run_shot > "$LOGS/dsh-out-1.txt" 2> "$LOGS/dsh-err-1.txt"
rc=$?
echo "[dsh-run] shot rc=$rc at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"

# Retry once on a fully empty turn (measured dsh failure mode in community runs).
if [ ! -s "$LOGS/dsh-out-1.txt" ] && [ "$rc" -eq 0 ]; then
  echo "[dsh-run] empty turn - retrying once" >> "$LOGS/dsh-run.log"
  run_shot > "$LOGS/dsh-out-2.txt" 2> "$LOGS/dsh-err-2.txt"
  rc=$?
  echo "[dsh-run] retry rc=$rc at $(date -u +%FT%TZ)" >> "$LOGS/dsh-run.log"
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
