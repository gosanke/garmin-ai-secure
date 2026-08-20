#!/usr/bin/env bash
# Example runner — copy to run_sync.sh and wire to cron / Task Scheduler.
# Nothing here is machine-specific: all locations come from config (see .env.example),
# so this file is safe to keep in version control.
set -euo pipefail

# Where sync_garmin.py writes data.json + notes. Set GARMIN_OUT_DIR in your shell
# profile or a sourced .env; falls back to ~/garmin-data if unset.
: "${GARMIN_OUT_DIR:=$HOME/garmin-data}"
mkdir -p "$GARMIN_OUT_DIR"

cd "$(dirname "$0")"

# Pull the last few days (idempotent; re-running is safe).
python3 sync_garmin.py --days 3 --out "$GARMIN_OUT_DIR" >> "$GARMIN_OUT_DIR/sync.log" 2>&1

# Optional: derived training metrics (reads only; never writes data.json).
# python3 metrics.py --brief --data "$GARMIN_OUT_DIR/data.json"
