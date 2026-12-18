#!/usr/bin/env bash
# ralph.sh — External Ralph-loop runner
#
# WHAT THIS SOLVES: Context-rot / crash from one long agent session.
# The loop lives OUTSIDE the agent. Each iteration is a fresh spawn.
# Agent gets a clean context every time; progress is tracked by
# machine-verifiable exit gates (verify.py), NOT by session memory.
#
# KEY INSIGHT (the "Ralph loop"):
#   while ! verify_gate_passes; do
#       spawn_fresh_agent_on_task
#   done
#
# USAGE:
#   ./ralph.sh                          # uses env vars below
#   TASK_CMD="..." VERIFY_CMD="..." ./ralph.sh
#   MAX_ITERS=5 SLEEP=30 ./ralph.sh
#
# ENV VARS (all overridable):
#   TASK_CMD    — command to run the agent/builder (required)
#   VERIFY_CMD  — command that returns 0 on success (required)
#   MAX_ITERS   — iteration cap before giving up (default: 10)
#   SLEEP       — seconds to wait between iterations (default: 5)
#   LOG_DIR     — where to write per-iteration logs (default: ./ralph-logs)
#   TASK_NAME   — human label for this run (default: ralph-task)

set -euo pipefail

# ── CONFIG ─────────────────────────────────────────────────────────────────────
TASK_CMD="${TASK_CMD:-echo 'No TASK_CMD set — set it via env var'}"
VERIFY_CMD="${VERIFY_CMD:-python3 verify.py file_exists /tmp/ralph-done.flag}"
MAX_ITERS="${MAX_ITERS:-10}"
SLEEP="${SLEEP:-5}"
LOG_DIR="${LOG_DIR:-./ralph-logs}"
TASK_NAME="${TASK_NAME:-ralph-task}"

# ── SETUP ──────────────────────────────────────────────────────────────────────
mkdir -p "$LOG_DIR"
RUN_ID="$(date +%Y%m%d_%H%M%S)"
SUMMARY_LOG="$LOG_DIR/${TASK_NAME}_${RUN_ID}_summary.log"

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$msg"
    echo "$msg" >> "$SUMMARY_LOG"
}

log "=== RALPH LOOP START ==="
log "TASK_NAME : $TASK_NAME"
log "TASK_CMD  : $TASK_CMD"
log "VERIFY_CMD: $VERIFY_CMD"
log "MAX_ITERS : $MAX_ITERS"
log "SLEEP     : ${SLEEP}s"
log "LOG_DIR   : $LOG_DIR"

# ── MAIN LOOP ──────────────────────────────────────────────────────────────────
iter=0
while true; do
    iter=$(( iter + 1 ))
    ITER_LOG="$LOG_DIR/${TASK_NAME}_${RUN_ID}_iter${iter}.log"

    log "--- Iteration $iter / $MAX_ITERS ---"

    # 1. Run the task command (fresh agent spawn goes here)
    log "Running TASK_CMD..."
    if bash -c "$TASK_CMD" > "$ITER_LOG" 2>&1; then
        log "TASK_CMD exited 0. Log: $ITER_LOG"
    else
        task_exit=$?
        log "TASK_CMD exited $task_exit (non-zero). Log: $ITER_LOG"
        # Non-zero from task is NOT fatal — verify gate decides if we retry
    fi

    # 2. Run the verify gate
    log "Running VERIFY_CMD..."
    if bash -c "$VERIFY_CMD" >> "$ITER_LOG" 2>&1; then
        log "VERIFY_CMD PASSED — exit gate satisfied."
        log "=== RALPH LOOP DONE (iter $iter) ==="
        exit 0
    else
        verify_exit=$?
        log "VERIFY_CMD returned $verify_exit — gate not yet satisfied."
    fi

    # 3. Check iteration cap
    if (( iter >= MAX_ITERS )); then
        log "MAX_ITERS ($MAX_ITERS) reached without passing gate."
        log "=== RALPH LOOP FAILED ==="
        exit 1
    fi

    # 4. Sleep before next iteration
    log "Sleeping ${SLEEP}s before next iteration..."
    sleep "$SLEEP"
done
