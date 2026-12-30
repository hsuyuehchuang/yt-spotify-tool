#!/bin/bash
# Install per-user launchers without changing the shell-script file association.
set -eu
cd "$(dirname "$0")"
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
desktop=$(xdg-user-dir DESKTOP)
mkdir -p "$apps"
file="$apps/yt-music-tools.desktop"
python3 - "$file" <<'PY'
from pathlib import Path
import sys

path = str(Path.cwd() / "start.command")
for char in ('\\', '"', '`', '$'):
    path = path.replace(char, '\\' + char)
path = path.replace('\\', '\\\\').replace('%', '%%')
Path(sys.argv[1]).write_text(f"""[Desktop Entry]
Type=Application
Name=YT Music Tools
Comment=開啟本機音樂工作台
Exec="{path}"
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;
""")
PY
chmod +x "$file"
if [[ -n "$desktop" && "$desktop" != "$HOME" && -d "$desktop" ]]; then
  target="$desktop/yt-music-tools.desktop"
  install -m 755 "$file" "$target"
  gio set "$target" metadata::trusted true || echo "請右鍵點選桌面捷徑，選擇允許啟動。"
fi
