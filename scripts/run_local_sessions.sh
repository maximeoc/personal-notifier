#!/usr/bin/env bash
# Runs the LOCAL-ONLY login helpers one after the other - Lande, Mintos, then
# PeerBerry - and repeats every N hours (default 4). Each helper opens its own
# real Chrome window with a dedicated, persistent profile, logs in, fetches the
# current month and writes the Google Sheet. A platform that fails (or waits for
# input longer than PLATFORM_TIMEOUT) never blocks the next one.
#
# Some steps can still need you (Lande Turnstile / Mintos CAPTCHA, a PeerBerry
# e-mailed code if its browser session expired): run this in a terminal you can
# see, and answer the prompts. Without anyone to answer, the platform just times
# out and the next cycle tries again.
#
# Usage:
#   ./scripts/run_local_sessions.sh            # loop, every 4 hours
#   ./scripts/run_local_sessions.sh --every 6  # loop, every 6 hours
#   ./scripts/run_local_sessions.sh --once     # a single pass (for cron / Task Scheduler)
#
# Cron example (WSL must be running; `sudo service cron start`), every 4 hours:
#   0 */4 * * * /bin/bash /mnt/c/Users/E090154/Documents/personal-notifier/scripts/run_local_sessions.sh --once
#
# Before each pass, scripts/check_code_version.py checks that this folder holds
# all of origin/main_v2 (otherwise the pass is skipped: `git pull` first); after
# it, scripts/check_sheet_health.py checks the "durée" tab of the Google Sheet.
#
# Logs: ~/.personal_notifier_logs/local_sessions.log

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
elif [ -x ".venv/Scripts/python.exe" ]; then
    PYTHON=".venv/Scripts/python.exe"
else
    PYTHON="$(command -v python3 || command -v python)"
fi
[ -n "$PYTHON" ] || { echo "Python introuvable." >&2; exit 1; }

INTERVAL_HOURS=4
ONCE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --once) ONCE=1 ;;
        --every) shift; INTERVAL_HOURS="$1" ;;
        *) echo "Option inconnue: $1" >&2; exit 1 ;;
    esac
    shift
done
case "$INTERVAL_HOURS" in ''|*[!0-9]*) echo "--every attend un nombre d'heures entier." >&2; exit 1 ;; esac

PLATFORM_TIMEOUT="${PLATFORM_TIMEOUT:-20m}"
LOG_DIR="$HOME/.personal_notifier_logs"
LOG_FILE="$LOG_DIR/local_sessions.log"
mkdir -p "$LOG_DIR"

# Under cron there is no desktop session: point Chrome at WSLg.
export DISPLAY="${DISPLAY:-:0}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/mnt/wslg/runtime-dir}"

# Always the current month: an inherited value would process old months.
unset REPORT_DATE REPORT_DATE_MONTHS

# Never two passes at once (e.g. a slow pass overlapping the next cron tick).
exec 9>"/tmp/personal_notifier_local_sessions.lock"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOG_FILE"; }

run_platform() {
    local name="$1" module="$2"
    log "=== $name ==="
    # --foreground keeps the terminal attached so prompts (CAPTCHA, codes) still work.
    timeout --foreground "$PLATFORM_TIMEOUT" "$PYTHON" -u -m "$module" 2>&1 | tee -a "$LOG_FILE"
    local status=${PIPESTATUS[0]}
    if [ "$status" -eq 0 ]; then
        log "$name: OK"
    elif [ "$status" -eq 124 ]; then
        log "$name: TIMEOUT after $PLATFORM_TIMEOUT (waiting for input?)"
    else
        log "$name: FAILED (exit $status)"
    fi
    RESULTS+=("$name=$status")
}

run_pass() {
    RESULTS=()
    # Never a pass with code older than origin/main_v2: stale code damaged the
    # Google Sheet on 2026-12-16 (see scripts/check_code_version.py).
    "$PYTHON" -m scripts.check_code_version 2>&1 | tee -a "$LOG_FILE"
    if [ "${PIPESTATUS[0]}" -ne 0 ]; then
        log "Pass skipped: update this folder (git pull)."
        return
    fi
    run_platform "Lande" "diversification.lande_get_session"
    run_platform "Mintos" "diversification.mintos_get_session"
    run_platform "PeerBerry" "diversification.peerberry_get_session"
    log "Summary: ${RESULTS[*]}"
    # Read-only check of the "durée" tab after this pass's writes (e-mail on anomaly).
    "$PYTHON" -m scripts.check_sheet_health --context "run_local_sessions.sh sur $(hostname)" 2>&1 | tee -a "$LOG_FILE"
}

if ! flock -n 9; then
    echo "Une autre passe est déjà en cours - rien à faire." >&2
    exit 0
fi

if [ "$ONCE" -eq 1 ]; then
    run_pass
    exit 0
fi

while true; do
    run_pass
    log "Next pass in ${INTERVAL_HOURS}h."
    sleep "${INTERVAL_HOURS}h"
done
