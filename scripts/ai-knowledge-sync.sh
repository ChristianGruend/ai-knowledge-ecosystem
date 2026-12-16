#!/bin/bash
# ai-knowledge-sync.sh – Memories aus Claude Code und Hermes ins private Repo spiegeln,
# Hermes-Profile angleichen, alles prüfen, committen und pushen.
#
#   ai-knowledge-sync.sh              voller Lauf (Timer + Path-Unit)
#   ai-knowledge-sync.sh --dry-run    nur anzeigen: kein Pull, kein Schreiben in Hermes, kein Commit/Push
#   ai-knowledge-sync.sh --debounce N vor dem Lauf N Sekunden warten (Path-Unit: Schreibserien bündeln)
set -euo pipefail

REPO_DIR="${AI_KNOWLEDGE_DATA_DIR:-$HOME/Projekte/ai-knowledge-data}"
LOG_FILE="$HOME/.local/share/ai-knowledge-sync.log"
STATE_DIR="${AI_KNOWLEDGE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/ai-knowledge-sync}"
CC_PROJECTS_DIR="$HOME/.claude/projects"
# Spiegel sind pro Rechner getrennt: jeder Rechner schreibt und löscht nur unter <spiegel>/<host>/
HOST="${AI_KNOWLEDGE_HOST:-$(hostname -s | tr '[:upper:]' '[:lower:]')}"
CC_MIRROR_ROOT="$REPO_DIR/claude-memories"
MIRROR_DIR="$CC_MIRROR_ROOT/$HOST"
HELPER="$REPO_DIR/scripts/hermes_memory.py"
PY="${AI_KNOWLEDGE_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
[ -x "$PY" ] || PY=python3

DRY_RUN=0
DEBOUNCE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --debounce) DEBOUNCE="$2"; shift ;;
        *) echo "Unbekannte Option: $1" >&2; exit 2 ;;
    esac
    shift
done

mkdir -p "$STATE_DIR" "$(dirname "$LOG_FILE")"
if [ "$DRY_RUN" = 1 ]; then
    log() { echo "$*"; }
else
    log() { echo "$*" >> "$LOG_FILE"; }
fi

# Ohne git/rsync kann der Lauf nichts Sinnvolles tun
for tool in git rsync; do
    command -v "$tool" >/dev/null 2>&1 || { log "FEHLER: $tool nicht gefunden – Abbruch."; exit 1; }
done

