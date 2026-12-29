"""集中環境設定。

所有敏感憑證一律從環境變數（或專案目錄下的 .env）讀取，絕不硬編碼於程式碼中。
提供動態 getter（例如 get_spotify_client_id()）與模組屬性存取，確保測試或執行期
修改環境變數時能即時生效。
"""

import os

DEFAULT_SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8888/callback"

# 寫入與讀取播放清單需要的 Spotify OAuth 權限
SPOTIFY_SCOPE_WRITE = (
    "playlist-read-private playlist-read-collaborative "
    "playlist-modify-public playlist-modify-private"
)
SPOTIFY_SCOPE_READ = "playlist-read-private playlist-read-collaborative"
SPOTIFY_SCOPE_READ_MIN = "playlist-read-private"


def _strip_quotes(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def load_dotenv(path: str = ".env", *, override: bool = False) -> None:
    """把指定路徑（預設目前工作目錄的 .env）載進環境變數。

    預設已存在的環境變數優先，不覆蓋；沒有 .env 就什麼都不做（退回純環境變數）。
    """
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not key:
                continue
            val = _strip_quotes(val.strip())
            if override:
                os.environ[key] = val
            else:
                os.environ.setdefault(key, val)


# 相容舊名稱
_load_dotenv = load_dotenv
load_dotenv()


def get_spotify_client_id() -> str:
    return (
        os.environ.get("SPOTIFY_CLIENT_ID")
        or os.environ.get("SPOTIPY_CLIENT_ID")
        or ""
    ).strip()


def get_spotify_client_secret() -> str:
    return (
        os.environ.get("SPOTIFY_CLIENT_SECRET")
        or os.environ.get("SPOTIPY_CLIENT_SECRET")
        or ""
    ).strip()


def get_spotify_redirect_uri() -> str:
    return (
        os.environ.get("SPOTIFY_REDIRECT_URI")
        or os.environ.get("SPOTIPY_REDIRECT_URI")
        or DEFAULT_SPOTIFY_REDIRECT_URI
    ).strip()


def get_spotify_token_cache() -> str:
    return (os.environ.get("SPOTIFY_TOKEN_CACHE") or ".cache").strip()


def get_acrcloud_config() -> tuple[str, str, str]:
    return (
        os.environ.get("ACRCLOUD_HOST", "").strip(),
        os.environ.get("ACRCLOUD_ACCESS_KEY", "").strip(),
        os.environ.get("ACRCLOUD_ACCESS_SECRET", "").strip(),
    )


def is_web_mode() -> bool:
    return os.environ.get("YT_TOOL_WEB", "").strip().lower() in ("1", "true", "yes")


def is_soundcloud_enabled() -> bool:
    raw = os.environ.get("SOUNDCLOUD_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def get_shazam_cache_dir() -> str:
    return (os.environ.get("SHAZAM_CACHE_DIR") or ".shazam-cache").strip()


def get_yt_cache_dir() -> str:
    return (os.environ.get("YT_CACHE_DIR") or ".yt-music-cache").strip()


_DYNAMIC_ATTRS = {
    "SPOTIFY_CLIENT_ID": get_spotify_client_id,
    "SPOTIFY_CLIENT_SECRET": get_spotify_client_secret,
    "SPOTIFY_REDIRECT_URI": get_spotify_redirect_uri,
    "SPOTIFY_TOKEN_CACHE": get_spotify_token_cache,
    "SOUNDCLOUD_ENABLED": is_soundcloud_enabled,
    "ACRCLOUD_HOST": lambda: get_acrcloud_config()[0],
    "ACRCLOUD_ACCESS_KEY": lambda: get_acrcloud_config()[1],
    "ACRCLOUD_ACCESS_SECRET": lambda: get_acrcloud_config()[2],
    "SHAZAM_CACHE_DIR": get_shazam_cache_dir,
    "YT_CACHE_DIR": get_yt_cache_dir,
    "WEB_MODE": is_web_mode,
}


def __getattr__(name: str):
    getter = _DYNAMIC_ATTRS.get(name)
    if getter is not None:
        return getter()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
