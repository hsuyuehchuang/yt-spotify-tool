"""
bandcamp-to-mp3.py

快速下載 MP3，支援 Bandcamp 與 YouTube 單曲。
- Bandcamp：單曲 / 專輯 / 藝術家頁面；專輯連結會另建專輯名稱資料夾
- YouTube：只支援單一影片，不支援 playlist（要下載 playlist 請用 yt-to-mp3.py）

用法:
    python bandcamp-to-mp3.py                  # 互動模式
    python bandcamp-to-mp3.py <url> [<url>...] # 直接給網址

範例:
    python bandcamp-to-mp3.py "https://artist.bandcamp.com/album/album-name"
    python bandcamp-to-mp3.py "https://www.youtube.com/watch?v=xxx"
"""

import os
import random
import sys
import time
from urllib.parse import parse_qs, unquote, urlsplit

import yt_dlp

import config
import music
from utils import web_progress_options, make_output_dir, safe_filename

DELAY_MIN = 1.5
DELAY_MAX = 4.0


def _validate_url(url: str) -> str | None:
    """嚴格檢查 URL 主機是否支援，回傳錯誤訊息（None 表示通過）。"""
    plat = music.detect_platform(url)
    if plat == "bandcamp":
        return None
    if plat == "youtube":
        parsed = urlsplit(url.strip())
        params = parse_qs(parsed.query)
        if "list" in params or "/playlist" in parsed.path.lower():
            return "不支援 YouTube playlist，請用 yt-to-mp3.py"
        return None
    return "只支援 Bandcamp 或 YouTube 單一影片 URL"


def download_one(url: str, output_dir: str) -> bool:
    err = _validate_url(url)
    if err:
        print(f"  [跳過] {err}: {url}")
        return False

    info_opts = {"quiet": True, "no_warnings": True, "ignoreerrors": True, "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(info_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        print(f"  [失敗] 無法取得歌曲或專輯資訊: {exc}")
        return False

    if not info:
        print(f"  [失敗] 無法取得歌曲或專輯資訊: {url}")
        return False

    parsed_url = urlsplit(url.strip())
    host = (parsed_url.hostname or "").lower()
    parts = parsed_url.path.strip("/").split("/")
    if (host == "bandcamp.com" or host.endswith(".bandcamp.com")) and len(parts) == 2 and parts[0] == "album":
        album_title = info.get("album") or info.get("title") or unquote(parts[1])
        folder_name = safe_filename(album_title)
        folder_name = "".join(c if ord(c) >= 32 else "_" for c in folder_name).strip(" .") or "Untitled Album"
        output_dir = os.path.join(output_dir, folder_name)
        os.makedirs(output_dir, exist_ok=True)
        print(f"專輯資料夾: {output_dir}")

    # 父層的 artist（album / discography 共用）
    parent_artist = info.get("uploader") or info.get("artist") or info.get("channel") or ""

    videos = info.get("entries") or [info]
    total = len(videos)
    success, skipped, failed = [], [], []

    def progress_hook(d):
        if d["status"] == "downloading":
            pct = d.get("_percent_str", "").strip()
            t = d.get("info_dict", {}).get("title", "")
            print(f"\r  {t}  {pct}      ", end="", flush=True)
        elif d["status"] == "finished":
            print()

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        # Keep title/artist/artwork, but never import website genre tags.
        "postprocessor_args": {"ffmpeg": ["-metadata", "genre="]},
        "writethumbnail": True,
        **web_progress_options(progress_hook),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata"},  # 寫入 artist / album / title 等 metadata
        ],
    }

    for i, video in enumerate(videos, 1):
        if not video:
            continue

        track_title = video.get("track") or video.get("title") or video.get("id") or "track"
        track_artist = video.get("artist") or video.get("uploader") or parent_artist or "Unknown"
        track_url = video.get("webpage_url") or video.get("url") or url

        label = f"{track_title} - {track_artist}"
        fname = safe_filename(label)
        mp3_path = os.path.join(output_dir, fname + ".mp3")

        print(f"[{i}/{total}] {label}")

        if os.path.isfile(mp3_path):
            print("  [已存在，跳過]")
            skipped.append(label)
            continue

        ydl_opts["outtmpl"] = os.path.join(output_dir, fname).replace("%", "%%") + ".%(ext)s"

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([track_url])
            success.append(label)
            print(f"  [完成] {label}")
        except Exception as e:
            print(f"  [失敗] {e}")
            failed.append(label)

        if i < total:
            time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

    print(f"  → 成功: {len(success)} | 已存在: {len(skipped)} | 失敗: {len(failed)}")
    if failed:
        for f in failed:
            print(f"    - 失敗: {f}")
    return len(failed) == 0


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args and config.is_web_mode():
        print("[錯誤] Web 模式禁止互動輸入，請提供 Bandcamp 或 YouTube 單曲網址。")
        return 1

    output_dir = make_output_dir()
    print(f"下載資料夾: {output_dir}")

    # 命令列直接給 URL → 下載完就結束並以退出碼反映成敗
    if args:
        ok = True
        for url in args:
            print(f"\n=== 下載: {url} ===")
            if not download_one(url, output_dir):
                ok = False
        return 0 if ok else 1

    # 沒給參數 → 進互動模式，貼一個下載一個，Enter 空白或 Ctrl+C 結束
    print("互動模式：貼上 Bandcamp / YouTube 單曲 URL 後按 Enter（空白 Enter 或 Ctrl+C 結束）\n")
    try:
        while True:
            url = input(">>> ").strip()
            if not url:
                break
            print(f"=== 下載: {url} ===")
            download_one(url, output_dir)
            print()
    except (KeyboardInterrupt, EOFError):
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
