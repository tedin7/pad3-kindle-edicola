#!/usr/bin/env bash
set -euo pipefail
LOG="/srv/kindle/state/cluster_logs/backlog_drain.log"
LOCK="/srv/kindle/state/kindle_clusters.lock"
mkdir -p "$(dirname "$LOG")"
echo "[$(date -Is)] Starting resilient Vulkan iGPU full-backlog drain (chunks of 12 until processed=0)..." >> "$LOG"
round=0
while true; do
  if ! flock -n "$LOCK" true 2>/dev/null; then
    sleep 20
    continue
  fi
  round=$((round + 1))
  echo "[$(date -Is)] === Drain Batch #$round (limit 12) ===" >> "$LOG"
  set +e
  OUT=$(/srv/kindle/venv/bin/python /srv/kindle/kindle_clusters.py run --mode batch --force --limit 12 2>&1)
  RC=$?
  set -e
  echo "$OUT" >> "$LOG"
  if echo "$OUT" | grep -q "already_running"; then
    round=$((round - 1))
    sleep 25
    continue
  fi
  if [ "$RC" -ne 0 ]; then
    echo "[$(date -Is)] Batch #$round exited rc=$RC; retrying after 30s" >> "$LOG"
    sleep 30
    continue
  fi
  if echo "$OUT" | grep -q "\"processed\": 0"; then
    echo "[$(date -Is)] FULL BACKLOG 100% DRAINED after $((round - 1)) batch(es)!" >> "$LOG"
    break
  fi
  sleep 5
done
