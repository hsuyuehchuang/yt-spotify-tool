"""
yt-to-mp3.py

兩種模式：

  scrape  - 爬 YouTube playlist 每支影片的音樂區塊，直接用 YouTube 提供的連結下載
            找不到直接連結的才做名稱搜尋（標記為「相似」）
  download - 直接把 YouTube playlist 或單一影片下載成 MP3，不爬蟲

用法:
    python yt-to-mp3.py scrape   <yt_playlist_url>
    python yt-to-mp3.py download <yt_playlist_or_video_url>
"""

import glob
import os
import random
import sys
import time

import yt_dlp

import config
import music
import youtube_cards
from utils import (
    web_progress_options,
    artist_matches,
    make_output_dir,
    print_summary,
    safe_filename,
    title_matches,
    youtube_runtime_options,
)

DELAY_MIN = 1.5
DELAY_MAX = 4.0
DURATION_TOLERANCE_SEC = 5


# ──────────────────────────────────────────────
# 共用：下載單一 YouTube 影片為 MP3
# ──────────────────────────────────────────────

def download_as_mp3(video_url: str, output_path: str) -> bool:
    """output_path 不含副檔名，yt-dlp 會自動加 .mp3"""
    ydl_opts = {
        **youtube_runtime_options(),
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        # Keep title/artist/artwork, but never import website genre tags.
        "postprocessor_args": {"ffmpeg": ["-metadata", "genre="]},
        "outtmpl": output_path,
        "writethumbnail": True,
        **web_progress_options(),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            },
            {
                "key": "EmbedThumbnail",
            },
            {
                "key": "FFmpegMetadata",  # 寫入 artist / album / title 等 metadata
            },
        ],
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([video_url])
        return True
    except Exception as e:
        print(f"    [下載失敗] {e}")
        return False


# ──────────────────────────────────────────────
# Mode 1：Scrape
# ──────────────────────────────────────────────

def _extract_music_from_video(video_id: str) -> list[dict]:
    """從 YouTube 頁面 ytInitialData 抓音樂區塊（委派給 youtube_cards.py）。"""
    return youtube_cards.fetch_youtube_cards(
        video_id, include_video_id=True, raise_on_error=True
    )


def _normalize_url(url: str) -> str:
    return youtube_cards.normalize_youtube_url(url)


def _search_youtube_fallback(song: str, artist: str, duration_ms: int | None) -> str | None:
    """名稱搜尋備援，要過 title + artist 比對才接受"""
    artists = [a.strip() for a in artist.split(",")]
    duration_sec = duration_ms / 1000 if duration_ms else None

    ydl_opts = {**youtube_runtime_options(), "quiet": True, "no_warnings": True, "extract_flat": True}

    def matches(entry):
        vid_title = entry.get("title") or ""
        vid_channel = entry.get("channel") or ""
        if not title_matches(song, vid_title):
            return False
        if not artist_matches(artists, vid_title + " " + vid_channel):
            return False
        if duration_sec is not None:
            vid_dur = entry.get("duration") or 0
            if abs(vid_dur - duration_sec) > DURATION_TOLERANCE_SEC:
                return False
        return True

    for query in [f"{artist} {song} Topic", f"{artist} {song}"]:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            result = ydl.extract_info(f"ytsearch8:{query}", download=False)
        for entry in (result or {}).get("entries") or []:
            if entry and matches(entry):
                return entry.get("url") or entry.get("id")

    return None


