#!/usr/bin/env bash
# Screener installer: builds .venv from the pinned lock file and installs the package into it.
# Idempotent (safe to re-run). Never uses the system pip, never uses sudo, never touches the data home.
#   ./install.sh [--with-tests] [--python PATH] [--dry-run] [-h]
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: ./install.sh [--with-tests] [--python PATH] [--dry-run] [-h]

  --with-tests   also install the [test] extra (pytest, pinned)
  --python PATH  use this Python 3.12 interpreter instead of searching for python3.12
  --dry-run      print the steps without changing anything
  -h, --help     this text

The Screener is PostgreSQL-only: its driver (psycopg 3) is a core dependency, so there is no --no-postgres switch.
Next step after installing: ./setup.sh
USAGE
}

TESTS=0; DRY=0; PY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --with-tests) TESTS=1 ;;
    --dry-run) DRY=1 ;;
    --python)
      [ $# -ge 2 ] || { echo "error: --python needs a path" >&2; exit 2; }
      PY="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
VENV="$ROOT/.venv"
did=(); left=()

if [ -z "$PY" ]; then PY="$(command -v python3.12 || true)"; fi
if [ -z "$PY" ] || ! [ -x "$PY" ]; then
  cat >&2 <<'MSG'
error: Python 3.12 was not found.
  macOS:          brew install python@3.12
  Debian/Ubuntu:  sudo apt install python3.12 python3.12-venv   (run it yourself; this script never uses sudo)
Then re-run ./install.sh (or give the interpreter with --python PATH).
MSG
  exit 1
fi
VER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
if [ "$VER" != "3.12" ]; then
  echo "error: $PY is Python ${VER:-unknown}; Python 3.12 is required (see --python PATH)" >&2
  exit 1
fi

run() {  # print the step; execute it unless --dry-run
  echo "+ $*"
  if [ "$DRY" -eq 0 ]; then "$@"; fi
}

[ "$DRY" -eq 1 ] && echo "dry run: nothing will be changed"
echo "python: $PY ($VER)"

if [ -x "$VENV/bin/python" ]; then
  echo ".venv exists: kept"; left+=(".venv (already present)")
else
  run "$PY" -m venv "$VENV"; did+=("created .venv")
fi
VPIP=("$VENV/bin/python" -m pip)
[ -f requirements.lock ] || { echo "error: requirements.lock not found in $ROOT" >&2; exit 1; }

run "${VPIP[@]}" install --disable-pip-version-check -q -r requirements.lock; did+=("installed requirements.lock")
target="."
if [ "$TESTS" -eq 1 ]; then target=".[test]"; else left+=("test extra (use --with-tests)"); fi
run "${VPIP[@]}" install --disable-pip-version-check -q -e "$target"; did+=("installed the screener package (editable, $target)")
run "${VPIP[@]}" check; did+=("pip check")

echo
if [ "$DRY" -eq 1 ]; then echo "Done (dry run)."; else echo "Done."; fi
if [ "$DRY" -eq 1 ]; then echo "Would do: ${did[*]}"; else
  echo "Did:"; for d in "${did[@]}"; do echo "  - $d"; done
fi
echo "Left alone:"; for l in "${left[@]:-}"; do [ -n "$l" ] && echo "  - $l"; done
echo "  - system Python, your data home (no ~/.screener created), nothing configured, enabled or started"
echo
echo "Next step: ./setup.sh"
