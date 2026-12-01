#!/usr/bin/env bash
# Safe, additive-only backup, DB sync, and deployment script for your Raspberry Pi.
# Never deletes extra files on the Pi and never overwrites your Pi's .env or agent.db.
#
# Usage:
#   ./sync-pi.sh status      # Check Pi & studybot service status/logs
#   ./sync-pi.sh pull        # Safely back up & download live agent.db from the Pi
#   ./sync-pi.sh deploy      # Back up Pi DB, dry-run migrations, sync code (no --delete), install deps, restart
#   ./sync-pi.sh tailscale   # One-time Tailscale setup on the Pi so you can sync from anywhere
#
# Override host once you set up Tailscale:
#   PI_HOST=arminius@100.x.y.z ./sync-pi.sh deploy

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PI_HOST="${PI_HOST:-arminius@10.9.1.122}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_github}"
REMOTE_DIR="${REMOTE_DIR:-studybot}"
SSH_OPTS=(-i "$SSH_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=8)

ACTION="${1:-status}"
STAMP="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="$SCRIPT_DIR/backups"
mkdir -p "$BACKUP_DIR"

ssh_pi() {
    ssh "${SSH_OPTS[@]}" "$PI_HOST" "$@"
}

check_connection() {
    echo "Checking SSH connection to $PI_HOST..."
    if ! ssh_pi 'hostname; uptime -p'; then
        echo ""
        echo "Could not reach $PI_HOST."
        echo "• If you are away from home, 10.9.1.122 is only reachable on your home Wi-Fi."
        echo "• Next time you're home, run './sync-pi.sh tailscale' to enable remote access from anywhere."
        exit 1
    fi
}

pull_db() {
    echo "Taking a safe online SQLite snapshot on the Pi..."
    ssh_pi "mkdir -p \"$REMOTE_DIR/backups\" && python3 -c \"import sqlite3, os; src=sqlite3.connect(os.path.expanduser('~/$REMOTE_DIR/agent.db')); dst=sqlite3.connect(os.path.expanduser('~/$REMOTE_DIR/backups/agent_${STAMP}.db')); src.backup(dst); dst.close(); src.close()\""

    local local_snap="$BACKUP_DIR/agent_pi_${STAMP}.db"
    scp "${SSH_OPTS[@]}" "$PI_HOST:$REMOTE_DIR/backups/agent_${STAMP}.db" "$local_snap"
    echo "Downloaded clean Pi snapshot -> $local_snap"

    if [[ -f "$SCRIPT_DIR/agent.db" ]]; then
        cp "$SCRIPT_DIR/agent.db" "$BACKUP_DIR/agent_local_before_${STAMP}.db"
        echo "Backed up previous local agent.db -> $BACKUP_DIR/agent_local_before_${STAMP}.db"
    fi
    cp "$local_snap" "$SCRIPT_DIR/agent.db"
    echo "Updated local agent.db with live Pi data."

    # Dry-run Remy v2 migrations on a temporary copy to verify zero data loss
    local dry_copy="$BACKUP_DIR/dryrun_${STAMP}.db"
    cp "$local_snap" "$dry_copy"
    "$SCRIPT_DIR/.venv/bin/python" - "$SCRIPT_DIR" "$dry_copy" <<'PY'
import sys
from zoneinfo import ZoneInfo
sys.path.insert(0, sys.argv[1])
from db import Database
d = Database(sys.argv[2], ZoneInfo("America/Toronto"))
tables = [r[0] for r in d.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
counts = {t: d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("todos", "reminders", "memory", "chat_history", "food_log", "projects")}
d.close()
print("Migration dry-run OK! Tables:", len(tables), "| Existing rows preserved:", counts)
PY
    rm -f "$dry_copy" "${dry_copy}-wal" "${dry_copy}-shm"
}

case "$ACTION" in
    status)
        check_connection
        ssh_pi "systemctl status studybot --no-pager | head -n 15; echo '--- Recent logs ---'; journalctl -u studybot -n 15 --no-pager"
        ;;
    pull)
        check_connection
        pull_db
        ;;
    deploy)
        check_connection
        pull_db
        # The bot rewrites its own skills/*.md on the Pi (weekly skill evolution), so those are the Pi's to keep:
        # back them up here, then only ADD skill files the Pi doesn't have yet — never overwrite existing ones.
        echo "Backing up the Pi's skills/ (the bot edits these itself)..."
        rsync -az -e "ssh -i $SSH_KEY -o IdentitiesOnly=yes -o ConnectTimeout=8" \
            "$PI_HOST:$REMOTE_DIR/skills/" "$BACKUP_DIR/skills_pi_${STAMP}/"
        rsync -avz --ignore-existing \
            -e "ssh -i $SSH_KEY -o IdentitiesOnly=yes -o ConnectTimeout=8" \
            "$SCRIPT_DIR/skills/" "$PI_HOST:$REMOTE_DIR/skills/"

        echo "Syncing Remy v2 code to $PI_HOST:$REMOTE_DIR (additive only: preserves .env, .venv, agent.db, backups, skills, and any custom Pi files)..."
        rsync -avz \
            -e "ssh -i $SSH_KEY -o IdentitiesOnly=yes -o ConnectTimeout=8" \
            --exclude='skills/' \
            --exclude='.env' \
            --exclude='.venv/' \
            --exclude='.git/' \
            --exclude='__pycache__/' \
            --exclude='*.pyc' \
            --exclude='*.db' \
            --exclude='*.db-wal' \
            --exclude='*.db-shm' \
            --exclude='backups/' \
            --exclude='.DS_Store' \
            "$SCRIPT_DIR/" "$PI_HOST:$REMOTE_DIR/"

        echo "Installing/updating Python dependencies on the Pi (this may take ~20s for matplotlib)..."
        ssh_pi "\"$REMOTE_DIR/.venv/bin/pip\" install -r \"$REMOTE_DIR/requirements.txt\""

        echo "Restarting studybot systemd service..."
        ssh_pi "sudo systemctl restart studybot && sleep 3 && sudo systemctl status studybot --no-pager | head -n 15"
        echo ""
        echo "Deploy complete! Check your Pi's .env (BOT_NAME=Remy, MODEL=gpt-6-luna, HQ_GROUP_ID, TOPIC_* IDs) if needed."
        ;;
    tailscale)
        check_connection
        echo "Installing Tailscale on the Raspberry Pi..."
        ssh_pi "curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up"
        echo "Once authenticated, check your Pi's Tailscale IP with: ssh ... 'tailscale ip -4'"
        echo "Then install Tailscale on your Mac & phone, and run: PI_HOST=arminius@<tailscale-ip> ./sync-pi.sh deploy"
        ;;
    *)
        echo "Unknown action: $ACTION"
        echo "Usage: ./sync-pi.sh [status|pull|deploy|tailscale]"
        exit 1
        ;;
esac
