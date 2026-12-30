#!/bin/sh
set -eu
cd "$(dirname "$0")"
venv="${YT_WEB_VENV:-$PWD/.venv}"
export PATH="$venv/bin:$PATH"
export SPOTIFY_TOKEN_CACHE="${SPOTIFY_TOKEN_CACHE:-$PWD/.web-token}"
exec "$venv/bin/python" -m uvicorn web.app:app --host 127.0.0.1 --port 8888 --no-access-log
