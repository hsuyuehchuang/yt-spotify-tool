#!/bin/bash
# Finder and VS Code may start with different PATHs.
set -eu
cd "$(dirname "$0")"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
url=http://127.0.0.1:8888/

install_tool() {
  if ! command -v brew >/dev/null; then
    echo "缺少 $1。請先從 https://brew.sh/ 安裝 Homebrew，然後重新執行 ./start.command。" >&2
    exit 1
  fi
  brew install "$1"
}

if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  install_tool ffmpeg
fi
if [[ ! -x .venv/bin/python ]]; then
  python=python3
  if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
    install_tool python@3.12
    python="$(brew --prefix python@3.12)/bin/python3.12"
  fi
  "$python" -m venv .venv
fi
py=.venv/bin/python
stamp=.venv/.music-requirements
if ! cmp -s requirements.txt "$stamp" || ! "$py" -c 'import uvicorn, web.app, service' >/dev/null 2>&1; then
  echo "正在安裝本機套件，首次啟動需要幾分鐘…"
  "$py" -m pip install -r requirements.txt
  cp requirements.txt "$stamp"
fi

if curl --noproxy '*' -fsS --max-time 2 "$url" 2>/dev/null | grep -q '<title>YT Music Tools'; then
  open "$url"
  exit 0
fi
echo "本機網頁 $url　下載目錄 $HOME/Music/　按 Ctrl+C 停止"
pid=$$
(
  for ((i=0; i<60; i++)); do
    kill -0 "$pid" 2>/dev/null || exit 0
    if curl --noproxy '*' -fsS --max-time 2 "$url" 2>/dev/null | grep -q '<title>YT Music Tools'; then
      open "$url"
      exit 0
    fi
    sleep 1
  done
) &
exec ./start.sh
