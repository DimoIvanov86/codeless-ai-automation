# Setup

## Host

1. Python 3.10 or newer (`python3 -V`). On macOS the system Python is too old; `brew install python@3.13`.
2. `./setup.sh` installs `mcp` and `Pillow` into that interpreter.
3. The Claude Code CLI, signed in (`claude` on PATH). Only minting needs it; replay does not.
4. `python3 qa.py doctor` (and `python3 qa.py --platform android doctor`) checks everything below.

## Android

- Android platform tools: `brew install --cask android-platform-tools` (for `adb`).
- On the phone: Developer options, USB debugging on, and the Mac authorised (`adb devices` shows `device`).
- Set the animation scales to 0.5 (Developer options), not 0: some apps skip screens when animations are off.
- `android/android_up.sh` downloads the pinned Appium UiAutomator2 server APKs into `.cache/` (checksums are
  verified), installs them, installs the app build (`CL_APP_APK` or the `.apk` in `app/`) when the phone has a
  different version, starts the server and forwards `localhost:8300`. `qa.py` runs it for you.

## iOS

- Xcode, then `xcode-select --install`.
- `brew install libimobiledevice` for `iproxy` and `idevice_id`.
- Check out xcui-server next to this repo (`../xcui-server`) or set `CL_XCUI_PROJECT`. Open it in Xcode once and
  set your signing team on its targets (see its README), or export `CL_DEVELOPMENT_TEAM=<team id>` and the build passes it to xcodebuild; change the `com.example.*` bundle ids if your team needs
  to. If you change the UI-test target's bundle id, set `CL_XCUI_RUNNER_BUNDLE` to `<that id>.xctrunner`.
- On the phone: Settings > Privacy & Security > Developer Mode on, and Settings > Developer > Enable UI Automation
  on. Trust the Mac when asked.
- An `.ipa` of the app under test, signed for the phone: `CL_APP_IPA`, or put it in `app/`. Each test reinstalls
  it to start signed out.
- `qa.py` builds the server at the start of every run (`--no-rebuild` or `CL_NATIVE_REBUILD=0` skips that), starts
  it on the phone (`ios/ios_up.sh`) and forwards `localhost:8200` with `iproxy`.

## The app

Fill in `app/app.json` (ids, accounts) and export the account variables it names, for example:

```sh
export CL_ACCOUNT_MAIN_EMAIL=...
export CL_ACCOUNT_MAIN_PASSWORD=...
```

See the README's "Adding your app" section for the rest of `app/`.

## Several phones

Connect them all: `execute-regression` spreads the tests over every connected phone of the platform, each on its
own local port (iOS 8200, 8201, ...; Android 8300, 8301, ...). `--devices` or `CL_DEVICES` limits the set. A
two-phone spec (`second_device`) runs on two iPhones at once.

## When you are done

`python3 qa.py [--platform android] down` stops that platform's servers and forwards; `bash base/native_teardown.sh` stops everything. An idle iOS server still uses device storage, and an app left
running on a media screen uses much more, so stop them after any manual session.
