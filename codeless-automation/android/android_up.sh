#!/usr/bin/env bash
# Brings up the Android device server on one phone, skipping what is already in place:
#   1) the pinned Appium UiAutomator2 server APKs (checksum-verified), installed on a version mismatch
#   2) the app build (CL_APP_APK or app/*.apk), installed when the phone has a different version; tests reset the
#      app with `pm clear`, not a reinstall
#   3) the server (`am instrument -w`, kept as a host process), `adb forward` localhost:$PORT -> device:6790
# Uses the same variables as ios/ios_up.sh: CL_UDID is the adb serial, CL_SERVER_PORT the local port (8300 + i).
#
# Usage:
#   android/android_up.sh              # bring the stack up (no-op if already up)
#   android/android_up.sh status       # print /status and the forward
#   android/android_up.sh stop         # this phone's server + forward + the app
#   android/android_up.sh stop-all     # every phone's
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Sorted like ai_config.resolve_udid(), so the shell and the Python side pick the same phone.
SERIAL="${CL_UDID:-$(adb devices 2>/dev/null | awk 'NR>1 && $2=="device"{print $1}' | sort | head -1)}"
PORT="${CL_SERVER_PORT:-8300}"
DEVICE_PORT=6790
# The app under test: CL_BUNDLE_ID, else the Android package in app/app.json.
APP="${CL_BUNDLE_ID:-$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["android"]["package"])' "${REPO}/app/app.json" 2>/dev/null)}"
[ -n "$APP" ] || { echo "!! no Android package: set android.package in app/app.json (or CL_BUNDLE_ID)" >&2; exit 1; }
SERVER_PKG="io.appium.uiautomator2.server"
APK_DIR="${REPO}/.cache/uiautomator2-server"   # git-ignored download cache
SERVER_APK="${APK_DIR}/appium-uiautomator2-server-v10.6.6.apk"
TEST_APK="${APK_DIR}/appium-uiautomator2-server-debug-androidTest.apk"
PINNED_VERSION="10.6.6"
RELEASE_URL="https://github.com/appium/appium-uiautomator2-server/releases/download/v${PINNED_VERSION}"
SERVER_SHA="8ff760a2a86b487f53090fbdcd5b0360e67d02bb811887d527a9557b0d59c80d"
TEST_SHA="e6f729287d72351388fd66597c35b69988b9091a7011954bf92a55d416cb1e1c"
BASE="http://localhost:${PORT}"
STATE="${TMPDIR:-/tmp}/cl_android_server_${PORT}"   # .udid .pid .session .log — one set per local port

ADB=(adb -s "${SERIAL}")
status_json() { curl -s -m 3 "$BASE/status" 2>/dev/null; }
is_up()       { status_json | grep -q '"ready":true'; }

verify_apks() {
  for pair in "${SERVER_APK}:${SERVER_SHA}" "${TEST_APK}:${TEST_SHA}"; do
    local f="${pair%%:*}" want="${pair##*:}"
    if [ ! -f "$f" ]; then   # git-ignored, so a fresh clone fetches them once; the checksum below vouches for the bytes
      echo "  downloading $(basename "$f") (v${PINNED_VERSION}) from GitHub ..."
      mkdir -p "${APK_DIR}"
      curl -sfL -o "$f.part" "${RELEASE_URL}/$(basename "$f")" && mv "$f.part" "$f" \
        || { rm -f "$f.part"; echo "!! could not download $(basename "$f") from ${RELEASE_URL}" >&2; exit 1; }
    fi
    [ "$(shasum -a 256 "$f" | cut -d' ' -f1)" = "$want" ] || { echo "!! $(basename "$f") does not match its pinned SHA-256" >&2; exit 1; }
  done
}

install_server_if_needed() {
  local have; have="$("${ADB[@]}" shell dumpsys package "${SERVER_PKG}" | sed -n 's/.*versionName=\([^ ]*\).*/\1/p' | head -1)"
  if [ "$have" = "$PINNED_VERSION" ]; then
    echo "  UiAutomator2 server ${PINNED_VERSION} already installed"; return 0
  fi
  echo "  installing UiAutomator2 server ${PINNED_VERSION} (phone has: ${have:-none}) ..."
  "${ADB[@]}" install -r "${SERVER_APK}" | tail -1
  "${ADB[@]}" install -r "${TEST_APK}" | tail -1
}

# The build under test: CL_APP_APK, else the ONE .apk in app/ (two = nobody chose; abort).
app_apk() {
  if [ -n "${CL_APP_APK:-}" ]; then echo "${CL_APP_APK}"; return; fi
  local hits; hits=$(ls "${REPO}/app/"*.apk 2>/dev/null)
  local n; n=$(printf '%s\n' "$hits" | grep -c . || true)
  if [ "${n:-0}" -gt 1 ]; then
    echo "!! ${n} APKs in app/ — keep exactly one, or set CL_APP_APK" >&2; exit 1
  fi
  printf '%s' "$hits"
}

apk_version_code() {
  local aapt2; aapt2="$(ls "${ANDROID_HOME:-$HOME/Library/Android/sdk}"/build-tools/*/aapt2 2>/dev/null | sort | tail -1)"
  [ -n "$aapt2" ] || return 0
  "$aapt2" dump badging "$1" 2>/dev/null | sed -n "s/.*versionCode='\([0-9]*\)'.*/\1/p" | head -1
}

