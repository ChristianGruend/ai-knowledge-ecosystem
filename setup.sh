#!/bin/bash
# setup.sh — Einmalig auf jedem System ausführen
# Erstellt Symlink: ~/.claude/CLAUDE.md → <repo>/memory/CLAUDE.md

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
CLAUDE_DIR="$HOME/.claude"
TARGET="$REPO_DIR/memory/CLAUDE.md"
LINK="$CLAUDE_DIR/CLAUDE.md"

fail() { echo "FEHLER: $*" >&2; exit 1; }

[ -f "$TARGET" ] || fail "$TARGET fehlt."

mkdir -p "$CLAUDE_DIR"

if [ -L "$LINK" ]; then
    if [ "$LINK" -ef "$TARGET" ]; then
        echo "Symlink existiert bereits: $LINK → $TARGET"
        exit 0
    fi
    fail "$LINK zeigt auf $(readlink "$LINK") statt auf $TARGET.
Nichts geändert. Zum Umstellen: rm '$LINK' und setup.sh erneut starten."
elif [ -f "$LINK" ]; then
    BACKUP="${LINK}.bak.$(date +%Y%m%d-%H%M%S)"
    [ ! -e "$BACKUP" ] || fail "$BACKUP existiert bereits."
    echo "WARNUNG: $LINK ist eine normale Datei (kein Symlink)."
    mv "$LINK" "$BACKUP"
    echo "Backup: $BACKUP"
elif [ -e "$LINK" ]; then
    fail "$LINK ist weder Datei noch Symlink."
fi

ln -s "$TARGET" "$LINK"
echo "Symlink erstellt: $LINK → $TARGET"
