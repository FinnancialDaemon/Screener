#!/usr/bin/env bash
# Screener setup: creates the data home and its secrets folder (mode 700) and PRINTS the commands for everything that is a
# secret or a decision of yours. Mechanism here, politics yours: it never writes a secret (no DSN, no token, no password),
# never sets a setting, a profile or a schedule, and never starts anything. Re-runnable.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: ./setup.sh [--home DIR] [--instance NAME] [--port N] [--dry-run] [-h]

  --home DIR        data home (default: SCREENER_HOME, else $FINDAEMON_HOME/screener, else ~/.screener)
  --instance NAME   instance name (default: the program's own)
  --port N          API port (default 8705; 8805 for an instance named live)
  --dry-run         say what would be created, create nothing
  -h, --help        this text

Creates: <home>/ (mode 750) and <home>/secrets/ (mode 700). Prints: the commands for the PostgreSQL connection string, the tokens,
the settings, the profile and the timers. Writes no file with a secret in it.
USAGE
}

die() { echo "error: $*" >&2; exit 2; }
HOME_ARG=""; INSTANCE_ARG=""; PORT_ARG=""; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --home) [ $# -ge 2 ] || die "--home needs a directory"; HOME_ARG="$2"; shift ;;
    --instance) [ $# -ge 2 ] || die "--instance needs a name"; INSTANCE_ARG="$2"; shift ;;
    --port) [ $# -ge 2 ] || die "--port needs a number"; PORT_ARG="$2"; shift ;;
    --dry-run) DRY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SC_BIN="$ROOT/.venv/bin/screener"
if [ "$DRY" -eq 0 ] && [ ! -x "$SC_BIN" ]; then
  echo "error: $SC_BIN not found; run ./install.sh first" >&2
  exit 1
fi

INSTANCE_RE='^[a-z][a-z0-9_-]{0,19}$'
if [ -n "$INSTANCE_ARG" ] && ! [[ "$INSTANCE_ARG" =~ $INSTANCE_RE ]]; then die "--instance '$INSTANCE_ARG' is not valid (a lowercase letter, then letters, digits, - or _; at most 20)"; fi
if [ -n "$PORT_ARG" ] && { ! [[ "$PORT_ARG" =~ ^[0-9]+$ ]] || [ "${#PORT_ARG}" -gt 5 ] || [ "$PORT_ARG" -gt 65535 ]; }; then die "--port must be a number from 0 to 65535"; fi

# the home, resolved the way the program does
if [ -n "$HOME_ARG" ]; then H="$HOME_ARG"
elif [ -n "${SCREENER_HOME:-}" ]; then H="$SCREENER_HOME"
elif [ -n "${FINDAEMON_HOME:-}" ]; then H="$FINDAEMON_HOME/screener"
else H="$HOME/.screener"; fi
case "$H" in "~"*) H="$HOME${H#\~}" ;; esac
case "$H" in /*) ;; *) H="$PWD/$H" ;; esac
SEC="$H/secrets"

G=()   # global CLI options, placed before the command
[ -n "$HOME_ARG" ] && G+=(--home "$HOME_ARG")
[ -n "$INSTANCE_ARG" ] && G+=(--instance "$INSTANCE_ARG")
[ -n "$PORT_ARG" ] && G+=(--port "$PORT_ARG")
CMD="$SC_BIN"; [ ${#G[@]} -gt 0 ] && CMD="$SC_BIN ${G[*]}"

if [ "$DRY" -eq 1 ]; then
  echo "dry run: would create $H (mode 750) and $SEC (mode 700); nothing else is written"
else
  ( umask 027; mkdir -p "$H" ); chmod 750 "$H"
  ( umask 077; mkdir -p "$SEC" ); chmod 700 "$SEC"
  echo "home:    $H (mode 750)"
  echo "secrets: $SEC (mode 700), empty: this script writes no secret"
fi

cat <<EOT

Next commands (you run them; each is yours to decide and none was run here):
  1. PostgreSQL role and database 'screener' (created by the InfraSetup server profile, or by a DBA with scripts/create_pg_role.sql):
       sudo -u postgres psql -X -d postgres -v role=screener -v dbname=screener -v set_password=1 -f scripts/create_pg_role.sql
     Then put the connection string, one line, in $SEC/pg.dsn with mode 600 (InfraSetup's deploy/mkdsn.py does this from a hidden prompt).
     The program refuses a DSN file that is not mode 600 and never prints it.
  2. Token files in $SEC (each mode 600; the CLIs write them with --file and never show them):
       datafeeder.token       made at DataFeeder:   datafeeder tokens create screener --ttl 30d --file $SEC/datafeeder.token
       newsfeeder.token       optional (Standard profile): newsfeeder tokens create screener --ttl 30d --file $SEC/newsfeeder.token
       eventhub-publish.token made at EventHub after its four kinds are registered: eventhub tokens create screener-publish --ttl 30d --scopes publish --source screener --file $SEC/eventhub-publish.token
     Tokens for the Desk and Registrar-Hub (read) are made here:  $CMD tokens create NAME --ttl 30d --scopes read --file PATH
  3. Settings (no defaults: jobs refuse with exit 4 until set):  $CMD config set KEY VALUE   (see: $CMD config show)
  4. The screening profile (the owner's; an example is printed, never applied):  $CMD profile example
       validate: $CMD profile validate FILE      store: $CMD profile set FILE      activate: $CMD profile use REF
  5. The daemon:  $CMD serve  (foreground) or  $CMD start
  6. Timers for run, grade and drop: deploy/systemd has templates with NO schedule; the install adds a timer only for a calendar you give.
  Check:  $CMD status    (read-only; `screener doctor` once the Screener has it)
EOT
