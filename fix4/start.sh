#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
.venv/bin/python -m pip install -q -r requirements.txt
echo "VG7 - http://127.0.0.1:${PORT:-8080}"
exec .venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port "${PORT:-8080}"
