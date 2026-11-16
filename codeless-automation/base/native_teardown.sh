#!/usr/bin/env bash
# Stop everything the framework started, iOS and Android: orchestrators, mint workers (--reap-workers; never an
# interactive session), MCP backends, iOS servers and iproxy, the Android server and forwards. Then delete old
# journal drafts and exit non-zero if anything survived. Orchestrators go first: they would restart the servers.
#
# Usage:
#   bash base/native_teardown.sh                 # orchestrators, MCP, servers, forwards
#   bash base/native_teardown.sh --reap-workers  # also SIGKILL orphaned mint workers
set -u

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEVICE_PORT=8200   # the port xcui-server binds on the phone
SCRATCH_KEEP_DAYS="${CL_SCRATCH_KEEP_DAYS:-14}"
REAP_WORKERS=0
[ "${1:-}" = "--reap-workers" ] && REAP_WORKERS=1

say(){ printf '  %s\n' "$*"; }
reap(){ # reap "<pgrep -f pattern>" "<label>"; SIGKILL because headless claude and xcodebuild ignore SIGTERM
  if pgrep -f "$1" >/dev/null 2>&1; then pkill -9 -f "$1" 2>/dev/null; say "killed: $2"; else say "none: $2"; fi
}

# Mint workers are `claude` processes with -p in their argv, outside our own ancestor chain. They survive
# SIGTERM and restart the stack through MCP recovery, so SIGKILL them and loop until they are gone.
reap_mint_workers(){
  local chain="" p=$$
  while [ "${p:-0}" -gt 1 ]; do chain="$chain $p"; p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' '); done
  local tries=0 any=1
  while [ "$any" = 1 ] && [ "$tries" -lt 6 ]; do
    any=0
    for pid in $(pgrep -x claude 2>/dev/null); do
      case " $chain " in *" $pid "*) continue;; esac                                   # spare self + ancestors
      case " $(ps -o args= -p "$pid" 2>/dev/null) " in *" -p "*) ;; *) continue;; esac  # mint workers only
      kill -9 "$pid" 2>/dev/null && { say "SIGKILL mint worker $pid"; any=1; }
    done
    tries=$((tries+1)); [ "$any" = 1 ] && sleep 1
  done
  # confirm no mint worker outside our own chain remains
  local left=""
  for pid in $(pgrep -x claude 2>/dev/null); do
    case " $chain " in *" $pid "*) continue;; esac
    case " $(ps -o args= -p "$pid" 2>/dev/null) " in *" -p "*) left="$left $pid";; esac
  done
  [ -n "$left" ] && say "warning: mint worker still alive:$left" || say "no mint workers left"
}

echo "== native teardown (device port ${DEVICE_PORT}) =="

echo "-- orchestrators --"
reap "base/run_suite.py" "run_suite.py"
reap "base/run_ai.py"    "run_ai.py"
reap "base/replay_ai.py" "replay_ai.py"

echo "-- headless mint workers --"
if [ "$REAP_WORKERS" = 1 ]; then reap_mint_workers; else say "left alone (pass --reap-workers to SIGKILL orphans)"; fi

echo "-- MCP backends --"
reap "ios/ios_native_mcp.py" "ios_native_mcp"
reap "android/android_native_mcp.py" "android_native_mcp"

echo "-- resident XCUITest servers --"
reap "test-without-building.*XCUIServer" "resident xcodebuild runner(s)"

# only forwards to our device port, so unrelated tunnels survive
echo "-- iproxy forwards --"
reap "iproxy [0-9][0-9]* ${DEVICE_PORT} -u" "iproxy forward(s)"

# android_up.sh stop-all stops the app and the UiAutomator2 server on every phone and removes the forwards
echo "-- Android (UiAutomator2) --"
if command -v adb >/dev/null 2>&1; then
  bash "$REPO/android/android_up.sh" stop-all 2>&1 | sed 's/^/  /'
else
  say "no adb on this host — nothing Android to stop"
fi

# .tmp/ and .rejected/ grow by one draft per mint; recent ones help diagnose a failed mint
echo "-- mint scratch --"
swept=$(find "$REPO"/journals/*/.tmp "$REPO"/journals/*/.rejected \
             -name '*.jsonl' -mtime "+${SCRATCH_KEEP_DAYS}" -delete -print 2>/dev/null | wc -l | tr -d ' ')
say "swept ${swept:-0} scratch journal(s) older than ${SCRATCH_KEEP_DAYS}d"

# a missed mint worker would have restarted something by now
sleep 2
echo "== verify clean =="
bad=0
for chk in "base/run_suite.py" "base/run_ai.py" "base/replay_ai.py" \
           "ios/ios_native_mcp.py" "test-without-building.*XCUIServer" \
           "iproxy [0-9][0-9]* ${DEVICE_PORT} -u" "android/android_native_mcp.py" \
           "am instrument -w -e disableAnalytics true io.appium.uiautomator2.server"; do
  n=$(pgrep -f "$chk" 2>/dev/null | wc -l | tr -d " ")
  if [ "${n:-0}" -gt 0 ]; then echo "  still alive (${n}): ${chk}"; bad=1; else echo "  clean: ${chk}"; fi
done
# Leftover servers: each platform's local ports (base + i per connected phone, at least one), and only a port
# whose /status is ours counts.
ios_count=$(idevice_id -l 2>/dev/null | grep -c . | tr -d ' ')
android_count=$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device"' | grep -c . | tr -d ' ')
check_ports(){ # check_ports <base> <count> <marker in /status>
  local i=0 count=$2 port body
  [ "${count:-0}" -lt 1 ] && count=1
  while [ "$i" -lt "$count" ]; do
    port=$(($1 + i))
    body=$(curl -s -m 2 "http://localhost:${port}/status" 2>/dev/null)
    case "$body" in
      *"$3"*) echo "  still listening :${port}"; bad=1 ;;
      *) echo "  free: :${port}" ;;
    esac
    i=$((i + 1))
  done
}
# CL_SERVER_PORT_BASE belongs to the platform this session runs (CL_PLATFORM, default ios); the other keeps its default.
ios_base=8200
android_base=8300
if [ -n "${CL_SERVER_PORT_BASE:-}" ]; then
  if [ "${CL_PLATFORM:-ios}" = "android" ]; then android_base=$CL_SERVER_PORT_BASE; else ios_base=$CL_SERVER_PORT_BASE; fi
fi
check_ports "$ios_base" "$ios_count" "xcui-server"
check_ports "$android_base" "$android_count" "UiAutomator2"

if [ "$bad" = 0 ]; then
  echo "== clean: phones idle, nothing holding a port or device =="; exit 0
else
  echo "== not clean: likely an orphaned mint worker re-spawning the stack. Re-run with --reap-workers, or"
  echo "   check 'pgrep -x claude' for a worker (its argv has -p) that it did not reach. =="; exit 1
fi
