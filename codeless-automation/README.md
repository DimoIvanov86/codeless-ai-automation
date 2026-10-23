# codeless-automation

Mobile UI tests written as plain-language steps instead of code, for Android and iOS.

A test is a JSON file of steps ("tap the search bar and type 'Appium'", "the article title contains
'Appium'"). The first run is done by a model driving a real phone through a small set of device tools; every
action it takes and every check it makes is recorded in a journal. Later runs replay the journal with no model
at all, resolving each element again on the live screen. When the app changes and a replay step no longer
works, the model takes over from that point, finishes the test, and the repaired route is kept as a candidate
until a clean replay proves it.

The framework is app-neutral. Everything about the app under test lives in `app/`.

## Requirements

- macOS with Python 3.10+ (`./setup.sh` installs the two Python packages: `mcp` and `Pillow`)
- Android: `adb` (Android platform tools) and a phone with USB debugging on. The driver uses the public Appium
  UiAutomator2 server APK, which `android/android_up.sh` downloads and checks; no Appium server or Node.
- iOS: Xcode, `iproxy` and `idevice_id` (`brew install libimobiledevice`), and the xcui-server project (a
  separate repo) checked out next to this one as `xcui-server/`, or `CL_XCUI_PROJECT` pointing at it.
  The phone needs Developer Mode and "Enable UI Automation".
- The Claude Code CLI (`claude`), signed in, for minting. Replay needs no model and no CLI.

`python3 qa.py doctor` (add `--platform android` for Android) checks the host tools (`claude`, plus `adb` or
`idevice_id`, `iproxy` and `xcodebuild`), the Python version and packages, `app/app.json`, the xcui-server
checkout (iOS), connected phones, whether the app and a build of it are present, Android animation scales, and
whether a device server already answers.

## Quick start

```sh
./setup.sh
python3 qa.py --platform android doctor
python3 qa.py --platform android execute-test searchArticle     # first run mints, later runs replay
python3 qa.py --platform android report                         # output/results/emailable-report.html
python3 qa.py --platform android down                         # stop this platform's servers
```

The example spec targets the Wikipedia app (`steps/android/examples/searchArticle.steps.json`, and the same
for iOS). Its ids were written without a phone, so check them on the device before the first mint.

`--print` shows what a command would run without running it.

## Adding your app

Everything app-specific is in `app/`:

| File | What it holds | Read by |
|---|---|---|
| `app/app.json` | Android package and launch activity, iOS bundle id and process name, accounts, registration settings, optional sign-in landmarks, Android covering bars and shared field ids | `base/ai_config.py` (and through it every module), `android/android_device.py`, `android/android_up.sh` |
| `app/popups.py` | Popups that appear only sometimes (rating prompts, coachmarks). Their close taps replay as optional and the replay sweeps them away. | `base/overlays.py` → `base/replay_ai.py`, both MCP backends, `base/verify_journals.py` |
| `app/prompt_notes.md` | Notes about the app for the model that mints tests | `base/run_ai.py` |
| `app/flows/<platform>/` | Shared flows such as sign-in, called from specs as `{"flow": "login_email"}` and replayed as their own journal. A template is in `app/flows/login_email.steps.json.example`. | `base/ai_config.py`, `base/device_ops.py` |
| `app/catalog.md` (optional) | Known element ids with descriptions, used to caption icons and to retry a missed tap | `base/catalog.py` |

Steps:

1. Set the ids in `app/app.json`. Put an `.ipa` (iOS) or `.apk` (Android) of the app in `app/`, or point
   `CL_APP_IPA` / `CL_APP_APK` at one; each test starts from a fresh install or cleared app data.
2. Define the accounts tests sign in with. Credentials are never stored in files: each account names two
   environment variables, for example `CL_ACCOUNT_MAIN_EMAIL` and `CL_ACCOUNT_MAIN_PASSWORD`.
3. If tests sign in, write the sign-in flow from the template. Once it exists, every spec with an account uses
   it as its first step.
4. Write a spec under `steps/<platform>/<feature>/`, mint it, read the journal it produced, and replay it.
5. Add popups to `app/popups.py` as you meet them.

A spec looks like this:

```json
{
  "test_case": "searchArticle",
  "title": "Search for an article and open it",
  "platform": "android",
  "account": {"mode": "none"},
  "steps": [
    {"action": "Tap the search bar and type 'Appium'.",
     "expected": "Search results are listed."}
  ]
}
```

Spec keys:

| Key | Meaning |
|---|---|
| `test_case`, `title`, `platform` | the test's name (also the journal's), a title, `ios` or `android` |
| `steps` | `{"action": ..., "expected": ...}` per step, or `{"flow": "<name>"}` to run a shared flow |
| `account` | `{"name": "<account>"}`, `{"mode": "register"}`, `{"mode": "oauth", "provider": "..."}` or `{"mode": "none"}`; without it the spec signs in as `default_account` |
| `vars` | `{"NAME": {"env": "CL_..."}}` or `{"NAME": "literal"}`; `{{NAME}}` in a step is filled in, and the value is journaled as `{{NAME}}` |
| `timeout_s` | time limit for one model run of this test (default 1200) |
| `discovery`, `tier: "blind"` | mint with the strongest tier (`BLIND` in `base/ai_config.py`) and a long time limit, for a case with no tested route yet; a spec without `steps` is treated the same way |
| `personal_picker` | `true` journals every `set_picker` value as `{{BIRTHDAY}}`; without it only a picker holding a year (a date of birth) is redacted |
| `relaunches` | how many `launch` actions the journal may contain (default 1), for a test that restarts the app on purpose |
| `second_device`, `role` | a two-phone test (iOS): `"second_device": {"role": "guest", "account": {...}}`, `"role"` names phone 1 (default `main`), and each step's `"device"` says which role runs it |

