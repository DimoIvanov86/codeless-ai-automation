"""Resolve a spec's `account` to credentials (app/app.json names the environment variables) and build the
account line of the mint prompt."""
import itertools
import json
import os
import threading
from datetime import datetime

from ai_config import app_profile, account_credentials, spec_var_value
from journal import register_handle, registration_password

# Two phones of one run_suite share a pid, so the address also carries a per-process counter.
_REG_SEQ = itertools.count()
_REG_LOCK = threading.Lock()


def gen_reg_email():
    """A run-unique sign-up address: registration.email_template with {stamp} = time, pid and a counter (digits only,
    so redaction recognises it)."""
    with _REG_LOCK:
        n = next(_REG_SEQ) % 100
    now = datetime.now()
    stamp = now.strftime("%d%m%y%H%M%S") + f"{now.microsecond // 1000:03d}" + f"{os.getpid() % 1000:03d}{n:02d}"
    template = (app_profile().get("registration") or {}).get("email_template", "qa+{stamp}@example.com")
    return template.replace("{stamp}", stamp)


def resolve_account(spec):
    """(email, pw, mode, vars, provider) for a spec.

    `account` is {"name": "<app.json account>"}, {"mode": "register"}, {"mode": "oauth", "provider": ...} or
    {"mode": "none"}; without one the spec logs in as app.json's `default_account`."""
    acct = spec.get("account")
    # A shared flow runs as the calling test's account.
    if os.environ.get("CL_FLOW_ACCOUNT"):
        acct = json.loads(os.environ["CL_FLOW_ACCOUNT"])
    if not acct:
        default = app_profile().get("default_account")
        acct = {"name": default} if default else {"mode": "none"}
    mode = acct.get("mode", "login")
    if mode == "register":
        # One address per test run, shared with a register flow running in its own process.
        email = os.environ.get("CL_REGISTER_EMAIL") or gen_reg_email()
        os.environ["CL_REGISTER_EMAIL"] = email
        pw = registration_password()
    elif mode in ("oauth", "none"):
        email, pw = "", ""
    else:
        email, pw = account_credentials(acct["name"])
        if not (email and pw):
            names = (app_profile().get("accounts") or {}).get(acct["name"]) or {}
            raise SystemExit(f"!! account '{acct['name']}' has no credentials: set {names.get('email_env')} and "
                             f"{names.get('password_env')}, or give the spec \"account\": {{\"mode\": \"none\"}}")
    tvars = {name: spec_var_value(src) for name, src in (spec.get("vars") or {}).items()}
    if mode == "register":
        tvars["REGISTER_HANDLE"] = register_handle(email)
    return email, pw, mode, tvars, acct.get("provider", "")


def resolve_second_account(spec):
    """(email, password) of phone 2 in a two-phone spec, ('', '') otherwise."""
    second = spec.get("second_device")
    if not second:
        return "", ""
    email, pw, _, _, _ = resolve_account({"account": second.get("account")})
    return email, pw


def account_directive(email, pw, mode, provider):
    """The account line of the mint prompt."""
    if mode == "register":
        d = ("Account: This test needs a brand-new account. On a fresh install there is no "
             f"existing login. Register a new account via the in-app e-mail sign-up using email '{email}' and "
             f"password '{pw}', typed exactly as given, then complete the minimal onboarding (skip optional steps, "
             "close any offer screen) to land signed in. Do not log in with existing credentials.")
    elif mode == "oauth":
        d = (f"Account: Log in using the on-device {provider.title()} account (third-party OAuth), "
             "not an e-mail/password.")
    elif mode == "none":
        d = "Account: No login is required for this test; it runs from the signed-out app."
    else:
        d = (f"Account: When a login screen appears, log in with email '{email}' and password "
             f"'{pw}'. Use only these credentials: never register a new account and never type an e-mail or password "
             "you guessed or read off the screen. If you cannot log into this account (login rejected, or a replay "
             "left you mid-registration or on the wrong account), report the login step `fail` and stop.")
    return d


def phones_directive(spec, email2, pw2):
    """The two-phones line of the mint prompt: which tools drive which phone, and phone 2's account."""
    second = spec["second_device"]
    return (f"Two phones: this test drives two iPhones. Phone 1 ({spec.get('role', 'main')}) is driven only with the "
            f"`cl-device` tools; phone 2 ({second.get('role')}) only with the `cl-device-2` tools. Every step below is "
            "tagged with its phone: make every call of that step (get_screen, taps, typing, expect, report_step) with "
            "that phone's tools. Act on one phone per turn — the journal records calls in the order they finish, and "
            "replay runs them in that order. Call `launch` once on each phone, when its first step comes, unless that "
            "step is a flow, which launches it itself. The account line above is phone 1's. "
            f"Phone 2's account: when its login screen appears, log in with email '{email2}' and password '{pw2}', "
            "under the same rules.")
