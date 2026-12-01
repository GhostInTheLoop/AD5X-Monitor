#!/bin/bash
# Home Assistant entrypoint for the OrcaSlicer add-on.
#   1. read the add-on options and turn them into the login settings the OrcaSlicer image understands
#   2. refuse to start without a proper password (the slicer's web page must never be open to the network)
#   3. prepare the shared export folder and a handy link to it inside the slicer's home folder
#   4. hand over to the image's own start-up
# The paths can be overridden with environment variables so the script can be tested away from a container.
set -eu

OPTIONS="${HA_OPTIONS_FILE:-/data/options.json}"
SHARE="${ORCA_SHARE_DIR:-/share/orcaslicer}"
CONFIG="${ORCA_CONFIG_DIR:-/config}"
INIT="${ORCA_INIT:-/init}"

fail() {
    echo "[orcaslicer-addon] ERROR: $*" >&2
    exit 1
}

[ -r "$OPTIONS" ] || fail "cannot read the add-on options ($OPTIONS)"

# Print one string option. The JSON is parsed by python, and the value is only ever passed around as data
# (never evaluated by the shell), so a password containing quotes, spaces or $ cannot run anything.
read_option() {
    python3 - "$OPTIONS" "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as fh:
        value = json.load(fh).get(sys.argv[2], "")
except Exception:
    sys.exit(2)
sys.stdout.write(value if isinstance(value, str) else "")
PY
}

USERNAME="$(read_option username)" || fail "the add-on options are not valid JSON"
PASSWORD="$(read_option password)" || fail "the add-on options are not valid JSON"

[[ "$USERNAME" =~ ^[A-Za-z0-9_.-]{1,32}$ ]] ||
    fail "Username: use 1-32 letters, digits, '.', '_' or '-'."
if [[ -z "$PASSWORD" ]]; then
    fail "Password: set one in the add-on options (without it the slicer would be open to everyone on your network)."
elif (( ${#PASSWORD} < 8 || ${#PASSWORD} > 64 )); then
    fail "Password: it is ${#PASSWORD} characters long; use 8-64."
elif [[ ! "$PASSWORD" =~ ^[A-Za-z0-9_.@#%+=-]+$ ]]; then
    fail "Password: it contains a character that is not allowed. Use only letters, digits and . _ @ # % + = - (no spaces, quotes, ! \$ & and similar)."
fi

# These are the image's own settings for the password on its web page.
export CUSTOM_USER="$USERNAME"
export PASSWORD="$PASSWORD"

# Files the slicer saves in /share/orcaslicer must be readable by AD5X Monitor, which runs as a different user.
# Mode 1777 (like /tmp): everyone can add files, but only a file's owner can remove or rename it.
mkdir -p "$SHARE" || fail "cannot create the export folder $SHARE"
chmod 1777 "$SHARE" || fail "cannot prepare the export folder $SHARE"

# Show the export folder as "exports" in the slicer's home folder, where its file dialogs start.
if [ -d "$CONFIG" ] && { [ -L "$CONFIG/exports" ] || [ ! -e "$CONFIG/exports" ]; }; then
    ln -sfn "$SHARE" "$CONFIG/exports" || echo "[orcaslicer-addon] note: could not create the 'exports' link" >&2
fi

echo "[orcaslicer-addon] Starting OrcaSlicer. Web interface: https://<your Home Assistant address>:3001 (user '$USERNAME')."
exec "$INIT" "$@"
