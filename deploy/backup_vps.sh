#!/bin/bash
# Daily backup of the database on the VPS (safe while the app runs). Keeps the last 14 copies.
# Cron:  0 22 * * *  /home/gcapp/gc-followup/deploy/backup_vps.sh >> /home/gcapp/backups/backup.log 2>&1
set -e
umask 077        # backup copies hold password hashes: readable by the gcapp user only
APP=/home/gcapp/gc-followup
OUT=/home/gcapp/backups
mkdir -p "$OUT"
DAY=$(date +%F)
sqlite3 "$APP/gc_app.db" ".backup '$OUT/gc_app_$DAY.db'"
test "$(sqlite3 "$OUT/gc_app_$DAY.db" 'pragma integrity_check;')" = "ok"
ls -1t "$OUT"/gc_app_*.db | tail -n +15 | xargs -r rm -f
echo "$(date '+%F %T') backup ok: gc_app_$DAY.db"