def mode_scrape(yt_url: str) -> bool:
    if music.detect_platform(yt_url) != "youtube":
        print(f"[失敗] 只支援有效的 YouTube 網址: {yt_url}")
        return False

    yt_url = _normalize_url(yt_url)

    ydl_opts = {**youtube_runtime_options(), "quiet": True, "no_warnings": True, "extract_flat": True, "ignoreerrors": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(yt_url, download=False)
    except Exception as exc:
        print(f"[失敗] 無法解析 YouTube 網址: {exc}")
        return False

    if not info:
        print(f"[失敗] 無法取得影片或播放清單資訊: {yt_url}")
        return False

    playlist_title = info.get("title") or info.get("id") or "scrape"
    videos = info.get("entries") or [info]
    total = len(videos)

    output_dir = make_output_dir()
    print(f"播放清單: {playlist_title}")
    print(f"下載資料夾: {output_dir}\n")

    direct = []     # 100% 直接連結
    similar = []    # 名稱搜尋找到
    not_found = []  # 完全找不到或下載失敗
    had_error = False

    for i, video in enumerate(videos, 1):
        if not video:
            continue
        vid_id = video.get("id", "")
        vid_title = video.get("title", vid_id)
        print(f"[{i}/{total}] {vid_title}", flush=True)

        try:
            songs = _extract_music_from_video(vid_id)
        except Exception as e:
            print(f"  [警告] 爬取失敗: {e}")
            had_error = True
            songs = []

        for s in songs:
            label = f"{s['song']} - {s['artist']}"
            fname = safe_filename(label)
            mp3_path = os.path.join(output_dir, fname + ".mp3")

            if glob.glob(glob.escape(mp3_path)):
                print(f"  [已存在] {label}")
                continue

            tmp = os.path.join(output_dir, fname)

            if s.get("yt_video_id"):
                url = f"https://www.youtube.com/watch?v={s['yt_video_id']}"
                ok = download_as_mp3(url, tmp)
                if ok:
                    print(f"  [直接] {label}")
                    direct.append(label)
                else:
                    not_found.append(label)
            else:
                vid_url = _search_youtube_fallback(s["song"], s["artist"], None)
                if vid_url:
                    vid_url_full = (
                        f"https://www.youtube.com/watch?v={vid_url}"
                        if not vid_url.startswith("http")
                        else vid_url
                    )
                    ok = download_as_mp3(vid_url_full, tmp)
                    if ok:
                        print(f"  [相似] {label}")
                        similar.append(label)
                    else:
                        not_found.append(label)
                else:
                    print(f"  [找不到] {label}")
                    not_found.append(label)

        if i < total:
            time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

    print(f"\n{'=' * 50}")
    print(f"直接下載: {len(direct)} 首")
    print(f"相似下載: {len(similar)} 首")
    if not_found:
        print(f"找不到:   {len(not_found)} 首")
        for n in not_found:
            print(f"  - {n}")
    return not had_error and len(not_found) == 0


# ──────────────────────────────────────────────
# Mode 2：Direct Download
# ──────────────────────────────────────────────

def mode_download(yt_url: str, first_hour: bool = False) -> bool:
    if music.detect_platform(yt_url) != "youtube":
        print(f"[失敗] 只支援有效的 YouTube 網址: {yt_url}")
        return False

    yt_url = _normalize_url(yt_url)

    ydl_info_opts = {**youtube_runtime_options(), "quiet": True, "no_warnings": True, "extract_flat": True, "ignoreerrors": True}
    try:
        with yt_dlp.YoutubeDL(ydl_info_opts) as ydl:
            info = ydl.extract_info(yt_url, download=False)
    except Exception as exc:
        print(f"[失敗] 無法解析 YouTube 網址: {exc}")
        return False

    if not info:
        print(f"[失敗] 無法取得影片或播放清單資訊: {yt_url}")
        return False

    output_dir = make_output_dir()
    print(f"下載資料夾: {output_dir}\n")
    if first_hour:
        print("範圍：每支影片只下載 00:00–01:00:00；不足一小時則下載到結尾。")

    videos = info.get("entries") or [info]
    total = len(videos)
    success, skipped, failed = [], [], []

    def progress_hook(d):
        if d["status"] == "downloading":
            pct = d.get("_percent_str", "").strip()
            title = d.get("info_dict", {}).get("title", "")
            print(f"\r  {title}  {pct}      ", end="", flush=True)
        elif d["status"] == "finished":
            print()

    ydl_opts = {
        **youtube_runtime_options(),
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

    if first_hour:
        ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [(0, 3600)])

    for i, video in enumerate(videos, 1):
        if not video:
            continue
        vid_id = video.get("id") or video.get("url", "")
        vid_title = video.get("title", vid_id)
        fname = safe_filename(vid_title)
        if first_hour:
            fname += " [前一小時]"
        mp3_path = os.path.join(output_dir, fname + ".mp3")

        print(f"[{i}/{total}] {vid_title}")

        if os.path.isfile(mp3_path):
            print("  [已存在，跳過]")
            skipped.append(vid_title)
            continue

        vid_url = f"https://www.youtube.com/watch?v={vid_id}" if not vid_id.startswith("http") else vid_id
        ydl_opts["outtmpl"] = os.path.join(output_dir, fname).replace("%", "%%") + ".%(ext)s"

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                result = ydl.download([vid_url])
                if result:
                    raise RuntimeError(f"下載未完成（錯誤碼 {result}）")
            success.append(vid_title)
            print(f"  [完成] {vid_title}")
        except Exception as e:
            print(f"  [失敗] {e}")
            failed.append(vid_title)

        if i < total:
            time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

    print_summary(success, skipped, failed)
    return len(failed) == 0


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

def print_usage():
    print("用法:")
    print("  python yt-to-mp3.py                              # 互動模式（先選模式再貼網址）")
    print("  python yt-to-mp3.py scrape   <yt_playlist_url>")
    print("  python yt-to-mp3.py download <yt_playlist_or_video_url>")
    print("  python yt-to-mp3.py download <url> --first-hour  # 只下載前一小時")


def run_mode(mode: str, url: str, first_hour: bool = False) -> bool:
    """執行單一 URL，回傳是否執行成功。"""
    if mode == "scrape":
        return mode_scrape(url)
    if mode == "download":
        return mode_download(url, first_hour=True) if first_hour else mode_download(url)
    print(f"未知模式: {mode}")
    return False


def ask_mode() -> str | None:
    print("選擇模式：")
    print("  1) download — 直接把影片 / playlist 下載成 MP3")
    print("  2) scrape   — 爬影片音樂區塊再下載")
    choice = input("輸入 1 或 2（直接 Enter = 1 download）: ").strip()
    if choice in ("", "1", "download"):
        return "download"
    if choice in ("2", "scrape"):
        return "scrape"
    print("無效選擇。")
    return None


def interactive_loop(mode: str, first_hour: bool = False):
    """貼一個跑一個（沿用 bandcamp-to-mp3.py 互動體驗），空白 Enter / Ctrl+C 結束。"""
    print(f"\n互動模式（{mode}）：貼上 YouTube 網址後 Enter（空白 Enter 或 Ctrl+C 結束）\n")
    try:
        while True:
            url = input(">>> ").strip()
            if not url:
                break
            run_mode(mode, url, first_hour=first_hour)
            print()
    except (KeyboardInterrupt, EOFError):
        print()


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    first_hour = "--first-hour" in args
    args = [arg for arg in args if arg != "--first-hour"]
    if len(args) >= 2:
        mode = args[0].lower()
        if mode not in ("scrape", "download"):
            print(f"未知模式: {mode}")
            print_usage()
            return 1
        ok = run_mode(mode, args[1], first_hour=True) if first_hour else run_mode(mode, args[1])
        return 0 if ok else 1

    if config.is_web_mode():
        print("[錯誤] Web 模式禁止互動輸入，請提供模式（scrape/download）與 YouTube 網址。")
        return 1

    if len(args) == 1 and args[0].lower() in ("scrape", "download"):
        interactive_loop(args[0].lower(), first_hour=first_hour)
        return 0

    mode = ask_mode()
    if mode:
        interactive_loop(mode, first_hour=first_hour)
    return 0


if __name__ == "__main__":
    sys.exit(main())
