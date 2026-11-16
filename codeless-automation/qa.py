#!/usr/bin/env python3
"""qa — command-line front door for the codeless framework.

Each command sets environment variables and runs the scripts in base/ or the platform's server script.

  qa execute-regression        run every minted test on all connected phones
  qa execute-test <name>       run one test
  qa execute-remint <pattern>  discard and re-mint journals whose flow changed on purpose
  qa coverage                  how much of each test is machine-checked
  qa up [--fresh] | qa down    start the device server / stop this platform's servers
  qa report | verify | devices | doctor

See docs/CLI.md and docs/ENV.md.
"""
import argparse
import fnmatch
import glob
import importlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent
# ai_config reads CL_PLATFORM at import time, so --platform must be in the environment first.
for i, arg in enumerate(sys.argv[1:], 1):
    if arg.startswith("--platform="):
        os.environ["CL_PLATFORM"] = arg.split("=", 1)[1]
    elif arg == "--platform" and i + 1 < len(sys.argv):
        os.environ["CL_PLATFORM"] = sys.argv[i + 1]
os.environ.setdefault("CL_PLATFORM", "ios")
PLATFORM = os.environ["CL_PLATFORM"].lower()
ANDROID = PLATFORM == "android"
sys.path.insert(0, str(REPO / "base"))
from ai_config import (DEFAULT_PORT, spec_paths, journal_path, rel_to_repo as _rel, spec_path as _spec_path,  # noqa: E402
                       test_case_of, connected_devices, app_profile, APP_PROFILE, APP_DIR)
from journal import (CHECK_TOOLS, journal_expect_count, forget_parked_heal, parked_files_locked,  # noqa: E402
                     put_journal)

STEPS_DIR = REPO / "steps" / PLATFORM
STACK = "android/android_up.sh" if ANDROID else "ios/ios_up.sh"
DRY = False   # --print: show the command instead of running it

# (flag, env var, value when set); also the env keys --print shows
_FLAG_ENV = [("replay", "CL_REPLAY_MODE", None), ("udid", "CL_UDID", None), ("devices", "CL_DEVICES", None),
             ("no_escalate", "CL_ESCALATE", "0"), ("keep", "CL_KEEP_SERVERS", "1"),
             ("no_rebuild", "CL_NATIVE_REBUILD", "0")]


def _env(args, **extra):
    env = dict(os.environ)
    for attr, key, const in _FLAG_ENV:
        v = getattr(args, attr, None)
        if v:
            env[key] = const if const is not None else v
    env.update({k: v for k, v in extra.items() if v is not None})
    return env


def _run(cmd, env=None):
    if DRY:
        keys = [k for _, k, _ in _FLAG_ENV] + ["CL_PLATFORM"]
        print("[--print] would run:", " ".join(cmd))
        print("[--print] env:", {k: env[k] for k in keys if env and k in env})
        return 0
    print("›", " ".join(cmd))
    return subprocess.run(cmd, cwd=str(REPO), env=env).returncode


def minted_specs():
    """Every spec whose test has a promoted journal."""
    return [_rel(sp) for sp in spec_paths(STEPS_DIR) if journal_path(test_case_of(sp), sp).exists()]


def cmd_regression(args):
    specs = minted_specs()
    if not specs:
        print(f"no minted tests (no journals under journals/{PLATFORM}/)")
        return 1
    print(f"execute-regression: {len(specs)} minted test(s) on all connected phones")
    return _run(["python3", "base/run_suite.py", *specs], _env(args))


def cmd_test(args):
    sp = _spec_path(args.test)
    if not sp.exists():
        print(f"spec not found: {sp}")
        return 1
    print(f"execute-test: {sp.name}")
    return _run(["python3", "base/run_suite.py", _rel(sp)], _env(args))


def _declared_expectations(spec):
    return sum(1 for s in (spec.get("steps") or []) if (s.get("expected") or "").strip())


def _journal_quality(path):
    """(checks, unanchored tap_coords, actions): a re-mint must not lose checks or add blind coordinate taps."""
    try:
        acts = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return (0, 0, 0)
    acts = [a for a in acts if a.get("tool")]
    blind = sum(1 for a in acts if a["tool"] == "tap_coords" and not (a.get("args") or {}).get("anchor"))
    return (sum(1 for a in acts if a["tool"] in CHECK_TOOLS), blind, len(acts))


