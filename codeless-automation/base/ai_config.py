"""Shared configuration: paths, the platform, model tiers and the app profile (app/app.json).

Imports only the standard library, so every other module can import it first.
"""
import fcntl
import functools
import http.client
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Every script imports this module first, so this is where the platform folders join the import path.
for _platform_dir in ("ios", "android"):
    if str(REPO / _platform_dir) not in sys.path:
        sys.path.append(str(REPO / _platform_dir))

PLATFORM = os.environ.get("CL_PLATFORM", "ios").lower()   # ios | android
# Separate local port ranges, so an iOS and an Android session can share one Mac (phone i gets base + i).
DEFAULT_PORT = "8300" if PLATFORM == "android" else "8200"

# What a call to a device server can raise: a dropped connection, a bad answer, a driver error.
DEVICE_ERRORS = (OSError, RuntimeError, ValueError, http.client.HTTPException)

APP_DIR = REPO / "app"
APP_PROFILE = APP_DIR / "app.json"


@functools.lru_cache(maxsize=1)
def app_profile():
    try:
        return json.loads(APP_PROFILE.read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(f"!! cannot read the app profile {APP_PROFILE}: {e}")


def platform_profile(platform=None):
    """The `ios` or `android` block of app.json."""
    return app_profile().get(platform or PLATFORM) or {}


def account_credentials(name):
    """(email, password) of an app.json account, read from the environment variables it names."""
    accounts = app_profile().get("accounts") or {}
    if name not in accounts:
        raise SystemExit(f"!! account '{name}' is not defined in {APP_PROFILE} (known: {', '.join(accounts) or 'none'})")
    acct = accounts[name]
    return os.environ.get(acct.get("email_env", ""), ""), os.environ.get(acct.get("password_env", ""), "")


def all_account_credentials():
    return {name: account_credentials(name) for name in (app_profile().get("accounts") or {})}


def spec_var_value(src):
    """A spec `vars` value: {"env": "CL_..."} reads that variable, anything else is a literal."""
    if isinstance(src, dict) and src.get("env"):
        return os.environ.get(src["env"], "")
    return str(src)


BUNDLE_ID = os.environ.get("CL_BUNDLE_ID") or platform_profile().get(
    "package" if PLATFORM == "android" else "bundle_id", "")

STEPS_DIR = REPO / "steps" / PLATFORM
FLOWS_DIR = APP_DIR / "flows" / PLATFORM          # shared flows that specs call with {"flow": "<name>"}
JOURNALS_DIR = REPO / "journals" / PLATFORM
SESSION_DIR = REPO / "output/results/session"     # one record per test in the current session
MODEL_PREFS = REPO / "base/model_prefs.json"      # {test_case: "max"} for tests that needed the strong tier



def model_prefs():
    """{test_case: "max"} for tests pinned to the strong tier."""
    try:
        return json.loads(MODEL_PREFS.read_text())
    except (OSError, ValueError):
        return {}


def pin_model(test_case, model):
    """Pin a test to a model tier. Parallel runners pin at the same time, so the update is locked and the file is
    replaced atomically."""
    lock = MODEL_PREFS.with_suffix(".lock")
    try:
        with open(lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            prefs = model_prefs()
            prefs[test_case] = model
            tmp = MODEL_PREFS.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(prefs, indent=2, sort_keys=True) + "\n")
            tmp.replace(MODEL_PREFS)
    except OSError as e:
        print("   model pin failed:", e)


def test_usage_limited(test_case):
    """The usage-limit message a test's session record carries in this session, else ''."""
    tag = test_case + os.environ.get("SESSION_TAG", "")
    try:
        return json.loads((SESSION_DIR / f"{tag}.json").read_text()).get("usage_limited") or ""
    except (OSError, ValueError, AttributeError):
        return ""


def test_overall(test_case):
    """The verdict of a test's session record in this session, or None."""
    tag = test_case + os.environ.get("SESSION_TAG", "")
    try:
        return json.loads((SESSION_DIR / f"{tag}.json").read_text()).get("overall")
    except (OSError, ValueError):
        return None

def _default_spec_path():
    hit = sorted(STEPS_DIR.rglob("searchArticle.steps.json"))
    return hit[0] if hit else STEPS_DIR / "searchArticle.steps.json"


STEPS_FILE = (REPO / os.environ["CL_STEPS_FILE"]) if os.environ.get("CL_STEPS_FILE") else _default_spec_path()


def run_slot():
    """This runner's slot when several phones run in parallel: the phone's local port, or "" for the default
    single-phone port, so single-phone paths keep their plain names."""
    slot = os.environ.get("CL_RUN_SLOT", "").strip()
    if slot and slot != DEFAULT_PORT:
        return slot
    url = os.environ.get("CL_SERVER_URL", "")
    port = url.rsplit(":", 1)[-1].split("/", 1)[0] if url else ""
    if port.isdigit() and port != DEFAULT_PORT:
        return port
    return ""


def _slot_suffix():
    s = run_slot()
    return f"_{s}" if s else ""


OUT = REPO / f"output/results/ai/ai_mcp_run{_slot_suffix()}.json"


def connected_devices():
    """Online phones of this platform, sorted (an `unauthorized` Android phone cannot be driven, so it is left out)."""
    try:
        if PLATFORM == "android":
            out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15).stdout
            return sorted(l.split()[0] for l in out.splitlines()[1:] if l.endswith("\tdevice"))
        out = subprocess.run(["idevice_id", "-l"], capture_output=True, text=True, timeout=15).stdout
        return sorted(l.strip() for l in out.splitlines() if l.strip())
    except (OSError, subprocess.SubprocessError):
        return []


