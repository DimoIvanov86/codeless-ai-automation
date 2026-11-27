---
name: drive-ios-server
description: Drive an iPhone through the resident xcui-server (HTTP on :8200 through iproxy) to explore a screen, find real accessibility ids for a spec, read a system alert, or work out why a query misses. Not for running a test (use execute-test).
allowed-tools: Bash, Read, Grep, Glob
---

# Drive an iPhone

The iOS backend is xcui-server, a sibling project (`../xcui-server`, or `CL_XCUI_PROJECT`): one XCUITest method that
runs an HTTP server on the phone. `ios/ios_up.sh` builds and starts it and forwards the port over USB with
`iproxy`. Its README has the full route list.

## Bring up and take down

```bash
python3 qa.py doctor              # xcodebuild, iproxy, idevice_id, the server project, the phone
python3 qa.py up                  # ios/ios_up.sh up: start the server and the forward
bash ios/ios_up.sh --rebuild   # after changing the server's Swift code
```

The server is ready when its log (`$TMPDIR/cl_resident_server_<port>.log`) shows `XCUI_SERVER_READY port=...`.
When you finish, terminate the app and stop the server:

```bash
curl -s -X POST localhost:8200/terminate
python3 qa.py down                # ios/ios_up.sh stop-all: servers and iproxy forwards
```

Stopping the server does not close the app, so always terminate it first. Several phones:
`CL_UDID=<udid> CL_SERVER_PORT=8201 bash ios/ios_up.sh up` gives each phone its own local port.

## The helper

```python
import json, urllib.request
BASE = "http://localhost:8200"
def post(path, body=None, timeout=90):
    req = urllib.request.Request(BASE + path, data=json.dumps(body or {}).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")
def shot(dest="output/screen.png"):
    open(dest, "wb").write(urllib.request.urlopen(BASE + "/screenshot", timeout=30).read())

post("/launch", {"bundleId": "<the bundle_id from app/app.json>"})
```

`/launch` needs `bundleId`; until the first launch, app routes answer `NO_APP`.

## Identify first

Read the element list before taking a screenshot:

```python
els = post("/describe", {"max": 250, "includeCells": True, "includeText": True})["elements"]
for e in els[:60]:
    print(e["type"], "|", e["id"], "|", e["label"][:40], "|", e["value"][:20], "| sel" if e["selected"] else "")
```

If `app/catalog.md` exists, match the live ids against it to name the screen. Act by the exact id the list printed:
`post("/tap", {"query": "<id>"})`. Take a screenshot only when the list cannot answer.

Attributes: most static text is in `label` with an empty `value`; `value` holds a field's text, a switch's state
(`"1"`/`"0"`) and some counts; `selected` is a tab's or cell's on/off. Coordinates are points (what `/tap {ptX, ptY}`
takes). Ids repeat on list rows (`/describe` keeps 6 per id): pick one with `index`, `contains` or `container`.
A field is best named by its placeholder plus `type` (`secureTextField` for a password).

## Alerts and popups

The server accepts a system alert only when its text asks for microphone, camera, location, notifications, tracking
or photos. Anything else stays up and is reported as `unexpectedAlert` by `/status` and `/permission`; decide what to
do with it yourself. `post("/permission", {"wait": 3})` accepts a late one on demand.

App popups are ordinary elements. Find the control that closes one, and add the popup to `app/popups.py` so the replay
sweep closes it and a recorded close replays as optional. System sheets live in SpringBoard: use
`{"target": "com.apple.springboard"}` or `/probe {"scope": "springboard"}`.

## When a query misses

