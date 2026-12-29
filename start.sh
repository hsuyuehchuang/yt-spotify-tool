#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PATH="$PWD/.venv/bin:$PATH"
export SPOTIFY_TOKEN_CACHE="${SPOTIFY_TOKEN_CACHE:-$PWD/.web-token}"
exec .venv/bin/python -m uvicorn web.app:app --host 127.0.0.1 --port 8888 --no-access-log
