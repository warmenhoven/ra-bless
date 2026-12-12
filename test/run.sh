#!/bin/bash
# Drives blessd.py end to end against a real gdb-remote debugserver.
#
#   ./run.sh <simulator-udid> [MB] [exec|noexec]
#
# harness.c stands in for RetroArch: it maps an R-X region, asks to have it
# blessed with brk #0xf00d, then checks every page really was written and
# that its own SIGTRAP handler never fired.  With "exec" it also writes code
# through the R-W mirror and calls it.
#
# It runs in the simulator because macOS will not let a non-interactive
# shell debug host processes, and because TXM does not exist off-device --
# so this proves the debugger side of the protocol, not TXM enforcement.
#
# Needs Xcode and a booted simulator. blessd.py is pure stdlib, so no venv.
set -u

UDID="${1:?usage: run.sh <simulator-udid> [MB] [exec|noexec]}"
MB="${2:-8}"
EXEC="${3:-exec}"

DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${PYTHON:-python3}"
PORT="${PORT:-2345}"
DEBUGSERVER="$(xcode-select -p)/../SharedFrameworks/LLDB.framework/Resources/debugserver"

GATE="$DIR/gate"
OUT="$DIR/harness.out"
LOG="$DIR/blessd.out"
rm -f "$GATE" "$OUT" "$LOG"

xcrun -sdk iphonesimulator clang -target arm64-apple-ios18.0-simulator \
    -g -O0 -o "$DIR/harness" "$DIR/harness.c" || exit 1

# The harness prints its pid then blocks on the gate, so the debugger can
# attach before the first brk.
SIMCTL_CHILD_RA_BLESS_WAIT="$GATE" \
    xcrun simctl spawn "$UDID" "$DIR/harness" "$MB" "$EXEC" >"$OUT" 2>&1 &
SPAWN=$!
for _ in $(seq 1 200); do
    grep -q 'waiting for' "$OUT" 2>/dev/null && break
    sleep 0.1
done
PID=$(sed -n 's/.*pid=\([0-9]*\).*/\1/p' "$OUT" | head -1)
if [ -z "$PID" ]; then
    echo "FAIL: harness never started"; cat "$OUT"; exit 1
fi

# No --attach: blessd attaches itself, which is the only point at which
# debugserver accepts QSetIgnoredExceptions, and is what it does for real.
"$DEBUGSERVER" "127.0.0.1:$PORT" >/dev/null 2>&1 &
DS=$!
# Wait for the socket without connecting to it: debugserver serves a single
# client, so a probe connection satisfies its accept and it exits.
for _ in $(seq 1 100); do
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 && break
    sleep 0.1
done

"$PYTHON" "$DIR/../blessd.py" --remote "127.0.0.1:$PORT" --pid "$PID" ${BLESSD_VERBOSE:+-v} \
    >"$LOG" 2>&1 &
BLESSD=$!
sleep 1
touch "$GATE"

wait $BLESSD
wait $SPAWN
RC=$?
kill $DS 2>/dev/null

cat "$LOG"
echo "---"
cat "$OUT"
rm -f "$GATE"
exit $RC