`NO_MATCH`, `found: false` or `OFF_SCREEN` usually means the app is not where you think: a popup on top, an alert, a
different build, a skipped onboarding step. Do one `/describe` and one screenshot, work out what is up, fix the route
(`/permission`, the popup's close, `/scrollTo` for `OFF_SCREEN`), then go back to driving by id. `COVERED` means a
header, tab bar or keyboard lies over the target. `busy` means the app's main thread is busy and nothing ran: poll
`/status` until `mainBusy` is false, then retry. `timeout` on a read (`/find`, `/describe`) is the same.

Every touch answer carries two flags. `tapped` says some touch happened, possibly only a preparatory one (the reveal
tap, closing the keyboard, an earlier picker wheel, part of the text); `done` says the route's own action started.

- `timeout` with `done: true`: the action was made.
- `tapped: false`: nothing was touched, so it is safe to retry.
- `timeout` without `done`, an error such as `TOO_LATE` or `COVERED` with `tapped: true`, or a lost answer: the
  screen may have changed. Look at it before trying again.

`TOO_LATE` means the deadline passed before the action; with `tapped: false` nothing was touched. For `/type`
without `focused`, `done` only means the text was typed at least once; the field is cleared and typed again on
every call, so resending it is safe. Focused typing appends, so it is never resent. `/status` reports
the bound as `mainTimeout`.

## Routes

From the xcui-server README (it is the reference). `target` (a bundle id) and `scope: "springboard"` read another
process's UI, such as a system sheet.

| Route | Body | Answers |
|---|---|---|
| `GET /status` | | `ready`, `server`, `api`, `unexpectedAlert`, `mainBusy`, `mainTimeout`, `thermal` |
| `/launch` | `bundleId`, `language`, `locale` | `ok` |
| `/terminate` | | `ok` |
| `/describe` | `max`, `maxPerId`, `includeCells`, `includeText`, `target`, `scope` | `elements[]` |
| `/find` | `query`, `type`, `index`, `container`, `contains`, `withLabel`, `timeout`, `hittable`, `field`, `target`, `scope` | `found`, `hittable`, `elementType`, `id`, `label`, `value`, `selected`, frame |
| `/tap` | `query` (+ `type`, `index`, `container`, `contains`, `withLabel`, `target`, `scope`, `timeout`), or `ptX/ptY`, or `nx/ny` | `ok`, `tapped`, `done`, `id`, `label`; errors `NO_MATCH`, `NOT_FOUND`, `OFF_SCREEN`, `COVERED`, `TOO_LATE` |
| `/tapAnchored` | `anchor`, `targetType` | `ok`; errors `NO_ANCHOR`, `ANCHOR_NOT_VISIBLE`, `ANCHOR_OR_TARGET_NOT_FOUND`, `OFF_SCREEN` |
| `/revealAndTap` | `query`, `revealNx/revealNy`, `targetX/targetY` | `ok`; error `TARGET_NOT_ON_HUD` |
| `/type` | `text`, `query`, `type`, `index`, `container`, `focused`, `target`, `scope` | `ok`, `value`; errors `NO_FIELD`, `NOT_FOCUSED`, `FIELD_GONE`, `TYPE_DEADLINE`, `TYPE_MISMATCH`, `SECURE_LEN_MISMATCH` |
| `/scroll` / `/scrollTo` | `direction` (the way the finger moves) / `query`, `maxSteps`, `center` | `ok`, `steps`; `/scrollTo` errors `END_OF_LIST`, `NOT_REACHED` |
| `/drag` | `nx1,ny1,nx2,ny2`, `duration` | `ok` |
| `/probe` | `queries[]`, `target`, `scope` | `present[]` |
| `/permission` | `wait`, `button` | `ok`, `button`, `unexpectedAlert` |
| `/setPicker` | `values[]` | `ok`; error `NO_PICKER` |
| `/back` | `buttonOnly` | `ok`, `mode`, or `NO_NAV_BACK` |
| `/mediaPlayPause` | | `ok` (the hardware Play/Pause key; this framework does not use it) |
| `GET /screenshot` | | PNG |

Any route can also answer `NO_APP`, `timeout`, `busy` or `crashed: true`. The touch routes (`/tap`, `/tapAnchored`,
`/revealAndTap`, `/type`, `/scroll`, `/scrollTo`, `/drag`, `/setPicker`, `/back`, `/permission`) also report `tapped`
and `done` and can answer `TOO_LATE`.

Never guess an id from memory: read it off `/describe` first.
