"""YouTube 音樂卡片解析、URL 正規化與原子快取（CLI / Web 共用）。

集中原本散落在 audio_source.py、yt-to-spotify.py、yt-to-mp3.py 的 ytInitialData
解析、URL 正規化與單片卡片快取邏輯。
"""

import json
import os
import re
import urllib.parse
import urllib.request

import config
import music
from utils import atomic_write_json, safe_cache_key

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_INITIAL_DATA_MARKERS = (
    re.compile(r"var\s+ytInitialData\s*=\s*"),
    re.compile(r'window\["ytInitialData"\]\s*=\s*'),
    re.compile(r"ytInitialData\s*=\s*"),
)
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def normalize_youtube_url(url: str) -> str:
    """watch?v=...&list=...（或 youtu.be/<id>?list=...）轉為 playlist?list=...。

    非 YouTube 網址原樣回傳，不做改寫。
    """
    if not isinstance(url, str):
        return url
    cleaned = url.strip()
    if music.detect_platform(cleaned) != "youtube":
        return cleaned
    parsed = urllib.parse.urlsplit(cleaned)
    params = urllib.parse.parse_qs(parsed.query)
    host = (parsed.hostname or "").lower()
    list_vals = params.get("list")
    if list_vals and list_vals[0]:
        has_video = ("v" in params and bool(params["v"][0])) or (
            (host == "youtu.be" or host.endswith(".youtu.be"))
            and bool(parsed.path.strip("/"))
        )
        if has_video:
            list_id = urllib.parse.quote(list_vals[0], safe="")
            return f"https://www.youtube.com/playlist?list={list_id}"
    return cleaned


# 相容名稱
normalize_url = normalize_youtube_url


def parse_yt_initial_data(html: str) -> dict | None:
    """從 YouTube HTML 擷取並解析 ytInitialData JSON 物件。"""
    if not html:
        return None
    decoder = json.JSONDecoder()
    for pattern in _INITIAL_DATA_MARKERS:
        match = pattern.search(html)
        if not match:
            continue
        start = match.end()
        while start < len(html) and html[start].isspace():
            start += 1
        if start >= len(html) or html[start] != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(html, start)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _extract_watch_video_id(node: dict, vm: dict) -> str | None:
    for container in (node, vm):
        if not isinstance(container, dict):
            continue
        on_tap = container.get("onTap")
        if not isinstance(on_tap, dict):
            continue
        vid = (
            (on_tap.get("innertubeCommand") or {})
            .get("watchEndpoint", {})
            .get("videoId")
        )
        if isinstance(vid, str) and vid.strip():
            return vid.strip()
    return None


def extract_cards_from_data(data: dict, *, include_video_id: bool = False) -> list[dict]:
    """遞迴走訪 ytInitialData 擷取 videoAttributeViewModel 音樂卡片。"""
    songs: list[dict] = []

    def walk(node):
        if isinstance(node, dict):
            if "videoAttributeViewModel" in node:
                vm = node["videoAttributeViewModel"]
                if isinstance(vm, dict):
                    title = (vm.get("title") or "").strip()
                    artist = (vm.get("subtitle") or "").strip()
                    album = (
                        (vm.get("secondarySubtitle") or {}).get("content") or ""
                    ).strip() or None
                    if title:
                        item = {
                            "song": title,
                            "artist": artist or "Unknown",
                            "album": album,
                        }
                        if include_video_id:
                            item["yt_video_id"] = _extract_watch_video_id(node, vm)
                        songs.append(item)
            else:
                for v in node.values():
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return songs


def fetch_youtube_cards(
    video_id: str,
    *,
    include_video_id: bool = False,
    timeout: int = 15,
    raise_on_error: bool = False,
) -> list[dict]:
    """抓取 YouTube 影片自帶的「音樂」卡片。

    預設回傳 [{'song', 'artist', 'album'}]，include_video_id=True 時附帶 'yt_video_id'。
    """
    vid = (video_id or "").strip()
    if not _VIDEO_ID_RE.match(vid):
        if raise_on_error:
            raise ValueError(f"無效的 YouTube video_id: {video_id!r}")
        return []

    url = f"https://www.youtube.com/watch?v={vid}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception:
        if raise_on_error:
            raise
        return []

    data = parse_yt_initial_data(html)
    if not data:
        return []
    return extract_cards_from_data(data, include_video_id=include_video_id)


def _cards_cache_path(video_id: str, cache_dir: str | None = None) -> str:
    base = cache_dir if cache_dir is not None else config.get_yt_cache_dir()
    return os.path.join(base, f"{safe_cache_key(video_id)}.json")


def load_cards_cache(video_id: str, cache_dir: str | None = None) -> list[dict] | None:
    try:
        path = _cards_cache_path(video_id, cache_dir)
    except ValueError:
        return None
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else None
    except Exception:
        return None


def save_cards_cache(
    video_id: str, songs: list[dict], cache_dir: str | None = None
) -> None:
    if not songs:
        return  # 沒找到歌的不存，避免暫時性封鎖誤快取空結果
    path = _cards_cache_path(video_id, cache_dir)
    atomic_write_json(path, songs)