Keys starting with `_` are notes and do not affect the journal.

## How it works

```
spec ──mint (model + device tools)──> journal ──$0 replay──> pass
                                         │
                                         └─ divergence ─> model resumes on the live screen
                                                          └─> healed route = candidate, proven on the next run
```

- **Mint** (`base/run_ai.py`): starts `claude -p` with one MCP server (`ios/ios_native_mcp.py` or
  `android/android_native_mcp.py`) and a prompt built from the spec, the project rules (`rules.json`) and
  `app/prompt_notes.md`. Only actions that worked are journaled, credentials are redacted, and the `expect`
  results decide the verdict, not the model's own report.
- **Promotion gates**: a new journal replaces the old one only if the run passed, the route starts with a single
  `launch`, it checks at least what the old journal checked, no touch got no answer or was refused (it may have landed
  without being journaled), and no secret is left in it.
- **Replay** (`base/replay_ai.py`): one handler per journaled tool. Before each action it waits for the target
  and clears known popups; a tool without a handler is a divergence.
- **Divergence**: classified as transient (the server could not answer, the target was off screen) or drift.
  Drift is handed to the model, which continues on the live screen; a passing resume is merged into a candidate
  journal (`journals/<platform>/.candidates/`). A candidate becomes the journal only after a clean replay.
- **Suites** (`base/run_suite.py`): runs specs across all connected phones, escalates a failed test to the
  stronger model tier, and writes one HTML report.

Device servers: iOS uses the resident XCUITest server from xcui-server over `iproxy` (port 8200 + phone index);
Android uses the UiAutomator2 server over `adb forward` (port 8300 + phone index), with element resolution done on
the host in `android/android_device.py`.

## Device tools

What the mint model can call (the same set on both platforms):

| Tool | Purpose |
|---|---|
| `launch` | Start the app from a fresh install / cleared data |
| `run_flow` | Run a shared flow step (sign-in) from its own journal |
| `open_app` | Bring another app to the front (Settings) without reinstalling |
| `get_screen`, `describe_screen` | Screenshot and element list |
| `tap_element` | Tap by id, label or caption; `index`, `contains`, `container` and `type` pick one of several |
| `tap_anchored` | Tap an unlabeled control next to a piece of text |
| `tap_coords` | Tap a point (last resort, with a reason; `anchor` makes it conditional) |
| `reveal_and_tap` | Tap a control on an overlay that hides itself |
| `type_text` | Type into a field found by placeholder, type or container |
| `scroll`, `scroll_to`, `drag` | Scroll a screen, bring an element into view, drag |
| `set_picker` | Set picker wheels |
| `wait` | Let time pass when the app needs it |
| `back` | Go back |
| `handle_alert` | Accept a system permission alert |
| `expect` | Record a check: present / absent, or `label`, `value`, `selected` |
| `capture`, `expect_delta` | Remember a value as `{{VAR}}`; check a count changed by an exact amount |
| `ensure_selected` | Put a toggle into a state, tapping only if needed |
| `report_step` | Record the verdict of a spec step |

## Layout

```
qa.py, qa         command line (docs/CLI.md)
base/             shared runner, replay, journals, reports
ios/              iOS MCP backend, replay primitives, server scripts
android/          Android driver, MCP backend, replay primitives, server script
app/              the app profile
steps/<platform>/ specs
journals/         replay journals (one per test and platform)
docs/             setup, CLI, environment variables, rules
rules.json        project rules; rules.py writes them into CLAUDE.md
hooks/pre-commit  unit tests, journal scan, rules check
```

## Known limitations

- A spec with no steps (or `discovery` / `tier: "blind"`) is minted by the strongest tier with only the title to go
  on; there is no separate authoring step that writes the steps first.
- iOS `capture` takes no `index`, `container` or `contains`, so it cannot pick one of several elements that share an
  id; the Android tool can.
- Two-phone specs (`second_device`) run on iOS only.

## Tests

```sh
python3 -m unittest discover -s base -p 'test_*.py'
python3 -m unittest discover -s android -p 'test_*.py'
python3 -m unittest discover -s ios -p 'test_*.py'
```

Neither needs a phone. Enable the pre-commit hook with `git config core.hooksPath hooks`.
