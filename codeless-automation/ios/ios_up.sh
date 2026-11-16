#!/usr/bin/env bash
# Brings up the iOS device server: an iproxy USB forward and the resident xcui-server test, then checks that it
# answers. --reinstall reinstalls the app first (needs CL_APP_IPA or one .ipa in app/).
#
# Usage:
#   ios/ios_up.sh                # bring the stack up (no-op if already up)
#   ios/ios_up.sh --reinstall    # hard-reset the app first (logged-out state), then bring up
#   ios/ios_up.sh --rebuild      # build-for-testing first (after editing the server), then up
#   ios/ios_up.sh status         # print /status (and whether iproxy is running)
#   ios/ios_up.sh stop           # tear down this instance's resident server + iproxy
#   ios/ios_up.sh stop-all       # tear down ALL resident servers + iproxy (every device)
#
# Several phones: one instance per phone, each with its own CL_UDID and local CL_SERVER_PORT (8200+i), all forwarded
# to device port 8200. `stop` targets this phone only; `stop-all` everything.
set -uo pipefail

# Sorted, as ai_config.resolve_udid() does: `idevice_id -l` order is not stable, and the Python side must pick the
# same phone.
UDID="${CL_UDID:-$(idevice_id -l 2>/dev/null | sort | head -1)}"
PORT="${CL_SERVER_PORT:-8200}"
DEVICE_PORT=8200   # the port xcui-server binds on the phone
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The app under test: CL_BUNDLE_ID wins, else the iOS bundle id in app/app.json.
BUNDLE="${CL_BUNDLE_ID:-$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("ios", {}).get("bundle_id", ""))' "${REPO}/app/app.json" 2>/dev/null)}"
# The server project: CL_XCUI_PROJECT, else xcui-server/ next to this repo.
PROJ_DIR="${CL_XCUI_PROJECT:-$(dirname "$REPO")/xcui-server}"
# CL_MAIN_TIMEOUT clamped to 5-60 s; ios/ios_timeouts.py applies the same clamp to the client.
main_timeout() {
  local t="${CL_MAIN_TIMEOUT:-25}"
  case "$t" in ''|*[!0-9]*) echo "!! CL_MAIN_TIMEOUT='$t' is not a whole number of seconds; using 25" >&2; t=25 ;; esac
  if [ "$t" -lt 5 ]; then echo "!! CL_MAIN_TIMEOUT=$t is below 5 s; using 5" >&2; t=5; fi
  if [ "$t" -gt 60 ]; then echo "!! CL_MAIN_TIMEOUT=$t is above 60 s; using 60" >&2; t=60; fi
  echo "$t"
}
require_project() {
  if [ ! -d "$PROJ_DIR/XCUIServer.xcodeproj" ]; then
    echo "!! xcui-server not found (no XCUIServer.xcodeproj in ${PROJ_DIR}) — clone it next to this repo as" \
         "xcui-server/, or set CL_XCUI_PROJECT=/path/to/xcui-server" >&2
    exit 1
  fi
  if [ -z "$BUNDLE" ]; then
    echo "!! no iOS bundle id — set ios.bundle_id in app/app.json (or CL_BUNDLE_ID)" >&2
    exit 1
  fi
}
BASE="http://localhost:${PORT}"
LOG="${TMPDIR:-/tmp}/cl_resident_server_${PORT}.log"   # per-instance log (one device per local port)
UDID_FILE="${TMPDIR:-/tmp}/cl_resident_server_${PORT}.udid"  # which device this port drives (read by device_ops)
DEST="id=${UDID}"

status_json() { curl -s -m 5 "$BASE/status" 2>/dev/null; }
# /status names the server, so another service on the port never passes for it.
is_up()       { status_json | grep -q 'xcui-server'; }
iproxy_pid()  { pgrep -f "iproxy ${PORT} ${DEVICE_PORT} -u ${UDID}" | head -1; }

start_iproxy() {
  if [ -n "$(iproxy_pid)" ]; then
    echo "  iproxy already forwarding :${PORT} (pid $(iproxy_pid))"
  else
    echo "  starting iproxy ${PORT} -> device ${DEVICE_PORT} (UDID ${UDID}) ..."
    iproxy "${PORT}" "${DEVICE_PORT}" -u "${UDID}" >/dev/null 2>&1 &
    sleep 1
  fi
}

find_xctestrun() {
  ls -t "${PROJ_DIR}/build/Build/Products/"*.xctestrun 2>/dev/null | head -1
}

