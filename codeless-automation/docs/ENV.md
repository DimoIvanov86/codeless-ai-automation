# Environment variables

Most runs need none of these: `qa.py` sets what it needs from its flags, and the device and app come from
auto-discovery and `app/app.json`.

## Settings you may set

| Variable | Default | Meaning |
|---|---|---|
| `CL_PLATFORM` | `ios` | `ios` or `android` (`qa.py --platform`) |
| `CL_UDID` | the connected phone | iOS UDID or adb serial to drive (`qa.py --udid`) |
| `CL_DEVICES` | every connected phone | comma-separated phones for a suite run (`qa.py --devices`) |
| `CL_PAIR_DEVICES` | first two phones | the two phones a two-phone spec runs on (`<id>,<id>`) |
| `CL_BUNDLE_ID` | from `app/app.json` | override the app's bundle id / Android package |
| `CL_APP_ACTIVITY` | from `app/app.json` | override the Android launch activity |
| `CL_APP_IPA` | the `.ipa` in `app/` | iOS build installed before each test |
| `CL_APP_APK` | the `.apk` in `app/` | Android build installed when the phone has a different version |
| `CL_APP_LANGUAGE` / `CL_APP_LOCALE` | `en` / `en_US` | language (iOS only) and locale the app is launched in |
| `CL_ACCOUNT_<NAME>_EMAIL` / `..._PASSWORD` | — | credentials of each account in `app/app.json` (the names are whatever app.json says) |
| `CL_REGISTER_PASSWORD` | — | password used by `{"mode": "register"}` specs (named in app.json `registration.password_env`) |
| `CL_XCUI_PROJECT` | `../xcui-server` | path to the xcui-server checkout |
| `CL_DEVELOPMENT_TEAM` | — | Apple team id passed to xcodebuild as `DEVELOPMENT_TEAM` when the server is built |
| `CL_SERVER_PORT_BASE` | `8200` iOS / `8300` Android | first local port of a multi-phone run (phone i gets base + i) |
| `CL_SERVER_PORT` | the base port | local port of the phone's server when you drive one by hand; `CL_SERVER_URL` wins over it |
| `CL_XCUI_RUNNER_BUNDLE` | `com.example.XCUIServerUITests.xctrunner` | the iOS test runner's bundle id (removed at session end) |
| `CL_MAIN_TIMEOUT` | the server's default (`25`) | seconds an xcui-server request may hold the app's main thread; `ios/ios_up.sh` passes it to the server as `XCUI_MAIN_TIMEOUT`, clamped to 5–60 whole seconds; the client waits longer than this bound; also passed to the mint's device server |
| `CL_REPLAY_MODE` | `auto` | `auto` (replay, fall back to the model), `model` (always mint), `replay` (`qa.py --replay`) |
| `CL_ESCALATE` | `1` | `0` turns off escalation to the stronger model tier (`qa.py --no-escalate`) |
| `CL_NO_RESCUE` | — | `1`: replay only; a divergence is reported, no model is started |
| `CL_KEEP_SERVERS` | — | `1`: leave the device servers and the app installed after the session (`qa.py --keep`) |
| `CL_NATIVE_REBUILD` | `1` | `0`: do not rebuild the iOS server at the start of a run (`qa.py --no-rebuild`) |
| `CL_RESTART_EVERY` | `4` | tests between device server restarts in a long suite |
| `CL_REFEREE` | `shadow` | journal referee: `off`, `shadow` (log only) or `on` (may override the check-count gate). A mint asks it only about a passing route that nothing but the check gate keeps out of the cache |
| `CL_DIVERGENCE_KEEP` | `100` | divergence evidence folders kept in `output/results/divergences/` (0 = none) |
| `CL_TRACE_AFTER` | — | journal seqs (`"9,13"`) after which replay saves 8 screenshots, one per second |
| `CL_SHOT_PX` | `800` | long side of the screenshots the model sees |
| `CL_LIMIT_RECHECK_S` | `1800` | after a Claude usage-limit hit, how long later mints are skipped |
| `CL_SCRATCH_KEEP_DAYS` | `14` | age at which teardown deletes journal drafts |
| `CL_AI_MODEL` | `claude-sonnet-5-5` | model for a single `run_ai.py` run (tiers set it per run) |
| `CL_AI_TIMEOUT` | `1200` | time limit for one model run, in seconds; each model tier sets its own, and a spec's `timeout_s` wins |
| `CL_AI_RETRIES` | `2` | retries of a model run that failed with a transient API error |
| `CL_STEPS_FILE` | the example spec | spec for a direct `run_ai.py` / `replay_ai.py` run |

## Set by the framework

These are passed between processes; you do not set them.

| Variable | Meaning |
|---|---|
| `CL_SERVER_URL`, `CL_SERVER_PORT` | local URL and port of each phone's server (`CL_SERVER_PORT_BASE` + i); the URL wins over the port |
| `CL_RUN_SLOT`, `CL_DEVICE_LABEL`, `CL_DEVICE_INDEX` | which phone a parallel worker drives |
| `CL_UDID_2`, `CL_SERVER_PORT_2`, `CL_DEVICE_LABEL_2` | phone 2 of a two-phone spec |
| `CL_JOURNAL`, `CL_TEST_CASE`, `CL_SPEC_SHA`, `CL_SPEC_FILE`, `CL_STEP_LOG`, `CL_ASSERT_LOG` | per-test paths given to the MCP backend |
| `CL_CLEAN_INSTALL` | `0` on a resume: continue on the phone as it is |
| `CL_NO_TEARDOWN` | keep the app open after a failure for the escalation to continue |
| `CL_REGISTER_EMAIL`, `CL_FLOW_ACCOUNT`, `CL_FLOW_CALL`, `CL_FLOWS_DONE` | shared-flow and sign-up state |
| `CL_REPLAY_OUT`, `CL_SKIP_REPORT` | where a replay writes its result; skip the per-test report |
| `CL_RESUME` | `1` when a model run continues on the phone as it is (a rescue or an escalation) |
| `SESSION_NEW`, `SESSION_TAG`, `SESSION_ORDER` | session bookkeeping between run_suite, run_flaky and run_ai (framework-internal) |
| `CLAUDE_CODE_EFFORT_LEVEL` | the Claude CLI's own effort setting, set per model tier (framework-internal) |
