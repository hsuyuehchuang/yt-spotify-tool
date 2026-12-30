"""統一互動入口：貼一個網址，自動判斷該走哪支 script。

不用記也不用切換 script。Spotify / Bandcamp / SoundCloud / Instagram 直接自動分流；
YouTube 因為同一個網址可能有多種意圖（下載 / 辨識 / 爬卡片），會問一句要做什麼。

同時提供嚴格的網址主機驗證（detect_platform）、平台動作表（PLATFORM_ACTIONS / resolve_url）
與指令建構（build_command），供 CLI 與 Web 共用。

用法:
    python3 music.py                      # 互動模式，貼一個跑一個
    python3 music.py <url> [<url> ...]    # 直接給網址
"""

import os
import subprocess
import sys
from urllib.parse import urlsplit

import config

HERE = os.path.dirname(os.path.abspath(__file__))

# 嚴格主機白名單（僅接受 http/https 與精確主機名或其子網域）
_PLATFORM_DOMAINS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("instagram", ("instagram.com",)),
    ("spotify", ("spotify.com",)),
    ("bandcamp", ("bandcamp.com",)),
    ("soundcloud", ("soundcloud.com",)),
    ("youtube", ("youtube.com", "youtu.be")),
)

# 平台對應允許的 action 名稱（供 Web /api/resolve 與 CLI 共用）
PLATFORM_ACTIONS: dict[str, tuple[str, ...]] = {
    "youtube": ("download", "scrape_download", "cards", "shazam"),
    "spotify": ("download",),
    "bandcamp": ("download",),
    "soundcloud": ("download",),
    "instagram": ("download",),
}


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def detect_platform(url: str) -> str | None:
    """嚴格判斷網址屬於哪個平台（回傳小寫平台名或 None）。

    僅允許 http/https、不得含控制字元/空白/userinfo，並嚴格比對主機邊界。
    """
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    for platform, domains in _PLATFORM_DOMAINS:
        if any(_host_matches(host, d) for d in domains):
            return platform
    return None


def get_actions(platform: str | None) -> list[str]:
    """回傳該平台支援的 action 清單（無法辨識回空清單）。"""
    if not platform:
        return []
    return list(PLATFORM_ACTIONS.get(platform.lower(), ()))


def resolve_url(url: str) -> dict:
    """解析網址，回傳 {'platform': str|None, 'actions': list[str]}。"""
    plat = detect_platform(url)
    return {"platform": plat, "actions": get_actions(plat)}


def _script(name: str) -> str:
    return os.path.join(HERE, name)


# YouTube 意圖 -> 對應的 script 與參數前綴
_YT_ACTIONS = {
    "1": ("download MP3（影片/playlist 直接下載）", "yt-to-mp3.py", ["download"]),
    "2": ("Shazam 聲紋辨識 → Spotify 清單（DJ mix / 未標記長影片）", "shazam_pipeline.py", []),
    "3": ("爬 YT 音樂卡片 → Spotify 清單", "yt-to-spotify.py", []),
    "4": ("爬 YT 音樂卡片 → 下載 MP3", "yt-to-mp3.py", ["scrape"]),
    "5": ("只下載前一小時 MP3（每支影片 00:00–01:00:00）", "yt-to-mp3.py", ["download", "--first-hour"]),
}
_ACTION_TO_YT_CHOICE = {
    "download": "1",
    "shazam": "2",
    "cards": "3",
    "scrape_download": "4",
}
_YT_WANTS_NAME = {"2", "3"}   # 這兩個可帶 Spotify 清單名稱

_DIRECT_DOWNLOAD_SCRIPTS = {
    "instagram": "instagram-to-mp3.py",
    "spotify": "spotify-to-mp3.py",
    "bandcamp": "bandcamp-to-mp3.py",
    "soundcloud": "soundcloud-to-mp3.py",
}


def build_command(url: str, yt_choice: str | None = None, playlist_name: str | None = None):
    """純函式：依平台 / YouTube 選項（1-5 或 action 名稱）組出要執行的指令 list；無效回 None。"""
    plat = detect_platform(url)
    if plat is None:
        return None
    if plat in _DIRECT_DOWNLOAD_SCRIPTS:
        if yt_choice is not None and yt_choice != "download":
            return None
        return [sys.executable, _script(_DIRECT_DOWNLOAD_SCRIPTS[plat]), url]
    if plat == "youtube":
        choice = _ACTION_TO_YT_CHOICE.get(yt_choice, yt_choice) if yt_choice else "1"
        action = _YT_ACTIONS.get(choice)
        if not action:
            return None
        _, script, prefix = action
        cmd = [sys.executable, _script(script), *prefix, url]
        if choice in _YT_WANTS_NAME and playlist_name:
            cmd.append(playlist_name)
        return cmd
    return None


def _ask_youtube(url: str):
    print("\nYouTube 網址，你要做什麼？")
    for key in sorted(_YT_ACTIONS):
        print(f"  {key}) {_YT_ACTIONS[key][0]}")
    choice = input("選 1-5（Enter = 1）: ").strip() or "1"
    if choice not in _YT_ACTIONS:
        print("無效選擇，跳過。")
        return None
    name = None
    if choice in _YT_WANTS_NAME:
        name = input("Spotify 清單名稱（Enter = 用影片標題）: ").strip() or None
    return build_command(url, choice, name)


def run_one(url: str, *, yt_choice: str | None = None, playlist_name: str | None = None) -> bool:
    plat = detect_platform(url)
    if plat is None:
        print(f"[跳過] 認不出這是哪個平台（支援 Spotify / YouTube / Bandcamp / SoundCloud / Instagram）: {url}")
        return False
    if plat == "youtube" and yt_choice is None:
        if config.is_web_mode():
            cmd = build_command(url, "download", playlist_name)
        else:
            cmd = _ask_youtube(url)
    else:
        cmd = build_command(url, yt_choice, playlist_name)
    if not cmd:
        return False
    print(f"\n=== 執行: {' '.join(os.path.basename(c) for c in cmd[1:])} ===", flush=True)
    result = subprocess.run(cmd)
    return result.returncode == 0


def main() -> int:
    urls = sys.argv[1:]
    if urls:
        ok = True
        for url in urls:
            if not run_one(url):
                ok = False
        return 0 if ok else 1

    if config.is_web_mode():
        print("[錯誤] Web 模式禁止互動輸入，請提供網址參數。")
        return 1

    print("統一入口：貼上 Spotify / YouTube / Bandcamp / SoundCloud / Instagram 網址（空白 Enter 或 Ctrl+C 結束）")
    try:
        while True:
            url = input("\n>>> ").strip()
            if not url:
                break
            run_one(url)
    except (KeyboardInterrupt, EOFError):
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
