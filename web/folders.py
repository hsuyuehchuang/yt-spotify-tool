"""Choose local output directories through the host's trusted desktop UI."""
import os
from pathlib import Path
import secrets
import subprocess
import sys

from fastapi import HTTPException


def pick_folder() -> Path | None:
    mac = sys.platform == "darwin"
    command = (["/usr/bin/osascript", "-e", 'tell current application to activate',
                "-e", 'POSIX path of (choose folder with prompt "選擇 MP3 儲存資料夾")']
               if mac else ["zenity", "--file-selection", "--directory", "--title=選擇 MP3 儲存資料夾"])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise HTTPException(408, "選擇資料夾逾時，請重新選擇。")
    except OSError:
        raise HTTPException(503, "無法開啟資料夾選擇器。Ubuntu 請確認已安裝 zenity。")
    if result.returncode:
        if (mac and "(-128)" in result.stderr) or (not mac and result.returncode == 1):
            return None
        raise HTTPException(503, "無法選擇資料夾，請檢查桌面環境及系統權限。")
    path = Path(result.stdout.removesuffix("\n"))
    if not path.is_absolute():
        raise HTTPException(400, "請選擇本機資料夾。")
    return path.resolve()


class FolderChoices:
    """Clients can only reuse selections made on this host during this run."""
    def __init__(self):
        self.paths = {}

    def register(self, path: Path):
        token = secrets.token_urlsafe(24)
        if len(self.paths) >= 64:
            self.paths.pop(next(iter(self.paths)))
        self.paths[token] = path
        return {"id": token, "path": self.lookup(token)}

    def lookup(self, token: str) -> str:
        path = self.paths.get(token)
        if not path or not path.is_dir() or path.resolve() != path:
            raise HTTPException(409, "資料夾已失效，請重新選擇。")
        if not os.access(path, os.W_OK | os.X_OK):
            raise HTTPException(403, "無法寫入此資料夾，請檢查權限或選擇其他位置。")
        return str(path)