def remint_candidates():
    """(test_case, verified, declared, actions) for every minted test."""
    out = []
    for sp in spec_paths(STEPS_DIR):
        tc = test_case_of(sp)
        jr = journal_path(tc, sp)
        if not jr.exists():
            continue
        try:
            spec = json.loads(sp.read_text())
        except (OSError, ValueError):
            continue
        acts = [l for l in jr.read_text().splitlines() if l.strip() and '"tool"' in l]
        out.append((tc, journal_expect_count(jr), _declared_expectations(spec), len(acts)))
    return out


def remint_batch(n):
    """The next N tests to re-mint: biggest verification gap first, cheapest on ties."""
    rows = [(max(0, d - v), a, tc) for tc, v, d, a in remint_candidates()]
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [tc for _gain, _a, tc in rows[:n]]


def remint_matches(pattern, touching, tests="", batch=0):
    """Specs to re-mint: --tests, else --batch, else a name glob and/or text found in the spec or its journal
    (a test can pass through a changed screen without its spec naming it)."""
    named = None
    if tests:
        named = {t.strip() for t in tests.split(",") if t.strip()}
    elif batch:
        named = set(remint_batch(batch))
    out = []
    for sp in spec_paths(STEPS_DIR):
        tc = test_case_of(sp)
        if named is not None:
            if tc not in named:
                continue
        elif pattern and pattern != "all" and not fnmatch.fnmatch(tc, pattern):
            continue
        if touching:
            hay = sp.read_text()
            jr = journal_path(tc, sp)
            if jr.exists():
                hay += jr.read_text()
            if touching.lower() not in hay.lower():
                continue
        out.append(sp)
    return out


def _restore_archived(old, new):
    """Put the archived journal `old` back as `new`, rather than leave the test without a journal when the re-mint
    promoted nothing. False when a journal arrived there in the meantime."""
    with parked_files_locked(new):
        if new.exists():   # a run on another phone promoted its own mint a moment ago
            return False
        put_journal(old, new)
        return True


def _acceptance_check(arch, specs):
    """Compare each re-minted journal with its archived one; restore the archive where nothing was promoted."""
    print("\n== re-mint acceptance check (vs the archived journal) ==")
    print(f"    {'test':40} {'checks':>12}  {'blind taps':>12}  verdict")
    worse = []
    spec_of = {test_case_of(sp): sp for sp in specs}
    for old in sorted(arch.iterdir()):
        new = journal_path(old.stem, spec_of.get(old.stem))
        old_checks, old_blind, _ = _journal_quality(old)
        new_checks, new_blind, _ = _journal_quality(new) if new.exists() else (0, 0, 0)
        why = []
        if new_checks < old_checks:
            why.append("fewer checks")
        elif new_checks == old_checks:
            why.append("no gain")
        if new_blind > old_blind:
            why.append("more blind taps")
        flag = " + ".join(why) if why else "OK"
        if why:
            worse.append(old.name)
        if not new.exists() and _restore_archived(old, new):
            flag += "  -> archived journal restored"
        print(f"    {old.stem:40} {old_checks:>5} -> {new_checks:<4} {old_blind:>5} -> {new_blind:<4}  {flag}")
    if worse:
        print(f"\n!! {len(worse)} re-mint(s) did not improve verification. Review before trusting them:")
        for w in worse:
            print(f"     {w}   restore: cp {_rel(arch / w)} {_rel(journal_path(Path(w).stem, spec_of.get(Path(w).stem)))}")


