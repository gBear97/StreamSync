#!/bin/bash
#
# Run StreamSync's canonical automated test suite.
#
#   bash ci/run_tests.sh
#   PYTHON=python3 bash ci/run_tests.sh
#
# Shared by tests.yml, build-macos-app.yml and release.yml so every runner
# and architecture executes the same tests and newly added test_*.py files
# are discovered automatically. Skips manual live-desktop Mac suites
# (test_macapp_live.py, and test_macwindowctl.py unless it supports
# non-live unit mode). On headless Linux, wraps Tk GUI suites in xvfb-run.

set -euo pipefail

cd "$(dirname "$0")/.."

if [ -n "${PYTHON:-}" ]; then
    PY="$PYTHON"
elif command -v python >/dev/null 2>&1; then
    PY="python"
else
    PY="python3"
fi

ORDERED=(
    test_audio_capture
    test_picture_timing
    test_players
    test_controller
    test_audio_matcher
    test_fingerprint
    test_relay
    test_relay_tls
    test_session
    test_follow
    test_tunnel
    test_updater
    test_netcerts
    test_diagnostics
    test_singleinstance
    test_macswap
    test_winswap
    test_windowctl
    test_videomouse
    test_widgets
    test_updateflow
    test_ui
)

is_listed() {
    local item
    for item in "${ORDERED[@]}"; do
        [ "$item" = "$1" ] && return 0
    done
    return 1
}

TESTS=()
for t in "${ORDERED[@]}"; do
    [ -f "$t.py" ] && TESTS+=("$t")
done

for f in test_*.py; do
    [ -f "$f" ] || continue
    t="${f%.py}"
    if is_listed "$t"; then
        continue
    fi
    if [ "$t" = "test_macapp_live" ]; then
        continue
    fi
    if [ "$t" = "test_macwindowctl" ] && ! grep -q -- '--live' "$f"; then
        continue
    fi
    TESTS+=("$t")
done

is_linux=0
if [ "${RUNNER_OS:-}" = "Linux" ] || [ "$(uname -s)" = "Linux" ]; then
    is_linux=1
fi

for t in "${TESTS[@]}"; do
    echo "=== $t"
    case "$t" in
        test_ui|test_widgets|test_updateflow)
            if [ "$is_linux" -eq 1 ] && [ -z "${DISPLAY:-}" ] && command -v xvfb-run >/dev/null 2>&1; then
                xvfb-run -a -s "-screen 0 1280x1024x24" "$PY" "$t.py"
            else
                "$PY" "$t.py"
            fi
            ;;
        *)
            "$PY" "$t.py"
            ;;
    esac
done
