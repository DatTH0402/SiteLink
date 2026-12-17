#!/usr/bin/env bash
# -------------------------------------------------------------
# Reconcile cells script (Host Machine Python version)
# -------------------------------------------------------------

# 1. Provide standard PATH so cron can find python3 and system tools
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

# 2. Force UTF-8 locale & Python unbuffered encoding
export LC_ALL=C.UTF-8
export LANG=C.UTF-8
export PYTHONIOENCODING=utf-8

# 3. Switch to the project directory
PROJECT_DIR="/home/ubuntu/src/SiteLink"
cd "$PROJECT_DIR" || exit 1

# 4. Create logs directory if it does not exist
LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

# 5. Define log file with today's date (YYYY-MM-DD)
TODAY=$(date '+%Y-%m-%d')
LOGFILE="$LOG_DIR/reconcile_${TODAY}.log"

echo "==================================================" >> "$LOGFILE"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting reconcile script..." >> "$LOGFILE"

# 6. Auto-detect virtualenv if exists, otherwise fallback to system python3
if [ -f "$PROJECT_DIR/.venv/bin/python3" ]; then
    PY_BIN="$PROJECT_DIR/.venv/bin/python3"
elif [ -f "$PROJECT_DIR/venv/bin/python3" ]; then
    PY_BIN="$PROJECT_DIR/venv/bin/python3"
else
    PY_BIN="$(command -v python3)"
fi

# 7. Run Python unbuffered (-u) and redirect all stdout and stderr to the log
"$PY_BIN" -u update_cells_with_revision.py --reconcile >> "$LOGFILE" 2>&1
EXIT_CODE=$?

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Finished with exit code $EXIT_CODE" >> "$LOGFILE"

# 8. Pass exit code back to caller / cron
exit $EXIT_CODE