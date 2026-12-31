#!/bin/sh
# Plans what has newly arrived in the inbox: ingest, OCR, then a plan for you to review.
# It never files anything. Schedule it as README.md beside this script describes.

# Set this to a virtual environment's python if FilingCabinet is installed in one.
PYTHON=python

export PYTHONIOENCODING=utf-8
HERE=$(dirname "$0")
CONFIG=$HERE/config.toml
LOG=$HERE/arrivals.log

fail() {
    echo "arrivals: $1 failed" >>"$LOG"
    exit 1
}

echo "arrivals: started $(date '+%Y-%m-%d %H:%M:%S')" >>"$LOG"
"$PYTHON" -m filingcabinet --config "$CONFIG" ingest --inbox >>"$LOG" 2>&1 || fail "ingest"
"$PYTHON" -m filingcabinet --config "$CONFIG" ocr run --inbox >>"$LOG" 2>&1 || fail "ocr run"
"$PYTHON" -m filingcabinet --config "$CONFIG" propose --inbox --skip-empty >>"$LOG" 2>&1 || fail "propose"
exit 0