def cmd_remint(args):
    """Discard and re-mint the journals of tests whose flow changed on purpose.

    The under-verification gate keeps a route that checks less from replacing a good journal, because an app change
    and an app bug look the same on the phone; running this says the change is intended. If the spec is what
    changed, edit the spec instead: a new spec_sha already invalidates the journal."""
    specs = remint_matches(args.pattern, args.touching, args.tests, args.batch)
    if not specs:
        print("execute-remint: nothing matched — check the pattern / --tests / --batch / --touching")
        return 1
    print(f"execute-remint: {len(specs)} test(s) will discard their cached journal and re-mint from spec "
          f"(one model run each — this costs real money):")
    for sp in specs:
        tc = test_case_of(sp)
        jr = journal_path(tc, sp)
        cur = f"{journal_expect_count(jr)} checks" if jr.exists() else "no journal"
        print(f"    {tc:44} ({cur})")
    print("  reminder: if the spec is what changed, edit the spec instead — spec_sha already re-mints it.")
    if DRY:
        return 0
    if not args.yes and input("  proceed? [y/N] ").strip().lower() not in ("y", "yes"):
        print("  aborted.")
        return 1
    # archive first: a re-mint can come out worse than the journal it replaces
    stamp = time.strftime("%Y%m%d-%H%M%S")
    arch = REPO / "output" / "journals-archive" / stamp
    arch.mkdir(parents=True, exist_ok=True)
    for sp in specs:
        jr = journal_path(test_case_of(sp), sp)
        with parked_files_locked(jr):   # never in the middle of a replay judging the parked candidate
            if jr.exists():
                shutil.copy2(jr, arch / jr.name)
                jr.unlink()
            forget_parked_heal(jr)
    print(f"  archived {len(list(arch.iterdir()))} journal(s) -> {_rel(arch)}")
    rc = _run(["python3", "base/run_suite.py", *[_rel(sp) for sp in specs]],
              _env(args, CL_REPLAY_MODE="model"))
    # The deleted journal left no baseline for the run's own gate, so compare with the archive afterwards.
    _acceptance_check(arch, specs)
    return rc


def cmd_coverage(args):
    """Checks each journal performs per `expected` clause its spec declares, weakest first."""
    rows = []
    for sp in spec_paths(STEPS_DIR):
        try:
            spec = json.loads(sp.read_text())
        except (OSError, ValueError):
            continue
        tc = test_case_of(sp)
        jr = journal_path(tc, sp)
        if not jr.exists():
            continue
        declared = _declared_expectations(spec)
        rows.append(((journal_expect_count(jr) / declared) if declared else 0.0,
                     journal_expect_count(jr), declared, tc))
    if not rows:
        print("no minted tests to measure")
        return 1
    rows.sort()
    shown = rows if args.all else rows[:args.top]
    print(f"verification coverage — checks performed / spec expectations declared "
          f"({'all' if args.all else f'weakest {len(shown)}'} of {len(rows)} minted tests)\n")
    for r, v, d, tc in shown:
        bar = "#" * int(r * 20)
        print(f"  {v:>2}/{d:<3} {r*100:3.0f}% {bar:<20} {tc}")
    tv, td = sum(v for _, v, _, _ in rows), sum(d for _, _, d, _ in rows)
    weak = sum(1 for r, *_ in rows if r <= .25)
    print(f"\n  suite: {tv}/{td} = {tv/td*100:.0f}% of declared expectations are machine-checked")
    print(f"  {weak} test(s) at <=25% — these cannot detect a change in most of their own flow")
    return 0


def cmd_up(args):
    return _run(["bash", STACK, "up", *(["--rebuild"] if args.fresh else [])], _env(args))


def _port_base():
    """The first phone's local server port, as run_suite assigns them."""
    return int(os.environ.get("CL_SERVER_PORT_BASE", DEFAULT_PORT))


