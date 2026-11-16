# Rules and their reasons

<!-- Written by rules.py from rules.json; edit rules.json instead. -->

CLAUDE.md states the rules; this page explains them.

<a id="name-the-attribute"></a>

## Name the attribute in an assertion

MUST: Name the element and the attribute in an assertion: `label` for visible text, `value` for field contents and counts, `selected` for on/off.

Most static text carries its words in `label` and has an empty `value`, so `expect(el, value="...")` on a text element compares against '' and never passes. At mint it can hide behind a passing sibling check on the same step, and then it fails every replay, because replay judges each action on its own. `expect` refuses the mix-up, but naming the attribute in the spec saves the round trip. `get_screen` prints both attributes. A switch may carry its state in `value` ("1"/"0"); the tools read the right one.

<a id="android-attribute-sources"></a>

## Where attributes come from (Android)

MUST: `label` is the visible text (else the content-description) and `value` only what a field holds.

The Android backend fills the iOS attribute names from different sources: `label` is the view's text, else its content-description (often generic); `value` is an EditText's text (empty while it shows its hint) or a SeekBar's position; `selected` is `checked` for switches and checkboxes. So `expect('title', value='Settings')` compares against '' and never passes; the tool refuses it.

<a id="field-by-placeholder"></a>

## Name fields by placeholder and type

MUST: Name a text field by its placeholder (hint) plus its type, or by its own container, not by an id several fields share.

A reusable input component often gives every field the same id, and a password field may have no id at all, so an id-based step can type the password into the e-mail field. `type_text(query='Password', type='secureTextField')` resolves the same field on every screen; `type_text(query='<shared id>', container='<the field's container>')` does the same by structure.

<a id="disambiguate-repeated-ids"></a>

## Pick one of several matches (Android)

MUST: When an id or text matches several visible elements, say which one with `index`, `contains` or `container`.

List rows, cards and repeated buttons share ids. The first match today is not the first match next run, so an ambiguous tap, capture or state check is refused and the matches are listed. A presence check is exempt, since any copy proves it.

<a id="no-toast-pass"></a>

## No toast as a pass condition

MUST: Never make a toast or banner the pass condition of a step; assert the lasting result of the action.

A toast lives about two seconds and the check runs after the tap round trip, so it fails on a slow phone even when the action worked. Assert what the action left behind: the sheet that closed (`should_exist: false`), the row that appeared, the count that moved.

<a id="preconditions-in-spec"></a>

## Preconditions go in the spec

MUST: Every precondition belongs in the spec, asserted at the earliest step that can see it.

If the setup a test needs (an account with followers, an empty list) is only in the ticket, a broken precondition shows up steps later as an unrelated-looking failure. Write it into the spec and let the step that can observe it fail with a message that names the data problem.

<a id="conditional-precondition-optional"></a>

## Sometimes-needed steps are optional

MUST: A step that is only sometimes needed must be an optional step or `ensure_selected`, never a bare tap.

`optional` is set at mint from app/popups.py; the agent does not declare it. An "ensure state X" step otherwise records either an assertion or an unconditional tap, and the journal is wrong for one of the two start states. Add the popup to app/popups.py, use `ensure_selected` for a toggle, or split the spec so each step is unconditional.

<a id="read-the-journal"></a>

## Read the journal after a mint

MUST: After every mint, read the journal's actions, not just the number of passing checks.

A step passes if any of its checks passed, so a dead check can hide behind a working one. Look for checks that compare a value with itself, literals used as locators, unsubstituted placeholders and repeated blind taps. `python3 base/verify_journals.py` finds the mechanical ones.

<a id="tool-change-replays-all-journals"></a>

## Changing a tool means replaying its journals

MUST: Before changing what a journaled tool or a server route does, replay every journal that uses it.

A journal records the tool call, not its effect, so changing the tool changes every journal that calls it. Find them (`grep -rl '"tool": "back"' journals`), replay all of them with `qa.py execute-test <name> --replay replay` on each platform and phone the suite runs on, and re-mint the ones that break.

<a id="spec-edit-invalidates-journal"></a>

