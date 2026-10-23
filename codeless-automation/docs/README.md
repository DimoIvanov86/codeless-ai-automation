# Module map

Every script imports `base/ai_config.py` first; it puts `ios/` and `android/` on the import path, so modules
import each other by name. A module both platforms use goes in `base/`; one only a platform uses goes in its
folder.

## base/

| Module | Role |
|---|---|
| `ai_config.py` | paths, platform, ports, model tiers, the app profile reader, spec and journal path resolution |
| `accounts.py` | resolves a spec's account to credentials; the ACCOUNT lines of the prompt |
| `run_ai.py` | mints one spec: builds the prompt, runs `claude -p` with the device MCP, applies the promotion gates |
| `replay_ai.py` | replays a journal ($0); the per-tool handler registry; divergence handling and candidate journals |
| `run_suite.py` | runs many specs over all connected phones, escalation, two-phone specs, the session report |
| `device_ops.py` | server bring-up and recovery, the per-test MCP config, app teardown, shared flows |
| `journal.py` | journal writing, credential redaction, the secret scan, check sets; the touch routes that are never re-sent (`NOT_RESENT`, both platforms) and the unsure-touch marker |
| `overlays.py` | the popup lookups built from `app/popups.py` |
| `catalog.py` | optional `app/catalog.md` lookup and element captions |
| `heartbeat.py` | polls a server's `/status` while the model thinks, so the server's idle watchdog does not close the app |
| `mint_guards.py` | mint-time state and checks both MCP backends share: captured values and their persistence, the action counters, the refusals (count and captured literals, text the spec never names, blind scrolls, self-comparisons, a `value=` check on a text element), toggle state, count deltas |
| `mcp_common.py` | MCP plumbing both backends share: the FastMCP import, screenshot scaling, captions, replies with a screenshot, crash and refusal replies |
| `mint_prompt.md` | the mint prompt's text; `run_ai.build_prompt` fills it in |
| `verdict.py` | the per-test record: `expect` results decide the verdict; app crash scan |
| `journal_referee.py` | optional model review of a journal the check gates refused |
| `report_referee.py` | the HTML page of the referee's verdicts for a session |
| `report_ai.py` | the HTML report |
| `verify_journals.py` | scans journals for secrets and recording mistakes |
| `run_flaky.py` | repeats a test to measure flakiness |
| `rules_mint.py` | hands the mint prompt the rules from `rules.json` |
| `native_teardown.sh` | stops every server, forward and backend of both platforms |
| `mcp.json`, `model_prefs.json` | the MCP config template; tests pinned to the strong tier |
| `test_replay_registry.py` | unit tests of the replay registry |

## ios/

| Module | Role |
|---|---|
| `ios_native_mcp.py` | the MCP device tools over xcui-server |
| `ios_replay.py` | `IOSBackend`, replay's primitives over xcui-server |
| `ios_device_ops.py` | screenshot, terminate, clean install, session-end uninstall |
| `ios_timeouts.py` | the clamped server bound (`CL_MAIN_TIMEOUT`) and the client timeout for each route |
| `test_ios_touch.py` | unit tests of touch handling and timeouts |
| `ios_up.sh` | builds and starts xcui-server on a phone, `iproxy` forward |

## android/

| Module | Role |
|---|---|
| `android_device.py` | the driver over the UiAutomator2 server: find, tap, type, scroll, permissions |
| `android_native_mcp.py` | the MCP device tools over the driver |
| `android_replay.py` | `AndroidBackend`, replay's primitives over the driver |
| `android_device_ops.py` | screenshot, terminate, the `pm clear` reset |
| `android_up.sh` | installs and starts the UiAutomator2 server, `adb forward` |
| `test_android_device.py` | unit tests of the driver and the Android tools |

## Files a run writes

- `journals/<platform>/[<folder>/]<test>.jsonl` — the replay journal (commit these).
- `journals/<platform>/.tmp/`, `.rejected/`, `.candidates/` — drafts, refused routes, unproven heals (not committed).
- `output/results/` — session records, the HTML report, divergence evidence, `divergences.csv`.