def _terminate_ios_apps():
    """Close the app on every iOS server that still answers; stop-all only stops the servers."""
    for port in range(_port_base(), _port_base() + max(1, len(connected_devices()))):
        url = f"http://localhost:{port}"
        try:
            urllib.request.urlopen(url + "/status", timeout=3).read()
            req = urllib.request.Request(url + "/terminate", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
            print(f"  terminated the app on :{port}")
        except OSError:
            continue


def cmd_down(args):
    if not ANDROID and not DRY:
        _terminate_ios_apps()
    return _run(["bash", STACK, "stop-all"], _env(args))


def cmd_report(args):
    return _run(["python3", "base/report_ai.py"], _env(args))


def cmd_verify(args):
    return _run(["python3", "base/verify_journals.py"], _env(args))


def cmd_devices(args):
    return _run(["adb", "devices", "-l"] if ANDROID else ["idevice_id", "-l"])


def _check(label, ok, detail):
    print(f"  {label:<20}: {detail}")
    return ok


def _tools_ok(tools):
    ok = True
    for exe, how in tools:
        found = shutil.which(exe)
        ok = _check(exe, bool(found), "ok" if found else "missing — " + how) and ok
    return ok


def _python_ok():
    """Python 3.10+ and the packages the device backends import. The version comes first: on a too-old
    interpreter `mcp` would show as missing and send you to reinstall it. The fix is always setup.sh, which
    installs into the interpreter that runs qa.py."""
    ok = sys.version_info >= (3, 10)
    print(f"  python {sys.version_info.major}.{sys.version_info.minor:<12}: "
          f"{'ok' if ok else 'TOO OLD — need 3.10+ for mcp'}")
    for mods, pkg in ((("mcp.server.fastmcp", "mcp.server.mcpserver"), "mcp"), (("PIL",), "Pillow")):
        try:
            have = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            have = None
        if any(_importable(m) for m in mods):
            state = f"ok ({pkg} {have})"
        else:
            state = (f"broken — {pkg} {have} installed but not importable; sh setup.sh"
                     if have else "missing — sh setup.sh")
            ok = False
        print(f"  python {pkg:<13}: {state}")
    return ok


def _importable(mod):
    try:
        importlib.import_module(mod)
        return True
    except Exception:  # noqa: BLE001 — a broken package can raise anything on import
        return False


def _app_ok():
    """app/app.json is readable and names the app for this platform."""
    try:
        block = app_profile().get(PLATFORM) or {}
    except SystemExit as e:
        return _check("app profile", False, str(e).lstrip("! "))
    app_id = block.get("package" if ANDROID else "bundle_id")
    return _check("app profile", bool(app_id),
                  f"ok ({app_id})" if app_id else f"no {PLATFORM} app id in {_rel(APP_PROFILE)}")


def _app_build(env_var, ext):
    hits = glob.glob(str(APP_DIR / f"*.{ext}"))
    name = os.environ.get(env_var) or (Path(hits[0]).name if len(hits) == 1 else "")
    detail = name or ("none (set " + env_var + f" or put one .{ext} in app/)" if not hits
                      else f"{len(hits)} in app/ — keep one or set {env_var}")
    print(f"  app .{ext:<15}: {detail}")


def _server_status(port, what):
    label = f"server :{port}"
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=3).read().decode()
        print(f"  {label:<20}: up   {body[:60]}")
    except OSError:
        print(f"  {label:<20}: down (a run starts {what} automatically)")


