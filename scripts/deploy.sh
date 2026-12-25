#!/bin/sh
set -eu

for _p in /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin; do
  case ":${PATH:-}:" in
    *":$_p:"*) ;;
    *) PATH="${PATH:+$PATH:}$_p" ;;
  esac
done
export PATH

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

# Select the runtime beside this script even when invoked from another checkout.
exec "$PYTHON_BIN" -B -c 'import sys; sys.path[0] = sys.argv.pop(1); from hub.deploy import main; sys.exit(main())' "$APP_ROOT" "$@"
