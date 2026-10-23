# CLAUDE.md

Codeless mobile UI tests for Android and iOS. A test is a JSON spec of plain-language steps; the first run is
minted by a model driving a real phone through MCP device tools, and later runs replay the recorded journal with
no model. Everything about the app under test lives in `app/`. See README.md for the overview and docs/ for
setup, the CLI and environment variables.

## Rules

Edit `rules.json`, then run `python3 rules.py --generate`; hooks/pre-commit fails if this section is out of date.

<!-- RULES:BEGIN (edit rules.json, then run python3 rules.py --generate) -->

### Specs, journals and tools

How specs are written, how tests are minted and replayed.

| | Rule | |
|---|---|---|
| MUST | Where attributes come from (Android) | `label` is the text (else content-description), `value` only a field's contents, `selected` the checked state. |
| MUST | Sometimes-needed steps are optional | Use a popup in app/popups.py (optional at mint) or `ensure_selected`, not a bare tap. |
| MUST | Pick one of several matches (Android) | When an id or text matches several visible elements, pass `index`, `contains` or `container`. |
| MUST | Name fields by placeholder and type | Use the hint plus `type`, or the field's own container, never an id other fields share. |
| MUST | Name the attribute in an assertion | `label` for text, `value` for field contents and counts, `selected` for on/off. A `value` check on text compares against '' and never passes. |
| MUST | No toast as a pass condition | A toast is gone before the check runs; assert the lasting result of the action. |
| MUST | Preconditions go in the spec | Assert each precondition at the first step that can see it, and fail there with a message naming the data problem. |
| MUST | Read the journal after a mint | Look at the recorded actions, not the number of passing checks; `base/verify_journals.py` finds the mechanical problems. |
| MUST | Changing a tool means replaying its journals | Find every journal that uses the tool or route and replay them all with `--replay replay`. |
| SHOULD | Mint with escalation on | `CL_ESCALATE=1` (the default); turn it off only for quick triage. |
| SHOULD | Batch spec edits | Any change outside `_` notes invalidates the journal and costs a new mint. |
| WON'T | No environment in journal headers | No device id, app version or timestamp: journals are committed and shared. |
| WON'T | Don't edit journals by hand | Mint again instead. |
| WON'T | Healed routes are candidates | A heal becomes the journal only after a clean replay on a later run; never commit `.candidates/`. |
| WON'T | No credentials in specs | Only the account's own `{{ACCOUNT_EMAIL}}` / `{{ACCOUNT_PASS}}` may appear in a step. |
| WON'T | No run-varying literals | Don't assert titles, names, counts or timestamps; assert a stable attribute or a captured `{{VAR}}`. |

### Working agreement

How to work in this repo.

| | Rule | |
|---|---|---|
| MUST | Credentials from the environment only | app.json names the variables; never hardcode, print or commit a credential. |
| MUST | Stop the servers when done | `python3 qa.py down` (or `bash base/native_teardown.sh` for both platforms), and terminate the app. |
| MUST | Check before changing | Read the screen, the source or one cheap probe before editing code or a spec. |

19 rules, explained in docs/codeless-rules.md. The 8 marked `audience: mint` are also given to the mint worker.

<!-- RULES:END -->

## Skills Index

Rebuilt by `python3 skills_index.py`.

| Skill | Load when | Purpose |
|-------|-----------|---------|
| `debug-test-failure` | a diverged replay or a failing run | Find the root cause of a failing codeless test on iOS or Android — a replay that diverged or a model run that failed. |
| `drive-android-server` | exploring an Android screen, `android/**` | Drive an Android phone through the framework's own driver (android/android_device.py over the UiAutomator2 server) to explore a screen, find real reso |
| `drive-ios-server` | exploring an iPhone screen, `ios/**` | Drive an iPhone through the resident xcui-server (HTTP on :8200 through iproxy) to explore a screen, find real accessibility ids for a spec, read a sy |
| `execute-regression` | running every minted test | Run every test that has a journal on all connected phones of one platform. |
| `execute-test` | running one test | Run one codeless test by name on iOS or Android — a $0 replay when it has a journal, a model mint when it does not. |
| `kill` | a wedged run, leftover processes | Stop the whole codeless stack and leave nothing running — orchestrators, headless mint workers, MCP backends, iOS servers and iproxy, the Android UiAu |
| `mint-test` | a new spec under `steps/**` | Write and mint a new codeless test on iOS or Android — probe the route on the phone, write the spec, mint it, read the journal, then prove it with a $ |
| `review-codeless-change` | before committing a framework change | Review a change to this framework (base/, ios/, android/, app/, specs, journals, skills, docs) the same way every time — the automatic checks, two cod |
| `simplify` | code that grew too complex | Propose simplifications for over-engineered or hard-to-read code in this framework. |

## Commands

```sh
./setup.sh                                          # python packages (mcp, Pillow)
python3 qa.py doctor                                # check the host, the app profile and the phones
python3 qa.py [--platform android] execute-test <name>
python3 qa.py [--platform android] execute-regression
python3 qa.py report | verify | coverage | devices
python3 qa.py [--platform android] down             # stop that platform's servers
bash base/native_teardown.sh                        # stop everything, both platforms
python3 -m unittest discover -s base -p 'test_*.py'
python3 -m unittest discover -s android -p 'test_*.py'
python3 -m unittest discover -s ios -p 'test_*.py'
python3 base/verify_journals.py
python3 rules.py --check && python3 skills_index.py --check
```

## Layout

- `qa.py` — command line; `base/` — shared runner, replay, journals, reports; `ios/`, `android/` — the platform
  backends and server scripts.
- `app/` — app profile (`app.json`), popups, prompt notes, shared flows, optional catalog.
- `steps/<platform>/` — specs; `journals/<platform>/` — replay journals; `output/` — run output (not committed).
- `.claude/skills/` — the skills in the Skills Index above; `.claude/agents/code-reviewer.md` — the read-only
  reviewer the review skill launches.
