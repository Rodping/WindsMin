#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this launcher as root, for example: sudo sh backup.sh" >&2
    exit 1
fi

# Package installation is best-effort: continue with already-installed tools
# when the machine is offline or the package repositories are unavailable.
if ! apt-get update >/dev/null 2>&1; then
    echo "Warning: apt package lists could not be updated; continuing with installed packages." >&2
fi

if ! apt-get install -y --no-install-recommends \
    python3 \
    python3-tqdm \
    util-linux \
    ntfs-3g \
    git >/dev/null 2>&1; then
    echo "Warning: package installation failed; continuing with installed packages." >&2
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# Updating is best-effort too: an offline machine can use the local copy.
if ! git -C "$SCRIPT_DIR" pull >/dev/null 2>&1; then
    echo "Warning: GitHub is unavailable; continuing with the local version." >&2
fi
exec python3 "$SCRIPT_DIR/backup_users_to_usb.py" "$@"
