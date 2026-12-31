#!/usr/bin/env bash
# Install the surfaces version `requirements.txt` names into this mind's venv.
#
# The surfaces are pinned there to a named version, so moving a mind to a newer
# one is: edit the one `hive-surfaces @ ...` line in requirements.txt, then run
# this (or a plain `pip install -r requirements.txt`). Nothing here tracks a
# branch or forces a reinstall; a changed pin is a changed version and pip
# installs it.
#
# Usage: scripts/upgrade-surfaces.sh [path-to-venv]   (default ./.venv)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${1:-$ROOT/.venv}"

# `python -m pip`, never the `pip` shim: that script carries an absolute
# shebang written when the venv was built, so a checkout that has been moved or
# renamed has a `pip` that reports "required file not found" while the
# interpreter beside it works fine.
PY="$VENV/bin/python3"
[ -x "$PY" ] || PY="$VENV/Scripts/python.exe"
if [ ! -x "$PY" ]; then
    echo "No interpreter in $VENV — build the venv first." >&2
    exit 1
fi

echo "Installing requirements.txt (the surfaces at the version it names) ..."
"$PY" -m pip install --quiet -r "$ROOT/requirements.txt"

"$PY" - <<'PYEOF'
import importlib.metadata as md
print("hive-surfaces now at version", md.version("hive-surfaces"))
PYEOF