install_app_if_needed() {
  local apk; apk="$(app_apk)"
  local have; have="$("${ADB[@]}" shell dumpsys package "${APP}" | sed -n 's/.*versionCode=\([0-9]*\).*/\1/p' | head -1)"
  if [ -z "$apk" ]; then
    [ -n "$have" ] && echo "  ${APP} ${have} installed (no APK in app/ to compare against)" \
                   || echo "!! ${APP} is not installed and no APK was found (set CL_APP_APK or put the .apk in app/)" >&2
    return 0
  fi
  local want; want="$(apk_version_code "$apk")"
  if [ -n "$have" ] && { [ -z "$want" ] || [ "$have" = "$want" ]; }; then
    echo "  ${APP} ${have} installed$([ -z "$want" ] && echo ' (aapt2 not found — version not compared)')"; return 0
  fi
  echo "  installing $(basename "$apk") (phone has: ${have:-none}, build: ${want:-?}) ..."
  "${ADB[@]}" install -r "$apk" | tail -1
}

# The server only, never the app. `up` runs this before a (re)start, and the MCP's recovery calls `up` MID-TEST:
# killing the app there would turn one dropped connection into a "crash" on every later call.
stop_server() {
  "${ADB[@]}" shell am force-stop "${SERVER_PKG}" 2>/dev/null      # never DELETE /session: it kills the process mid-call
  [ -f "${STATE}.pid" ] && kill "$(cat "${STATE}.pid")" 2>/dev/null
  "${ADB[@]}" forward --remove "tcp:${PORT}" 2>/dev/null
  rm -f "${STATE}.pid" "${STATE}.session"
}

stop_this() {
  "${ADB[@]}" shell am force-stop "${APP}" 2>/dev/null
  stop_server
}

start_server() {
  if is_up && [ "$(cat "${STATE}.udid" 2>/dev/null)" = "${SERIAL}" ]; then
    echo "  server already up on :${PORT} for ${SERIAL}"; return 0
  fi
  stop_server
  "${ADB[@]}" forward "tcp:${PORT}" "tcp:${DEVICE_PORT}" >/dev/null
  echo "  starting the UiAutomator2 server (log: ${STATE}.log) ..."
  # A host process on purpose (not nohup ON the phone): `am instrument -w` exits when the server dies, so the
  # pid in STATE.pid is a liveness signal the teardown and the watchdog can check.
  nohup "${ADB[@]}" shell am instrument -w -e disableAnalytics true \
      "${SERVER_PKG}.test/androidx.test.runner.AndroidJUnitRunner" >"${STATE}.log" 2>&1 &
  echo $! > "${STATE}.pid"
  disown 2>/dev/null || true
  printf "  waiting for %s/status " "$BASE"
  for _ in $(seq 1 60); do
    if is_up; then
      printf '%s' "${SERIAL}" > "${STATE}.udid"; echo " ready."; return 0
    fi
    printf "."; sleep 0.5
  done
  echo " TIMEOUT (30s). Last log lines:"; tail -8 "${STATE}.log" >&2; exit 1
}

verify() {
  rm -f "${STATE}.session"
  CL_UDID="${SERIAL}" CL_SERVER_URL="${BASE}" python3 "${REPO}/android/android_device.py" session >/dev/null \
    || { echo "!! the server refused a session" >&2; exit 1; }
  echo "  session $(cat "${STATE}.session"); smoke -> $(CL_UDID="${SERIAL}" CL_SERVER_URL="${BASE}" \
    python3 "${REPO}/android/android_device.py" smoke)"
}

cmd="up"
for a in "$@"; do
  case "$a" in
    up|status|stop|stop-all) cmd="$a" ;;
    --rebuild) ;;   # accepted for ios_up.sh parity: the pinned server APK is prebuilt, nothing to rebuild
    *) echo "unknown arg: $a" >&2; exit 2 ;;
  esac
done

if { [ "$cmd" = "up" ] || [ "$cmd" = "stop" ]; } && [ -z "$SERIAL" ]; then
  echo "!! no Android phone online — plug one in (USB debugging on) or set CL_UDID" >&2; exit 1
fi

case "$cmd" in
  status)
    echo "phone: ${SERIAL:-none}"; echo "forward: $(adb forward --list 2>/dev/null | grep "tcp:${PORT} " || echo none)"
    s="$(status_json)"; echo "server: ${s:-not reachable at $BASE}"
    ;;
  stop)
    echo "stopping the Android stack for ${SERIAL} (:${PORT}) ..."; stop_this; echo "  done"
    ;;
  stop-all)
    echo "stopping the Android stack on every phone ..."
    for s in $(adb devices 2>/dev/null | awk 'NR>1 && $2=="device"{print $1}'); do
      adb -s "$s" shell am force-stop "${APP}" 2>/dev/null
      adb -s "$s" shell am force-stop "${SERVER_PKG}" 2>/dev/null
    done
    pkill -f "am instrument -w -e disableAnalytics true ${SERVER_PKG}" 2>/dev/null
    adb forward --list 2>/dev/null | awk -v dp="tcp:${DEVICE_PORT}" '$3==dp {print $1, $2}' | \
      while read -r s local; do adb -s "$s" forward --remove "$local"; done
    rm -f "${TMPDIR:-/tmp}"/cl_android_server_*.pid "${TMPDIR:-/tmp}"/cl_android_server_*.session
    echo "  done"
    ;;
  up)
    echo "== Android codeless stack (phone ${SERIAL}, local :${PORT} -> device :${DEVICE_PORT}) =="
    verify_apks
    install_server_if_needed
    install_app_if_needed
    start_server
    verify
    echo "== ready. Run a test: python3 qa.py --platform android execute-test <name>"
    ;;
esac