def _doctor_android():
    ok = _tools_ok((("adb", "install the Android platform-tools"), ("claude", "https://claude.com/claude-code")))
    ok = _python_ok() and ok
    ok = _app_ok() and ok
    apk_dir = REPO / ".cache" / "uiautomator2-server"
    apks = sorted(p.name for p in apk_dir.glob("*.apk")) if apk_dir.is_dir() else []
    print(f"  server APKs         : {', '.join(apks) if apks else 'not cached (qa up downloads and verifies them)'}")
    serials = connected_devices() if shutil.which("adb") else []
    ok = _check("phone(s) online", bool(serials),
                ", ".join(serials) if serials else "NONE — plug one in with USB debugging on") and ok
    package = (app_profile().get("android") or {}).get("package", "")
    for serial in serials:
        have = subprocess.run(["adb", "-s", serial, "shell", "pm", "path", package],
                              capture_output=True, text=True).stdout.strip() if package else ""
        print(f"  app on {serial[-8:]:<13}: {'installed' if have else 'NOT installed (qa up installs the .apk)'}")
        # at 0 some apps skip animated onboarding pages entirely, so a route minted at 0.5 breaks
        scales = [subprocess.run(["adb", "-s", serial, "shell", "settings", "get", "global", key],
                                 capture_output=True, text=True).stdout.strip() or "?"
                  for key in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale")]
        state = "ok (0.5)" if all(v == "0.5" for v in scales) else "not 0.5 — docs/SETUP.md sets all three to 0.5"
        print(f"  animations {serial[-8:]:<9}: {state} ({'/'.join(scales)})")
    _app_build("CL_APP_APK", "apk")
    _server_status(_port_base(), "UiAutomator2")
    print("  -> ready" if ok else "  -> not ready (see above)")
    return 0 if ok else 1


def _xcui_project():
    """The xcui-server checkout: CL_XCUI_PROJECT, else xcui-server next to this repo (as ios/ios_up.sh)."""
    return Path(os.environ.get("CL_XCUI_PROJECT") or REPO.parent / "xcui-server")


def cmd_doctor(args):
    """Check every prerequisite for the chosen platform."""
    if ANDROID:
        return _doctor_android()
    # binaries first: the device listing below needs idevice_id
    ok = _tools_ok((("idevice_id", "brew install libimobiledevice"),
                    ("iproxy", "brew install libimobiledevice"),
                    ("xcodebuild", "install Xcode, then xcode-select --install"),
                    ("claude", "https://claude.com/claude-code")))
    ok = _python_ok() and ok
    ok = _app_ok() and ok
    proj = _xcui_project()
    has_proj = (proj / "XCUIServer.xcodeproj").is_dir()
    ok = _check("XCUI server project", has_proj,
                f"ok  {proj}" if has_proj else f"NOT FOUND at {proj} — clone xcui-server there or set CL_XCUI_PROJECT") and ok
    ids = connected_devices() if shutil.which("idevice_id") else []
    ok = _check("device(s) connected", bool(ids), ", ".join(ids) if ids else "NONE — connect a phone or set CL_UDID") and ok
    _app_build("CL_APP_IPA", "ipa")
    _server_status(_port_base(), "the XCUITest server")
    print("  -> ready" if ok else "  -> not ready (see above)")
    return 0 if ok else 1


def _common(p, *, device=True, run=True):
    if run:
        p.add_argument("--replay", choices=["auto", "model", "replay"], help="default: auto")
        p.add_argument("--no-escalate", action="store_true", help="no model escalation")
        p.add_argument("--keep", action="store_true", help="leave the server up afterwards")
        p.add_argument("--no-rebuild", action="store_true", help="reuse the built server")
    if device:
        p.add_argument("--udid", help="target one phone (default: auto-discover)")
        p.add_argument("--devices", help="comma-separated device ids for a multi-device run")


def main():
    ap = argparse.ArgumentParser(prog="qa", description="Codeless test framework.")
    ap.add_argument("--print", dest="dry", action="store_true", help="show the command and env, don't run")
    ap.add_argument("--platform", choices=["ios", "android"], default=PLATFORM,
                    help="which phones to drive (default: $CL_PLATFORM, else ios)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("execute-regression", help="run every minted test on all connected phones")
    _common(p)
    p.set_defaults(func=cmd_regression)

    p = sub.add_parser("execute-test", help="run one test")
    p.add_argument("test", help="spec name (e.g. searchArticle) or path")
    _common(p)
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("coverage", help="how much of each test is machine-checked")
    p.add_argument("--top", type=int, default=20, help="show the N weakest tests (default 20)")
    p.add_argument("--all", action="store_true", help="show every minted test")
    p.set_defaults(func=cmd_coverage)

    p = sub.add_parser("execute-remint", help="discard and re-mint journals whose flow changed on purpose")
    p.add_argument("pattern", nargs="?", default="", help="test-name glob, or 'all'")
    p.add_argument("--touching", default="", help="only tests whose spec or journal mentions this text")
    p.add_argument("--tests", default="", help="comma-separated test names")
    p.add_argument("--batch", type=int, default=0, help="the next N tests, weakest coverage first")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    _common(p)
    p.set_defaults(func=cmd_remint)

    p = sub.add_parser("up", help="start the device server")
    p.add_argument("--fresh", action="store_true", help="rebuild the server first")
    _common(p, run=False)
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", help="stop this platform's device servers and forwards")
    _common(p, run=False, device=False)
    p.set_defaults(func=cmd_down)

    for name, fn, helptext in [("report", cmd_report, "rebuild the HTML report"),
                               ("verify", cmd_verify, "scan journals for secrets and recording bugs"),
                               ("devices", cmd_devices, "list connected phones"),
                               ("doctor", cmd_doctor, "check host tools, python packages, app profile, devices")]:
        p = sub.add_parser(name, help=helptext)
        p.set_defaults(func=fn)

    args = ap.parse_args()
    global DRY
    DRY = args.dry
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
