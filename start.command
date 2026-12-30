#!/bin/bash
# Finder uses a minimal PATH and may close Terminal immediately on failure.
set -eu
cd "$(dirname "$0")"
url=http://127.0.0.1:8888/
platform=$(uname -s)
stage=啟動
on_exit() {
  status=$?
  if [[ -n ${watcher:-} ]]; then kill "$watcher" 2>/dev/null || true; fi
  if [[ $status != 0 && $status != 130 ]]; then
    echo "「$stage」失敗，請查看上方錯誤訊息。" >&2
    if [[ "$platform" == Darwin && -t 0 ]]; then
      read -r -p "按 Enter 關閉…" _ || true
    fi
  fi
}
trap on_exit EXIT

case "$platform" in
  Darwin) export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH:/usr/bin:/bin"; opener=/usr/bin/open ;;
  Linux) opener=xdg-open ;;
  *) echo "Unsupported platform" >&2; exit 1 ;;
esac

ready() {
  curl -q --noproxy '*' -fsS --max-time 2 "$url" 2>/dev/null | LC_ALL=C grep -Fq '<title>YT Music Tools'
}

open_page() {
  echo "服務已就緒。若瀏覽器沒有開啟，請直接前往 $url"
  if "$opener" "$url"; then return 0; fi
  if [[ $platform == Darwin ]]; then
    echo "預設瀏覽器無法啟動，改用 Safari。"
    if "$opener" -a Safari "$url"; then return 0; fi
  fi
  echo "無法自動啟動瀏覽器，請手動開啟 $url" >&2
}

if ready; then
  open_page
  exit 0
fi

install_tool() {
  if [[ $platform == Linux ]]; then
    echo "缺少 $1。Ubuntu 請先執行 sudo apt install python3 python3-venv ffmpeg curl xdg-utils" >&2
    exit 1
  fi
  if ! command -v brew >/dev/null; then
    echo "缺少 $1。請先從 https://brew.sh/ 安裝 Homebrew，再執行 ./start.command。" >&2
    exit 1
  fi
  brew install "$1"
}

# The pinned shazamio-core 1.1.2 has macOS wheels up to CPython 3.12.
compatible() {
  "$1" -c 'import sys; v = sys.version_info[:2]; sys.exit(not ((3,10) <= v and (sys.argv[1] != "Darwin" or v <= (3,12))))' "$platform" 2>/dev/null
}

stage="選擇 Python 環境"
venv=.venv
if ! compatible "$venv/bin/python"; then
  if [[ $platform == Darwin ]]; then
    # Never delete or overwrite an incompatible environment from another checkout.
    if [[ -e .venv || -d .venv-mac ]]; then venv=.venv-mac; fi
    if ! compatible "$venv/bin/python"; then
      python=""
      for candidate in python3.12 python3.11 python3.10 /opt/homebrew/opt/python@3.12/bin/python3.12 /usr/local/opt/python@3.12/bin/python3.12 python3; do
        if compatible "$candidate"; then python=$candidate; break; fi
      done
      if [[ -z "$python" ]]; then
        install_tool python@3.12
        python="$(brew --prefix python@3.12)/bin/python3.12"
      fi
      "$python" -m venv "$venv"
    fi
  else
    compatible python3 || install_tool python3
    python3 -m venv "$venv"
  fi
fi
export YT_WEB_VENV="$PWD/$venv"
export PATH="$YT_WEB_VENV/bin:$PATH"
py="$YT_WEB_VENV/bin/python"
"$py" --version
stage="檢查 FFmpeg"
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  install_tool ffmpeg
fi

stage="安裝 Python 套件"
stamp="$venv/.music-requirements"
if ! cmp -s requirements.txt "$stamp" || ! "$py" -c 'import uvicorn, web.app, service' >/dev/null 2>&1; then
  echo "正在安裝本機套件，首次啟動需要幾分鐘…"
  "$py" -m pip install -r requirements.txt
  "$py" -c 'import uvicorn, web.app, service'
  cp requirements.txt "$stamp"
fi

stage="啟動網頁服務"
echo "本機網頁 $url　下載目錄 $HOME/Music/　按 Ctrl+C 停止"
pid=$$
(
  trap - EXIT
  for ((i=0; i<60; i++)); do
    kill -0 "$pid" 2>/dev/null || exit 0
    if ready; then
      open_page
      exit 0
    fi
    sleep 1
  done
  echo "等待網頁啟動逾時，請檢查終端機訊息及 $url" >&2
) &
watcher=$!
/bin/sh ./start.sh
