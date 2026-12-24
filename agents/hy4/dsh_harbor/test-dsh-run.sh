#!/bin/bash
# Boundary tests for the shared wall-clock deadline in dsh-run.sh.
# Stubs `date` and `dsh` on PATH and runs the real dsh-run.sh end to end:
#   1. a sub-millisecond remaining budget is expired, so no shot starts
#   2. an empty first shot with <1 ms left skips the retry
#   3. the empty-turn retry only receives the time left on the deadline
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_SH="$SCRIPT_DIR/dsh-run.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

REAL_DATE="$(command -v date)"
export REAL_DATE

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "ok - $*"; }
assert_contains() { grep -qF -- "$2" "$1" || fail "expected '$2' in $1"; }
assert_not_contains() { ! grep -qF -- "$2" "$1" || fail "unexpected '$2' in $1"; }

cat > "$WORK/fake-date" <<'EOF'
#!/bin/bash
# For +%s%N, return FAKE_BASE_NS plus the next offset from FAKE_OFFSETS_NS
# (comma-separated; the last offset repeats). Other formats use the real date.
if [ "${1:-}" = "+%s%N" ]; then
  n="$(cat "$FAKE_DATE_STATE" 2>/dev/null || echo 0)"
  echo "$((n + 1))" > "$FAKE_DATE_STATE"
  IFS=',' read -r -a offsets <<< "$FAKE_OFFSETS_NS"
  idx="$n"
  if [ "$idx" -ge "${#offsets[@]}" ]; then idx=$(( ${#offsets[@]} - 1 )); fi
  echo $(( FAKE_BASE_NS + offsets[idx] ))
  exit 0
fi
exec "$REAL_DATE" "$@"
EOF

cat > "$WORK/fake-dsh" <<'EOF'
#!/bin/bash
# Record each invocation; sleep per FAKE_DSH_SLEEPS entry (1-based call index).
count_file="$FAKE_DSH_COUNT"
n=$(( $(cat "$count_file" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$count_file"
echo "$n $*" >> "$FAKE_DSH_CALLS"
IFS=',' read -r -a sleeps <<< "${FAKE_DSH_SLEEPS:-0}"
idx=$(( n - 1 ))
if [ "$idx" -ge "${#sleeps[@]}" ]; then idx=$(( ${#sleeps[@]} - 1 )); fi
sleep "${sleeps[$idx]}"
if [ -n "${FAKE_DSH_OUT:-}" ]; then echo "$FAKE_DSH_OUT"; fi
exit 0
EOF
chmod +x "$WORK/fake-date" "$WORK/fake-dsh"

LAST_DIR=""
LAST_ELAPSED_MS=0

# Run dsh-run.sh in a case directory with stubbed date/dsh.
# Args: case_name budget offsets sleeps
run_case() {
  local name="$1" budget="$2" offsets="$3" sleeps="$4"
  local dir="$WORK/$name"
  mkdir -p "$dir/bin" "$dir/logs" "$dir/dsh-home/sessions"
  ln -s "$WORK/fake-date" "$dir/bin/date"
  ln -s "$WORK/fake-dsh" "$dir/bin/dsh"
  echo "test instruction" > "$dir/instruction.md"
  local t0 t1
  t0="$("$REAL_DATE" +%s%N)"
  env \
    PATH="$dir/bin:$PATH" \
    REAL_DATE="$REAL_DATE" \
    FAKE_DATE_STATE="$dir/date.state" \
    FAKE_BASE_NS=1700000000000000000 \
    FAKE_OFFSETS_NS="$offsets" \
    FAKE_DSH_COUNT="$dir/dsh.count" \
    FAKE_DSH_CALLS="$dir/dsh.calls" \
    FAKE_DSH_SLEEPS="$sleeps" \
    DSH_HOME="$dir/dsh-home" \
    bash "$RUN_SH" "$dir/instruction.md" "$budget" "$dir/logs" \
    || fail "$name: dsh-run.sh exited non-zero"
  t1="$("$REAL_DATE" +%s%N)"
  LAST_ELAPSED_MS=$(( (t1 - t0) / 1000000 ))
  LAST_DIR="$dir"
}

dsh_calls() {
  if [ -f "$1/dsh.count" ]; then cat "$1/dsh.count"; else echo 0; fi
}

# 1. 0.5 ms left before the first shot: the budget counts as expired.
run_case subms-before-shot 1 "0,999500000" "0"
[ "$(dsh_calls "$LAST_DIR")" = "0" ] || fail "subms-before-shot: dsh was invoked"
assert_contains "$LAST_DIR/logs/dsh-run.log" "shot rc=124"
assert_not_contains "$LAST_DIR/logs/dsh-run.log" "retrying once"
pass "sub-millisecond remainder before the first shot is treated as expired"

# 2. Empty first shot with 0.5 ms left: the retry is skipped.
run_case subms-before-retry 1 "0,100000000,999500000" "0"
[ "$(dsh_calls "$LAST_DIR")" = "1" ] || fail "subms-before-retry: expected exactly 1 dsh call"
assert_contains "$LAST_DIR/logs/dsh-run.log" "empty turn - budget exhausted, not retrying"
assert_not_contains "$LAST_DIR/logs/dsh-run.log" "retrying once"
pass "sub-millisecond remainder after an empty first shot skips the retry"

# 3. Empty first shot with 700 ms left: the retry gets only 0.700 s and is cut off.
run_case retry-shares-deadline 2 "0,0,1300000000" "1.3,1.4"
[ "$(dsh_calls "$LAST_DIR")" = "2" ] || fail "retry-shares-deadline: expected 2 dsh calls"
assert_contains "$LAST_DIR/logs/dsh-run.log" "retrying once (0.700s budget left)"
assert_contains "$LAST_DIR/logs/dsh-run.log" "retry rc=124"
[ -s "$LAST_DIR/logs/dsh-out-2.txt" ] && fail "retry-shares-deadline: retry output should be empty"
[ "$LAST_ELAPSED_MS" -lt 2800 ] || fail "retry-shares-deadline: took ${LAST_ELAPSED_MS} ms"
pass "retry only receives the remaining deadline (cut off at 0.700 s)"

echo "all dsh-run.sh deadline tests passed"
