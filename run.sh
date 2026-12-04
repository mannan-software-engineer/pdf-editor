#!/usr/bin/env bash
# Start SuperPDF on http://127.0.0.1:8000  (HOST=0.0.0.0 ./run.sh to open it on your network)
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  uv venv .venv
fi
if ! .venv/bin/python -c "import pymupdf, fastapi, uvicorn, multipart, fontTools, numpy" 2>/dev/null; then
  uv pip install --python .venv/bin/python -r requirements.txt
fi
exec .venv/bin/python -m uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port "${PORT:-8000}" "$@"