## Batch spec edits

SHOULD: An edit to a spec's definition throws away its journal, so batch spec edits; notes are free.

`spec_sha` hashes every key of the spec except `_` notes. A changed step, account or flag means the next run mints again instead of replaying; a `_note` edit does not. Make all the edits a spec needs at once, then mint once.

<a id="mint-with-escalation"></a>

## Mint with escalation on

SHOULD: Mint with escalation on (`CL_ESCALATE=1`, the default).

A journal that will be promoted should come from a run that could escalate on a hard step; otherwise the promoted route is just the cheapest one that happened to pass. Turn escalation off only for quick triage.

<a id="no-run-varying-literals"></a>

## No run-varying literals

WON'T: Never assert a literal that varies between runs.

A title, username, count, timestamp or list position is different next run, so the check passes at mint and fails every replay. Assert the element and a stable attribute, capture the value into a `{{VAR}}` first, or, for a configured value, name it in the spec's `vars` (it is journaled as `{{NAME}}`).

<a id="no-credential-placeholders"></a>

## No credentials in specs

WON'T: Never put a credential, or a placeholder for one, in a spec action, except the account's own `{{ACCOUNT_EMAIL}}` / `{{ACCOUNT_PASS}}`.

Placeholders are filled in at replay; at mint the agent reads the spec literally and would type an unknown placeholder as text. Credentials reach the agent through the ACCOUNT line of the prompt (`accounts.account_directive`), the journal redacts them, and replay fills them back. `{{ACCOUNT_EMAIL}}` and `{{ACCOUNT_PASS}}` work because the prompt builder fills them in.

<a id="never-hand-edit-a-journal"></a>

## Don't edit journals by hand

WON'T: Never edit a journal by hand; mint it again.

A journal is the record of what a real run did. A hand edit describes a run that never happened, and self-heal then fights it: a healed route that checks less than the edited journal is refused, which shows up as a confusing refusal rather than a clear failure.

<a id="never-promote-self-heal-same-run"></a>

## Healed routes are candidates

WON'T: Never promote a healed route on the run that produced it; it is a candidate until a clean replay proves it.

A heal records whatever the rescue did, flakes included. The merged route waits in `.candidates/` (not committed) and becomes the journal only after a clean replay; a transient divergence keeps it for another proving run, but the third in a row rejects it, as a drift does at once, and marks the test for a re-mint. Never commit `.candidates/` or copy a candidate over a journal by hand.

<a id="journal-header-is-flow-identity"></a>

## No environment in journal headers

WON'T: Never put environment or device details in a journal header.

No device id, app version or timestamp. Journals are committed and replayed across phones and builds, so such a field would change the file on every run and hide the diff that matters, a change of route. That information belongs in the session record.

<a id="stop-the-server"></a>

## Stop the servers when done

MUST: Stop the device servers and terminate the app when you finish: `python3 qa.py down` per platform, or `bash base/native_teardown.sh` for everything.

An idle iOS server still uses device storage, and an app left on a media screen uses much more. `qa.py execute-*` cleans up after itself; the risk is a server you started by hand (`ios/ios_up.sh`, `android/android_up.sh`) or `CL_KEEP_SERVERS=1`. Terminate the app as well (`POST /terminate` while the server is up). The server's idle watchdog is a backstop, not a substitute.

<a id="verify-before-changing"></a>

## Check before changing

MUST: Don't guess: check the facts before changing code or a spec.

When a change depends on something uncertain (an element id, a label, how the server behaves, how a function is called), check it first: read it off the screen, read the source, grep, or run one cheap probe. One diagnostic beats several speculative edits, especially when each try costs a device run or a paid mint.

<a id="credentials-from-env"></a>

## Credentials from the environment only

MUST: Credentials come from environment variables only; never hardcode, print or commit them.

app/app.json names the variables that hold each account's e-mail and password (`CL_ACCOUNT_<NAME>_EMAIL` / `..._PASSWORD`). The journal writer replaces those values with placeholders, and `journal_is_clean` refuses to promote a journal that still contains one.
