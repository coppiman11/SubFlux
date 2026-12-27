#!/bin/sh
# Applies UMASK, then drops from root to PUID:PGID (Unraid nobody:users by
# default) so every file SubFlux creates stays editable over SMB (SPEC §15).
set -e
PUID="${PUID:-99}"
PGID="${PGID:-100}"
umask "${UMASK:-0000}"

# Security audit 2026-12-27: never run SubFlux itself as root.
case "$PUID:$PGID" in
    0:*|*:0)
        echo "SubFlux won't run as root: PUID and PGID must not be 0 (got PUID=$PUID, PGID=$PGID). On Unraid use 99 and 100." >&2
        exit 1 ;;
esac

# Docker creates a missing appdata folder as root. Hand SubFlux's own folders
# to PUID:PGID (top level only, never recursive, never media folders).
CONFIG_DIR="${CONFIG_DIR:-/config}"
if [ "$(id -u)" = "0" ]; then
    for d in "$CONFIG_DIR" "$CONFIG_DIR/logs" "$CONFIG_DIR/work"; do
        mkdir -p "$d"
        chown "$PUID:$PGID" "$d"
        chmod "$(printf '%o' $((0777 & ~0${UMASK:-0000})))" "$d"
    done
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- "$@"
fi
exec "$@"