def resolve_udid():
    """CL_UDID, else the connected phone of this platform, else ''."""
    u = os.environ.get("CL_UDID", "").strip()
    if u:
        return u
    kind = "Android" if PLATFORM == "android" else "iOS"
    ids = connected_devices()
    if not ids:
        print(f"!! no {kind} device found — connect a phone or set CL_UDID")
        return ""
    if len(ids) > 1:
        print(f"!! multiple {kind} devices {ids}; using {ids[0]} — set CL_UDID to choose")
    return ids[0]


def device_cfg():
    return {"udid": resolve_udid(), "platform": PLATFORM, "bundle_id": BUNDLE_ID,
            "ipa": os.environ.get("CL_APP_IPA", ""), "shot_px": int(os.environ.get("CL_SHOT_PX", "800"))}


def native_url():
    """URL of this phone's device server: CL_SERVER_URL, else CL_SERVER_PORT, else the default local forward."""
    if os.environ.get("CL_SERVER_URL"):
        return os.environ["CL_SERVER_URL"]
    return f"http://localhost:{os.environ.get('CL_SERVER_PORT') or DEFAULT_PORT}"


def second_device_env():
    """The env that points the device helpers at phone 2 of a two-phone spec, or None without a second phone."""
    udid = os.environ.get("CL_UDID_2", "").strip()
    if not udid:
        return None
    port = os.environ.get("CL_SERVER_PORT_2", "").strip()
    if not port:
        raise SystemExit("!! CL_UDID_2 is set but CL_SERVER_PORT_2 is not — run two-phone specs through run_suite / qa.py.")
    return {"CL_UDID": udid, "CL_SERVER_URL": f"http://localhost:{port}", "CL_SERVER_PORT": port,
            "CL_RUN_SLOT": port, "CL_DEVICE_INDEX": "2",
            "CL_DEVICE_LABEL": os.environ.get("CL_DEVICE_LABEL_2") or udid[-8:]}


@contextmanager
def device_env(overrides):
    """Run the block with `overrides` in os.environ. The device helpers read their phone from the environment,
    so this is how one process drives phone 2."""
    saved = {k: os.environ.get(k) for k in (overrides or {})}
    os.environ.update(overrides or {})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def rel_to_repo(p):
    p = Path(p)
    return str(p.relative_to(REPO)) if p.is_relative_to(REPO) else str(p)


# Specs and journals may sit in feature subfolders; these resolvers are the only code that knows about folders,
# and everything else addresses a test by its name.
def spec_path(name, base=STEPS_DIR):
    """A spec name or path -> its steps.json (searching subfolders, then the shared flows)."""
    p = Path(name)
    if p.suffix == ".json" and p.exists():
        return p
    leaf = name if name.endswith(".steps.json") else f"{name}.steps.json"
    if (base / leaf).exists():
        return base / leaf
    hits = sorted(base.rglob(leaf))
    if hits:
        return hits[0]
    if base == STEPS_DIR and (FLOWS_DIR / leaf).exists():
        return FLOWS_DIR / leaf
    return base / leaf


