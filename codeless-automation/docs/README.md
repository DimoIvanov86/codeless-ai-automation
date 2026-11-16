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
| `replay_ai.py` | replays a journal ($0): the loop over its rows, divergence handling, the hand-over to the model, candidate journals and their proving runs |
| `replay_actions.py` | what one journal row does at replay: the per-tool handler registry, the popup sweep before a touch, the wait and overlay helpers |
| `replay_evidence.py` | what a replay leaves behind: the divergence bucket, the saved screenshot, tree and log, `divergences.csv`, the session record |
| `run_suite.py` | runs many specs over all connected phones, escalation, two-phone specs, the session report |
| `device_ops.py` | server bring-up and recovery, the per-test MCP config, app teardown, shared flows |
| `journal.py` | journal writing, credential redaction, the secret scan, check sets; the names of a candidate's parked files, the lock over them and the one-rename journal write; the touch routes that are never re-sent (`NOT_RESENT`, both platforms), the unsure-touch marker, the fault file for failed bookkeeping writes, and where captured values are mirrored |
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
| `test_replay_main.py` | unit tests of a whole replay: candidate proving runs, unreadable journals, heal parking, the lock |
| `test_run_ai.py` | unit tests of the mint's spec check, check gate and promotion, `qa execute-remint`'s restore, and the journal verifier |
| `test_run_suite.py` | unit tests of a session's paths: a pool cut to one phone, the end-of-session sweep, the usage limit, the report of a replay with no steps |
| `test_journal.py` | unit tests of failed-write reporting: the fault and unsure files, the verdict downgrade, the report flags |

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

## hooks/

| File | Role |
|---|---|
| `pre-commit` | the unit tests, the journal verifier, the rule and skills-index checks, the lint gate |
| `unit_tests.sh` | the one list of unit-test files; a new test file is added here |
| `lint_gate.py` | ruff, vulture, the function-size and file-size limits, the `noqa` and date checks |
| `test_lint_gate.py` | unit tests of the lint gate |
| `commit-msg` | warns when a "fix" adds far more Python than it removes |

## Files a run writes

- `journals/<platform>/[<folder>/]<test>.jsonl` — the replay journal (commit these).
- `journals/<platform>/.tmp/`, `.rejected/`, `.candidates/` — drafts, refused routes, unproven heals (not committed).
- `output/results/` — session records, the HTML report, divergence evidence, `divergences.csv`.
