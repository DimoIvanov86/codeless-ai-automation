---
name: drive-android-server
description: Drive an Android phone through the framework's own driver (android/android_device.py over the UiAutomator2 server) to explore a screen, find real resource ids for a spec, or work out why a query misses. Not for running a test (use execute-test).
allowed-tools: Bash, Read, Grep, Glob
---

# Drive an Android phone

The pinned Appium UiAutomator2 server APK runs on the phone; `android/android_device.py` talks to it over HTTP
through `adb forward` (no Node, no Appium server). Every call answers a dict with the same field names the iOS server
uses (`ok`, `found`, `id`, `label`, `value`, `selected`, `elementType`, `error`), so what you learn here carries over
to specs and journals.

## Bring up and take down

```bash
python3 qa.py --platform android doctor   # adb, phone online, app installed, server APK
python3 qa.py --platform android up       # install the server/app if needed, start it, forward :8300
python3 qa.py --platform android down     # when you finish: force-stops the app and the server, removes forwards
```

Android allows one UiAutomation client per phone: don't run `uiautomator dump` or another automation tool on a
phone this stack is using. Several phones: `CL_UDID=<serial> CL_SERVER_PORT=8301 bash android/android_up.sh up`, then
`AndroidDevice("http://localhost:8301", "<serial>")`.

## The helper

Run from the repo root with `CL_PLATFORM=android`:

```python
import sys; sys.path[:0] = ["base", "android"]
from android_device import AndroidDevice
d = AndroidDevice()          # CL_SERVER_URL / CL_UDID, else the alphabetically first phone, on :8300
d.launch({})                 # the app from app/app.json
open("output/screen.png", "wb").write(d.screenshot_png())
```

## Identify first

Read the element list before taking a screenshot:

```python
for e in d.describe({"max": 250, "includeText": True})["elements"][:60]:
    print(e["type"], "|", e["id"], "|", e["label"][:40], "|", e["value"][:20], "|", e["hint"][:20],
          "| sel" if e["selected"] else "")
```

If `app/catalog.md` exists, match the live ids against it to name the screen. Then act by the id the list printed:
`d.tap({"query": "btn_next"})`. Take a screenshot only when the list cannot answer.

Attributes:
- `id` is the resource id without the `<package>:id/` prefix.
- `label` is the visible text, else the content-description.
- `value` is what a field holds (empty while it shows its hint); `hint` is the placeholder.
- `selected` is `checked` for switches and checkboxes.
- Coordinates are device pixels.

Ids repeat in lists. `d.matches({"query": "title"})` lists every visible match; pass `index`, `contains` or
`container` to pick one. For fields, `d.field_identity({"query": "<id>"})` shows a field's id, hint, whether it is a
password field, and its own container, which is how a spec should name it.

## Permission dialogs and popups

System permission dialogs (microphone, camera, location, notifications, photos) are accepted before every call, and
on demand with `d.permission(wait=3)`. A dialog whose text matches none of those is left up and reported as
`unexpectedAlert`; never accept it blindly.

App popups (rating prompts, tips, what's-new dialogs) are ordinary elements. Find the control that closes one without
acting on what lies under it, and add the popup to `app/popups.py` so the replay sweep closes it and a recorded close
replays as optional.

## Reset

`d.reset_app()` force-stops the app and clears its data: signed out, permissions revoked. It is the per-test reset.

## When a query misses

`NO_MATCH`, `found: False` or `OFF_SCREEN` usually means the app is not where you think: a popup on top, a
permission dialog, a different build, a skipped onboarding step. Do one `describe` and one screenshot, work out what
is up, fix the route (`d.permission()`, the popup's close, `d.scroll_to({"query": ...})` for `OFF_SCREEN`), then go
back to driving by id. `COVERED` means the target is under a bar listed in `covering_bar_ids` or under the keyboard.
`CLICK_FAILED` means the server refused the touch; it may have landed, so look before trying again.

## Call reference

| Call | Body | Answers |
|---|---|---|
| `describe(p)` | `max` (40), `includeText`, `maxPerId` (6), `target` (a package) | `elements[]` with `type,id,label,value,hint,selected,enabled,x,y,w,h` |
| `find(p)` | `query`, `timeout`, `type`, `container`, `index`, `contains`, `target`, `field` | `found`, `hittable`, `elementType`, `id`, `label`, `value`, `hint`, `selected` |
| `matches(p)` / `field_identity(p)` | `query` (+ `type`) | every visible match / a field's `id`, `hint`, `password` and `container` |
| `probe(p)` | `queries[]`, `scope` (`system` to look outside the app) | `present[]` |
| `tap(p)` | `query` + `index`/`contains`/`container`/`type`/`target`, `timeout`; or `ptX,ptY` (pixels); or `nx,ny` (fractions) | `ok`, `id`, `label`, `mode`, `error` (`NO_MATCH`, `OFF_SCREEN`, `COVERED`, `CLICK_FAILED`, `UNEXPECTED_ALERT`) |
| `type(p)` | `query` (hint, id or label), `text`, `type`, `container`, `focused` | `ok`, `value`, `error` (`NO_FIELD`, `TYPE_MISMATCH`, `SECURE_LEN_MISMATCH`) |
| `scroll(p)` / `scroll_to(p)` | `direction` (the way the finger moves) / `query`, `maxSteps` | `ok`, `steps`, `error` |
| `drag(p)` | `nx1,ny1,nx2,ny2`, `duration` | `ok` |
| `tap_anchored(p)` / `reveal_and_tap(p)` | `anchor`, `targetType` / `query`, `revealNx,revealNy` | `ok`, `error` |
| `permission(wait)` | seconds | `ok`, `button`, `unexpectedAlert` |
| `launch(p)` / `terminate()` / `reset_app()` | `bundleId`, `locale` | `ok` |
| `back()` / `set_picker(p)` | — / `values[]` | `ok` |
| `screenshot_png()` | — | PNG bytes |

Never guess an id from memory: read it off `describe` first.