def spec_paths(base=STEPS_DIR):
    """Every spec under `base`, ordered by test name."""
    return sorted(base.rglob("*.steps.json"), key=lambda p: p.name)


def flow_spec_path(name):
    return FLOWS_DIR / f"{name}.steps.json"


def is_flow_spec(path):
    return Path(path).resolve().is_relative_to(APP_DIR / "flows")


def journal_path(test_case, spec_file=None, journals_dir=None):
    """Where a test's journal lives, else where it should go: mirroring its spec's folder, flows under flows/.
    Dot-folders (.tmp, .rejected, .candidates) never count as the live journal."""
    jd = Path(journals_dir or JOURNALS_DIR)
    for hit in sorted(jd.rglob(f"{test_case}.jsonl")):
        if not any(part.startswith(".") for part in hit.relative_to(jd).parts):
            return hit
    folder = ""
    if spec_file and is_flow_spec(spec_file):
        folder = "flows"
    elif spec_file and Path(spec_file).resolve().parent.is_relative_to(STEPS_DIR):
        folder = str(Path(spec_file).resolve().parent.relative_to(STEPS_DIR))
    return jd / f"{test_case}.jsonl" if folder in ("", ".") else jd / folder / f"{test_case}.jsonl"


def test_case_of(spec_file):
    p = Path(spec_file)
    try:
        return json.loads(p.read_text()).get("test_case", p.stem.replace(".steps", ""))
    except (OSError, ValueError):
        return p.stem.replace(".steps", "")


# Which shared flow a spec's account calls for, and the note that exempts a test whose subject is that flow.
FLOW_FOR_ACCOUNT = {"register": ("register_email", "_tests_registration"), "login": ("login_email", "_tests_login")}


def required_flow(spec, platform=PLATFORM):
    """The shared flow `spec` must call but does not, or None.

    Once a sign-in flow exists, tests call it instead of writing the sign-in out again; a test whose subject is
    the sign-in screens says so with the matching `_` note."""
    if spec.get("discovery") or not spec.get("steps"):
        return None
    acct = spec.get("account") or {}
    if not acct and app_profile().get("default_account"):
        acct = {"name": app_profile()["default_account"]}   # what accounts.resolve_account signs in as
    mode = acct.get("mode") or ("login" if acct.get("name") else "")
    name, exempt = FLOW_FOR_ACCOUNT.get(mode, (None, None))
    if not name or spec.get(exempt):
        return None
    if not (APP_DIR / "flows" / platform / f"{name}.steps.json").exists():
        return None
    if spec.get("test_case") == name or any(st.get("flow") == name for st in spec.get("steps") or []):
        return None
    return name


# Default hang guard per model run (CL_AI_TIMEOUT, which each tier sets); a spec's "timeout_s" overrides it.
_AI_TIMEOUT = os.environ.get("CL_AI_TIMEOUT")
OVERALL_TIMEOUT = int(_AI_TIMEOUT) if _AI_TIMEOUT else 1200

# Model tiers: (model, effort, timeout_s). CHEAP runs known flows and resumes, STRONG is the escalation for the same
# model, BLIND is for a new case with no steps.
CHEAP = ("claude-sonnet-5-5", "medium", 1200)
STRONG = ("claude-sonnet-5-5", "max", 1800)
BLIND = ("claude-opus-5-5", "xhigh", 2400)
REFEREE = ("claude-sonnet-5-5", "high", 600)   # the journal referee: text only, no device


def is_blind(spec):
    """A case with nothing to guide the agent: flagged as discovery, or no steps."""
    return bool(spec.get("discovery") or spec.get("tier") == "blind") or not spec.get("steps")


def tier_env(tier):
    model, effort, timeout = tier
    return {"CL_AI_MODEL": model, "CLAUDE_CODE_EFFORT_LEVEL": effort, "CL_AI_TIMEOUT": str(timeout)}
