#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
APP_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PYTHON_BIN=""
if [ -x /usr/bin/python3 ]; then
  PYTHON_BIN=/usr/bin/python3
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN=$(command -v python3)
else
  printf 'Error: python3 not found; please install Python 3.10+ on the target host.\n' >&2
  exit 127
fi

PYTHONPATH="${APP_ROOT}${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH
exec "$PYTHON_BIN" -m hub.deploy "$@"