# Status für den Hermes-Dashboard-Tab „Memory“: result = ok | error
write_status() {
    [ "$DRY_RUN" = 1 ] && return 0
    local head ahead
    head="$(git -C "$REPO_DIR" log -1 --format='%h %cs %s' 2>/dev/null || true)"
    ahead="$(git -C "$REPO_DIR" rev-list --count origin/main..HEAD 2>/dev/null || echo '?')"
    "$PY" - "$STATE_DIR/status.json" "$1" "$2" "$head" "$ahead" <<'EOF'
import datetime, json, os, sys, tempfile
path, result, message, head, ahead = sys.argv[1:]
data = {"result": result, "message": message, "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "last_commit": head, "unpushed_commits": ahead}
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
os.replace(tmp, path)
EOF
}

# STATUS_SET=1: der Lauf hat seinen Fehlerstatus schon selbst geschrieben, der Trap überschreibt ihn nicht
STATUS_SET=0
trap 'rc=$?; if [ $rc -ne 0 ]; then log "ERROR: Abbruch mit Code $rc"; [ "$STATUS_SET" = 1 ] || write_status error "Abbruch mit Code $rc – siehe $LOG_FILE"; fi' EXIT

[ "$DEBOUNCE" -gt 0 ] && sleep "$DEBOUNCE"

# Nur ein Lauf gleichzeitig (Timer und Path-Unit können sich überschneiden)
exec 9>"$STATE_DIR/run.lock"
flock -w 300 9 || { log "WARN: Anderer Sync-Lauf hält den Lock (Timeout 300 s) – übersprungen."; exit 0; }

# Log auf die letzten 2000 Zeilen begrenzen (erst mit Lock, sonst kürzen sich zwei Läufe gegenseitig)
if [ -f "$LOG_FILE" ] && [ "$(wc -l < "$LOG_FILE")" -gt 2000 ]; then
    tail -n 2000 "$LOG_FILE" > "$LOG_FILE.tmp" && mv "$LOG_FILE.tmp" "$LOG_FILE"
fi

log "=== $(date '+%Y-%m-%d %H:%M:%S')$([ "$DRY_RUN" = 1 ] && echo ' (dry-run)') ==="
cd "$REPO_DIR"

# Hängender Rebase/Merge eines abgebrochenen Laufs: erst aufräumen (sonst steht HEAD detached)
GIT_DIR_ABS="$(git rev-parse --absolute-git-dir)"
if [ -d "$GIT_DIR_ABS/rebase-merge" ] || [ -d "$GIT_DIR_ABS/rebase-apply" ]; then
    if [ "$DRY_RUN" = 1 ]; then
        log "würde hängenden Rebase abbrechen."
    elif git rebase --abort >> "$LOG_FILE" 2>&1; then
        log "WARN: Hängender Rebase gefunden – git rebase --abort ausgeführt."
    else
        log "WARN: Hängender Rebase gefunden, git rebase --abort fehlgeschlagen."
    fi
fi

# Nur auf main synchronisieren – auf Feature-Branches nichts spiegeln, committen oder pushen
BRANCH="$(git symbolic-ref --short -q HEAD || true)"
if [ "$BRANCH" != "main" ]; then
    log "WARN: Aktueller Branch ist '${BRANCH:-detached HEAD}', nicht main – übersprungen."
    exit 0
fi

# --- 1. Pull (rebase + autostash: keine Merge-Commits, lokale Edits in memory/ überleben) ---
# Schlägt der Pull fehl (kein Netz, Konflikt), läuft der Sync lokal weiter; der nächste Lauf holt es nach.
PULL_FAILED=0
if [ "$DRY_RUN" = 0 ]; then
    if ! git pull --quiet --rebase --autostash origin main >> "$LOG_FILE" 2>&1; then
        log "WARN: git pull fehlgeschlagen – mache lokal weiter, nächster Lauf versucht es erneut."
        git rebase --abort 2>/dev/null || true
        PULL_FAILED=1
    fi
fi

# --- 2. Claude-Code-Memories spiegeln ---
# ~/.claude/projects/<projekt>/memory/ -> claude-memories/<host>/<projekt>/ (führender Bindestrich weg, klein).
# Leere memory/-Ordner und Background-Job-Verzeichnisse werden übersprungen,
# Spiegel von Projekten ohne Memory werden entfernt – nur im eigenen Host-Ordner.
if [ -d "$CC_PROJECTS_DIR" ]; then
    declare -A active=()
    shopt -s nullglob
    for src in "$CC_PROJECTS_DIR"/*/memory; do
        proj="$(basename "$(dirname "$src")")"
        case "$proj" in *-claude-jobs-*) continue ;; esac
        mds=("$src"/*.md)
        [ ${#mds[@]} -eq 0 ] && continue
        name="$(echo "${proj#-}" | tr '[:upper:]' '[:lower:]')"
        active[$name]=1
        if [ "$DRY_RUN" = 1 ]; then
            log "würde spiegeln: $src -> claude-memories/$HOST/$name/"
        else
            mkdir -p "$MIRROR_DIR/$name"
            rsync -a --delete --include='*/' --include='*.md' --exclude='*' \
                  "$src/" "$MIRROR_DIR/$name/" >> "$LOG_FILE" 2>&1
        fi
    done
    for dir in "$MIRROR_DIR"/*/; do
        name="$(basename "$dir")"
        [ -n "${active[$name]:-}" ] && continue
        if [ "$DRY_RUN" = 1 ]; then
            log "würde entfernen: claude-memories/$HOST/$name/"
        else
            rm -rf "$dir"
            log "Entfernt (keine Quelle mehr): claude-memories/$HOST/$name/"
        fi
    done
    # Altes flaches Layout (claude-memories/home-*/): nur Ordner entfernen, die dieser Rechner
    # inzwischen selbst unter <host>/ führt – fremde Altbestände bleiben unangetastet.
    for dir in "$CC_MIRROR_ROOT"/home-*/; do
        name="$(basename "$dir")"
        [ -n "${active[$name]:-}" ] || continue
        if [ "$DRY_RUN" = 1 ]; then
            log "würde Altlayout entfernen: claude-memories/$name/"
        else
            rm -rf "$dir"
            log "Altlayout entfernt: claude-memories/$name/ (liegt jetzt unter $HOST/)"
        fi
    done
    shopt -u nullglob
    log "Claude-Memories ($HOST): ${#active[@]} Projekte."
fi

# --- 3. Hermes: USER.md vom Default in die Profile verteilen, dann alle Profile spiegeln ---
if [ "$DRY_RUN" = 1 ]; then
    "$PY" "$HELPER" --repo "$REPO_DIR" propagate-user --dry-run
