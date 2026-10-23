#!/bin/bash
# Installs the Python packages of the codeless framework from requirements.txt.
# Uses `python3 -m pip`, never a bare `pip3`: the two can be different interpreters.
set -e
PY="${PYTHON:-python3}"

# The mcp package needs Python 3.10+; on an older interpreter pip fails with a confusing usage error.
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "!! $PY is Python $("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])') —" \
       "the codeless framework needs 3.10+ (the mcp package requires it)." >&2
  echo "   fix: install a newer python3 (e.g. brew install python@3.13), put it first in PATH," >&2
  echo "        confirm with 'python3 -V', then re-run this." >&2
  exit 1
fi

# --break-system-packages is required on an externally managed (PEP 668) install and unknown to pip < 23.
FLAG=""
if "$PY" -m pip install --help 2>/dev/null | grep -q -- "--break-system-packages"; then
  FLAG="--break-system-packages"
fi
"$PY" -m pip install $FLAG -r "$(dirname "$0")/requirements.txt"
