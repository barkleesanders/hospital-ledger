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
  "$VERIFY_PYTHON" scripts/run_steps.py "$STEP_QUEUE" || rc=$?
  : > "$STEP_QUEUE"
  return "$rc"
}