else
    "$PY" "$HELPER" --repo "$REPO_DIR" propagate-user >> "$LOG_FILE" 2>&1
    "$PY" "$HELPER" --repo "$REPO_DIR" mirror --host "$HOST" >> "$LOG_FILE" 2>&1
fi

# --- 3b. Prompts neu erzeugen (schreibt nur bei geändertem Inhalt; Fehler brechen den Sync nicht ab) ---
if [ "$DRY_RUN" = 0 ] && [ -f scripts/pipeline.py ] && [ -f config.json ]; then
    PYTHONDONTWRITEBYTECODE=1 "$PY" -m scripts.pipeline --prompts-only >> "$LOG_FILE" 2>&1 \
        || log "WARN: Prompts nicht neu erzeugt – siehe Log."
fi

# Nur Ordner mit Dateien an git übergeben: ein leerer Ordner (z. B. inbox/) bricht "git commit" ab (frische Kopie: Spiegel existieren evtl. noch nicht)
SYNC_PATHS=()
for d in memory claude-memories hermes-memories inbox; do [ -n "$(git ls-files -co --exclude-standard -- "$d")" ] && SYNC_PATHS+=("$d/"); done
# prompts/ nur, wo sie versioniert werden (im öffentlichen Template sind sie ignoriert)
if [ -d prompts ] && ! git check-ignore -q prompts/claude_project.md; then SYNC_PATHS+=("prompts/"); fi
if [ ${#SYNC_PATHS[@]} -eq 0 ]; then
    log "WARN: Keine Sync-Pfade vorhanden – nichts zu tun."
    exit 0
fi

# --- 4. Prüfen (Ergebnis erscheint im Dashboard-Tab „Memory“) ---
if [ "$DRY_RUN" = 1 ]; then
    "$PY" "$HELPER" --repo "$REPO_DIR" lint --out "$STATE_DIR/lint.dry-run.json" \
        || log "WARN: Lint fehlgeschlagen (Exit $?) – ignoriert."
    git status --short -- "${SYNC_PATHS[@]}"
    exit 0
fi
# Lint darf den Lauf nie abbrechen: Fehler/Traceback wird nur Warnung
"$PY" "$HELPER" --repo "$REPO_DIR" lint --quiet --out "$STATE_DIR/lint.json" >> "$LOG_FILE" 2>&1 \
    || log "WARN: Lint fehlgeschlagen (Exit $?) – siehe Log, Lauf geht weiter."

# --- 5. Commit + Push ---
# Konfliktschutz: ungelöste Merge-Einträge oder Konfliktmarker nie committen/pushen
conflicts="$(git diff --name-only --diff-filter=U || true)"
markers="$(grep -rIl -e '^<<<<<<< ' -- "${SYNC_PATHS[@]}" 2>/dev/null || true)"
if [ -n "$conflicts" ] || [ -n "$markers" ]; then
    log "FEHLER: Merge-Konflikt in Sync-Daten – kein Commit/Push. Betroffen: $(printf '%s %s' "$conflicts" "$markers" | tr '\n' ' ')"
    write_status error "Merge-Konflikt in Sync-Daten – manuell lösen"
    STATUS_SET=1
    exit 1
fi

# Nur die Sync-Pfade committen; von Hand gestagte fremde Dateien bleiben außen vor
if [ -n "$(git status --porcelain -- "${SYNC_PATHS[@]}")" ]; then
    git add -A -- "${SYNC_PATHS[@]}"
    areas="$(git diff --cached --name-only -- "${SYNC_PATHS[@]}" | cut -d/ -f1 | sort -u | paste -sd, -)"
    git commit --quiet -m "memory: auto-sync $(date '+%Y-%m-%d %H:%M') ($areas)" \
        -- "${SYNC_PATHS[@]}" >> "$LOG_FILE" 2>&1
    log "Committet: $areas"
fi
if [ "$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)" -gt 0 ]; then
    # Offline ist nicht fatal: der Commit bleibt lokal und geht beim nächsten Lauf mit
    if git push --quiet origin HEAD:main >> "$LOG_FILE" 2>&1; then
        log "Gepusht."
        write_status ok "Gepusht"
    else
        log "WARN: git push fehlgeschlagen – nächster Lauf versucht es erneut."
        write_status error "Push fehlgeschlagen, Commit liegt lokal"
    fi
else
    log "Keine Änderungen."
    if [ "$PULL_FAILED" = 1 ]; then
        write_status error "Pull fehlgeschlagen, keine eigenen Änderungen"
    else
        write_status ok "Keine Änderungen"
    fi
fi
echo "" >> "$LOG_FILE"
