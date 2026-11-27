---
name: kill
description: Stop the whole codeless stack and leave nothing running — orchestrators, headless mint workers, MCP backends, iOS servers and iproxy, the Android UiAutomator2 servers and adb forwards — without touching this interactive session. Use when asked to kill everything or when an orphaned run keeps going.
allowed-tools: Bash
---

# Kill everything

```bash
bash base/native_teardown.sh --reap-workers
```

It stops, in this order (each later item could otherwise be restarted by an earlier one):

1. Orchestrators: `base/run_suite.py`, `base/run_ai.py`, `base/replay_ai.py`.
2. Headless mint workers: `claude` processes started with `-p`, outside the script's own process chain. Interactive
   sessions are never touched.
3. MCP backends: `ios/ios_native_mcp.py`, `android/android_native_mcp.py`.
4. iOS servers (`xcodebuild test-without-building ... XCUIServer`) and the `iproxy` forwards.
5. Android: `android/android_up.sh stop-all` stops the app and the UiAutomator2 server on every phone and removes
   the adb forwards.

It then checks again and exits non-zero if anything survived.

- Exit 0 and `== CLEAN ...`: done.
- Non-zero: a worker restarted something. Run it again; if it persists, list `pgrep -x claude` and report the PIDs.

It does not uninstall the app or reboot phones. Without `--reap-workers` it leaves mint workers alone. To stop only
the servers of one platform, use `python3 qa.py down`. On iOS the app keeps running after its server stops; terminate
it first (`curl -s -X POST localhost:8200/terminate`) when that matters.
