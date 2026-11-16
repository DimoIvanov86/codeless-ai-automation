#!/bin/sh
# The unit tests: no phone, no server, no model. The one list the pre-commit hook and the review skill run, so a
# new test file is added here only. POSIX sh.
#   sh hooks/unit_tests.sh
cd "$(dirname "$0")/.." || exit 1
# A unit test must never reach a phone: a real server may be up on this machine while the tests run. Nothing
# listens on this port, so a call that was not faked fails at once.
CL_SERVER_URL=http://127.0.0.1:9
export CL_SERVER_URL
for test in \
    base/test_journal.py \
    base/test_replay_registry.py \
    base/test_replay_main.py \
    base/test_run_ai.py \
    base/test_run_suite.py \
    android/test_android_device.py \
    ios/test_ios_touch.py \
    hooks/test_lint_gate.py
do
    python3 "$test" || { echo "unit tests FAILED — run python3 $test"; exit 1; }
done