rebuild() {
  echo "== build-for-testing (picks up server edits) ..."
  # pipefail keeps xcodebuild's exit code through `| tail`.
  local rc team=()
  [ -n "${CL_DEVELOPMENT_TEAM:-}" ] && team=("DEVELOPMENT_TEAM=${CL_DEVELOPMENT_TEAM}")
  ( cd "${PROJ_DIR}" && set -o pipefail && xcodebuild build-for-testing -project XCUIServer.xcodeproj \
      -scheme XCUIServer -destination "${DEST}" -derivedDataPath build \
      -allowProvisioningUpdates ${team[@]+"${team[@]}"} 2>&1 | tail -2 )
  rc=$?
  keep_no_attachments
  return $rc
}

# The resident test never succeeds, so "deleteOnSuccess" attachments would pile up on the phone forever.
keep_no_attachments() {
  local f
  for f in "${PROJ_DIR}"/build/Build/Products/*.xctestrun; do
    [ -f "$f" ] || continue
    python3 - "$f" <<'PY'
import plistlib, sys
path = sys.argv[1]
with open(path, "rb") as fh:
    root = plistlib.load(fh)
n = 0
def walk(node):
    global n
    if isinstance(node, dict):
        for k in ("SystemAttachmentLifetime", "UserAttachmentLifetime"):
            if k in node and node[k] != "keepNever":
                node[k] = "keepNever"; n += 1
        for v in node.values(): walk(v)
    elif isinstance(node, list):
        for v in node: walk(v)
walk(root)
with open(path, "wb") as fh:
    plistlib.dump(root, fh)
print(f"  xctestrun: {n} attachment lifetime(s) set to keepNever ({path.rsplit('/', 1)[-1]})")
PY
  done
}

reinstall_app() {
  local ipa="${CL_APP_IPA:-}"
  if [ -z "$ipa" ]; then
    local n; n=$(ls "${REPO}/app/"*.ipa 2>/dev/null | wc -l | tr -d ' ')
    if [ "${n:-0}" -gt 1 ]; then
      echo "!! --reinstall: ${n} .ipa files in app/ — keep exactly one, or set CL_APP_IPA" >&2
      return 1
    fi
    ipa="$(ls "${REPO}/app/"*.ipa 2>/dev/null | head -1)"
  fi
  if [ -z "$ipa" ] || [ ! -f "$ipa" ]; then
    echo "!! --reinstall: no .ipa found (set CL_APP_IPA or put one .ipa in app/) — skipping the hard reset" >&2
    return 1
  fi
  echo "== hard reset: uninstall + install ${BUNDLE} over USB (devicectl) ..."
  xcrun devicectl device uninstall app --device "${UDID}" "${BUNDLE}" 2>/dev/null || true
  xcrun devicectl device install app --device "${UDID}" "$ipa" || { echo "!! install failed" >&2; return 1; }
  echo "  reinstalled from $(basename "$ipa")"
}

start_server() {
  if is_up; then
    echo "  resident server already up: $(status_json)"
    # A running server keeps driving the phone it was launched for; UDID_FILE records which.
    local bound; bound="$(cat "${UDID_FILE}" 2>/dev/null || true)"
    if [ -n "$bound" ] && [ "$bound" != "${UDID}" ]; then
      echo "!! server on :${PORT} is driving ${bound}, NOT ${UDID} — run 'stop' first to rebind" >&2
    fi
    return 0
  fi
  # Kill a wedged runner for this phone first: two runners on one destination fight each other.
  if pkill -f "test-without-building.*${UDID}" 2>/dev/null; then
    echo "  cleared a stale resident runner for ${UDID} before relaunch"; sleep 1
  fi
  local xctestrun; xctestrun="$(find_xctestrun)"
  if [ -z "$xctestrun" ]; then
    echo "  no .xctestrun found — building first ..."; rebuild; xctestrun="$(find_xctestrun)"
    [ -z "$xctestrun" ] && { echo "!! build produced no .xctestrun" >&2; exit 1; }
  fi
  echo "  launching resident server: $(basename "$xctestrun") (log: ${LOG}) ..."
  # nohup + disown: the server outlives this script.
  local ONLY="XCUIServerUITests/XCUIServerUITests/testResidentServer"
  # CL_MAIN_TIMEOUT becomes the server's XCUI_MAIN_TIMEOUT; xcodebuild passes it on only with the TEST_RUNNER_ prefix.
  local runner_env=""
  [ -n "${CL_MAIN_TIMEOUT:-}" ] && runner_env="TEST_RUNNER_XCUI_MAIN_TIMEOUT='$(main_timeout)' "
  nohup bash -c "cd '${PROJ_DIR}' && exec env ${runner_env}xcodebuild test-without-building -xctestrun '$xctestrun' -only-testing:'$ONLY' -destination '${DEST}'" >"${LOG}" 2>&1 &
  disown 2>/dev/null || true
  printf "  waiting for %s/status " "$BASE"
  for _ in $(seq 1 60); do
    if is_up; then
      printf '%s' "${UDID}" > "${UDID_FILE}"   # only after a real launch: this port now drives ${UDID}
      echo " ready."; return 0
    fi
    printf "."; sleep 2
  done
  # The server logs `XCUI_SERVER_READY port=<p> phase=<n>` once it listens: without it the test never started.
  if grep -q "XCUI_SERVER_READY port=" "${LOG}" 2>/dev/null; then
    echo; echo "!! TIMEOUT (120 s): the server is up on the phone but /status does not answer through iproxy on :${PORT}." >&2
  else
    echo; echo "!! TIMEOUT (120 s): the server never logged XCUI_SERVER_READY. Last log lines:" >&2; tail -8 "${LOG}" >&2
  fi
  exit 1
}

verify() {
  # Launch the app and prove a query answers. Skipped when the app is not installed: launching a missing
  # bundle holds the server's main thread for minutes. The first test's clean install installs it.
  if ! xcrun devicectl device info apps --include-all-apps --device "${UDID}" --json-output /dev/stdout 2>/dev/null | grep -q "\"${BUNDLE}\""; then
    echo "  app ${BUNDLE} is not installed — skipping the launch smoke (the first test's clean install installs it); /status is ready"
    return 0
  fi
  curl -s -m 180 -X POST "$BASE/launch" -H 'Content-Type: application/json' -d "{\"bundleId\":\"${BUNDLE}\"}" >/dev/null
  # /describe, not /find: a /find for an absent id can block the main thread for a long time.
  # The same wait the Python client uses (ios/ios_timeouts.py): longer than the server's bound.
  local wait=$(( $(main_timeout 2>/dev/null) * 2 + 30 ))
  local r; r="$(curl -s -m "$wait" -X POST "$BASE/describe" -H 'Content-Type: application/json' -d '{"max":1}')"
  echo "  app launched; /describe smoke -> ${r:-<no response>}"
}

cmd="up"; do_reinstall=0; do_rebuild=0
for a in "$@"; do
  case "$a" in
    up|status|stop|stop-all) cmd="$a" ;;
    --reinstall)    do_reinstall=1 ;;
    --rebuild)      do_rebuild=1 ;;
    *) echo "unknown arg: $a" >&2; exit 2 ;;
  esac
done

if { [ "$cmd" = "up" ] || [ "$cmd" = "stop" ]; } && [ -z "$UDID" ]; then
  echo "!! no iOS device connected — plug one in or set CL_UDID" >&2; exit 1
fi

case "$cmd" in
  status)
    pid="$(iproxy_pid)"; echo "iproxy: ${pid:-not running}"
    s="$(status_json)"; echo "server: ${s:-not reachable at $BASE}"
    ;;
  stop)
    echo "stopping resident server + iproxy for UDID ${UDID} (:${PORT}) ..."
    pkill -f "test-without-building.*${UDID}" 2>/dev/null && echo "  killed resident xcodebuild" || echo "  no resident xcodebuild"
    [ -n "$(iproxy_pid)" ] && { kill "$(iproxy_pid)" 2>/dev/null; echo "  killed iproxy"; } || echo "  no iproxy"
    ;;
  stop-all)
    # Only iproxy forwards to our device port: other tunnels on the host stay up.
    echo "stopping ALL resident servers + iproxy (all devices) ..."
    pkill -f "test-without-building.*XCUIServer" 2>/dev/null && echo "  killed resident xcodebuild(s)" || echo "  no resident xcodebuild"
    pkill -f "iproxy [0-9][0-9]* ${DEVICE_PORT} -u" 2>/dev/null && echo "  killed iproxy" || echo "  no iproxy"
    ;;
  up)
    require_project
    echo "== native iOS backend stack (UDID ${UDID}, local :${PORT} -> device :${DEVICE_PORT}) =="
    if [ "$do_rebuild" = 1 ]; then
      pkill -f "test-without-building.*${UDID}" 2>/dev/null && echo "  stopped old resident server (rebuild)"
      if ! rebuild; then echo "!! build-for-testing failed — not serving a stale build" >&2; exit 1; fi
    fi
    [ "$do_reinstall" = 1 ] && reinstall_app
    # a build made outside this script brings the attachment setting back
    [ "$do_rebuild" = 1 ] || keep_no_attachments
    start_iproxy
    start_server
    verify
    echo "== ready. Run a test: python3 qa.py execute-test <name>"
    ;;
esac
