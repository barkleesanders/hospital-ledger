# Sourced by scripts/verify.sh. `step <command...>` queues one independent check; `run_steps` runs the whole
# queue at the same time, slowest first (scripts/run_steps.py), and fails when any check failed or did not run.
# A check goes through `step` only when it writes nothing in the repo that another check reads.
# scripts/check_gate_coverage.py reads the `step` lines and refuses a queue that is never run.
STEP_QUEUE="$(mktemp)"
trap 'rm -f "$STEP_QUEUE"' EXIT
step() {
  local line
  printf -v line '%q ' "$@"
  printf '%s\n' "$line" >> "$STEP_QUEUE"
}
run_steps() {
  local rc=0
  # In the background, so a signal to verify.sh reaches the running checks at once.
  "$VERIFY_PYTHON" scripts/run_steps.py "$STEP_QUEUE" &
  STEP_RUNNER=$!
  trap 'kill -TERM "$STEP_RUNNER" 2>/dev/null; wait "$STEP_RUNNER"; exit 143' TERM INT HUP
  wait "$STEP_RUNNER" || rc=$?
  trap - TERM INT HUP
  : > "$STEP_QUEUE"
  return "$rc"
}
