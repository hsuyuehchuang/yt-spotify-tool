"""從 YouTube 影片或 Playlist 爬取「音樂」區塊卡片，可選擇寫入 Spotify 播放清單。

卡片解析、URL 正規化與原子快取委派給 youtube_cards.py，與 Web 服務共用。
"""

import random
import sys
import time

import yt_dlp

import config
import music
import spotify_client
import youtube_cards
from spotify_client import build_spotify_playlist

# 相容舊名稱
CACHE_DIR = ".yt-music-cache"


def _extract_music_from_ytInitialData(video_id: str) -> list[dict]:
    return youtube_cards.fetch_youtube_cards(
        video_id, include_video_id=False, raise_on_error=True
    )


def _normalize_url(url: str) -> str:
    return youtube_cards.normalize_youtube_url(url)


def _load_video_cache(video_id: str) -> list[dict] | None:
    return youtube_cards.load_cards_cache(video_id)


def _save_video_cache(video_id: str, songs: list[dict]) -> None:
    youtube_cards.save_cards_cache(video_id, songs)


def fetch_songs_from_youtube(url: str, refresh: bool = False) -> tuple[str, list[dict], list[tuple]]:
    if music.detect_platform(url) != "youtube":
        raise ValueError(f"只支援有效的 YouTube 網址: {url}")

    url = _normalize_url(url)
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "ignoreerrors": True,
    }

    all_songs: list[dict] = []
    video_results: list[tuple] = []

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info_dict = ydl.extract_info(url, download=False)

    if not info_dict:
        raise RuntimeError(f"無法解析 YouTube 網址: {url}")

    yt_playlist_title = info_dict.get("title") or info_dict.get("id") or "YT Music Import"

    videos = info_dict.get("entries") or [info_dict]
    total = len(videos)

    for i, video in enumerate(videos, 1):
        if not video:
            continue

        video_id = video.get("id", "")
        vid_title = video.get("title", video_id)

        # 先讀 cache（除非 --refresh）
        cached = None if refresh else _load_video_cache(video_id)
        if cached is not None:
            print(f"[{i}/{total}] {vid_title}  [cache]", flush=True)
            all_songs.extend(cached)
            video_results.append((vid_title, cached))
            continue

        print(f"[{i}/{total}] {vid_title}", flush=True)

        try:
            found = _extract_music_from_ytInitialData(video_id)
        except Exception as e:
            print(f"  [警告] 解析失敗: {e}", flush=True)
            found = []

        _save_video_cache(video_id, found)
        all_songs.extend(found)
        video_results.append((vid_title, found))

        if i < total:
            time.sleep(random.uniform(1.5, 3.0))

    return yt_playlist_title, all_songs, video_results


def main(argv=None) -> int:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    flags = {"--refresh", "--no-spotify"}
    args = [a for a in raw_args if a not in flags]
    refresh = "--refresh" in raw_args
    no_spotify = "--no-spotify" in raw_args

    if not args:
        print("用法: python3 yt-to-spotify.py <yt_url> [playlist_name] [--refresh] [--no-spotify]")
        return 1

    yt_url = args[0]
    playlist_name_arg = args[1] if len(args) > 1 else None

    if music.detect_platform(yt_url) != "youtube":
        print(f"[錯誤] 只支援有效的 YouTube 網址: {yt_url}")
        return 1

    print(f"=== 爬取 YouTube 歌曲 ==={' (--refresh)' if refresh else ''}")
    try:
        yt_playlist_title, all_songs, video_results = fetch_songs_from_youtube(
            yt_url, refresh=refresh
        )
    except Exception as e:
        print(f"執行過程中發生錯誤: {e}")
        return 1

    # --- 歌曲列表 ---
    print(f"\n{'=' * 50}")
    print(f"歌曲列表（共 {len(all_songs)} 首）")
    print(f"{'=' * 50}")
    for i, s in enumerate(all_songs, 1):
        print(f"{i}. {s['song']} - {s['artist']}")

    # --- 影片對應 ---
    print(f"\n{'=' * 50}")
    print("各影片找到的歌曲")
    print(f"{'=' * 50}")
    for title, songs in video_results:
        if songs:
            print(f"{title}")
            for s in songs:
                print(f"  - {s['song']} - {s['artist']}")

    if not all_songs:
        print("\n沒有找到任何歌曲，結束。")
        return 0

    if no_spotify:
        return 0

    playlist_name = playlist_name_arg or yt_playlist_title
    print(f"\n{'=' * 50}")
    print(f"Spotify 播放清單: {playlist_name}")
    print(f"{'=' * 50}")
    try:
        sp = spotify_client.get_client(non_interactive=config.is_web_mode())
        result = build_spotify_playlist(all_songs, playlist_name, sp=sp)
    except Exception as exc:
        print(f"[錯誤] Spotify 寫入失敗: {exc}")
        return 1
    return 0 if result.get("errors", 0) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
