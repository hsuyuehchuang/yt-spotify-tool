"""核心模組離線測試套件（全 mock、臨時 HOME/CWD、清空金鑰環境、零真實網路/API）。

涵蓋：
1. 無硬編碼憑證與統一環境設定（.env / 環境變數 / 缺失憑證立即失敗）
2. 嚴格網址主機驗證與平台/動作解析（五平台 + 惡意仿冒網址）
3. 統一 YouTube 卡片解析、URL 正規化與原子快取
4. Checkpoint 與卡片快取原子寫入（模擬中途中斷不毀損既有檔案 + 防止路徑穿越）
5. ProgressTracker / StepProgressTracker / TerminalProgress 進度與 ETA 計算
6. 非互動 Spotify OAuth（YT_TOOL_WEB=1 + SPOTIFY_TOKEN_CACHE，無授權立即失敗）
7. Spotify 狀態語意（新增 / 已存在 / 找不到 / API 錯誤不誤判為 not_found）
8. Waterfall 錯誤傳遞與免重複查詢
9. Spotify 查詢快取與重複查詢減少量測
10. service.run_job (shazam) 完整流程、事件格式、去重、ACRCloud 開關與 sp=None
11. service.run_job (cards) 完整流程、快取重用與 refresh
12. service.run_job 限流退避、部分結果保留、取消與無效輸入處理
13. service.run_job 阻塞操作移出事件迴圈驗證（事件迴圈心跳不中斷）
14. 各下載與 CLI 腳本在 YT_TOOL_WEB=1 禁止互動、不吃 argv token 與失敗退出碼驗證
15. Tracklist txt / csv 輸出格式驗證
"""

import asyncio
import csv
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import audio_source
import config
import music
import progress
import recognizer
import service
import slicer
import spotify_client
import utils
import youtube_cards
from waterfall import Waterfall

SECRET_ENV_KEYS = (
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "SPOTIPY_REDIRECT_URI",
    "SPOTIFY_TOKEN_CACHE",
    "ACRCLOUD_HOST",
    "ACRCLOUD_ACCESS_KEY",
    "ACRCLOUD_ACCESS_SECRET",
    "YT_TOOL_WEB",
    "SHAZAM_CACHE_DIR",
    "YT_CACHE_DIR",
    "SOUNDCLOUD_ENABLED",
)


def _load_script_module(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, ROOT_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """每個測試一律在臨時 HOME 與臨時 CWD、清空金鑰環境下執行，絕不觸碰真實使用者資料。"""
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "work"
    fake_home.mkdir()
    fake_cwd.mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(fake_cwd)
    for k in SECRET_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)

    return fake_home, fake_cwd


def _clean_subproc_env(home_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home_dir),
        "PYTHONIOENCODING": "utf-8",
    }
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# 1. 無硬編碼憑證與統一環境設定
# ---------------------------------------------------------------------------

def test_no_hardcoded_credentials_and_env_precedence(isolated_env, monkeypatch):
    _, fake_cwd = isolated_env

    assert config.get_spotify_client_id() == ""
    assert config.get_spotify_client_secret() == ""
    assert config.SPOTIFY_CLIENT_ID == ""
    assert config.SPOTIFY_CLIENT_SECRET == ""

    with pytest.raises(spotify_client.SpotifyConfigError):
        spotify_client.get_client()

    # 測試臨時 .env 載入與環境變數優先順序
    env_file = fake_cwd / ".env"
    env_file.write_text(
        "# comment\n"
        "SPOTIFY_CLIENT_ID='from-dotenv-id'\n"
        'SPOTIFY_CLIENT_SECRET="from-dotenv-secret"\n'
        "SPOTIFY_TOKEN_CACHE=custom.cache\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "from-env-id")
    config.load_dotenv(str(env_file))

    assert config.get_spotify_client_id() == "from-env-id"
    assert config.get_spotify_client_secret() == "from-dotenv-secret"
    assert config.get_spotify_token_cache() == "custom.cache"

    # 驗證 .env.example 含統一設定鍵名且無真實密鑰
    example = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "SPOTIFY_CLIENT_ID=",
        "SPOTIFY_CLIENT_SECRET=",
        "SPOTIFY_REDIRECT_URI=",
        "SPOTIFY_TOKEN_CACHE=",
        "ACRCLOUD_HOST=",
        "ACRCLOUD_ACCESS_KEY=",
        "ACRCLOUD_ACCESS_SECRET=",
    ):
        assert key in example


# ---------------------------------------------------------------------------
# 2. 嚴格網址主機驗證與平台/動作解析
# ---------------------------------------------------------------------------

def test_strict_url_host_validation_and_actions():
    valid_cases = [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
        ("https://m.youtube.com/playlist?list=PL123", "youtube"),
        ("https://music.youtube.com/watch?v=abc123", "youtube"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
        ("https://open.spotify.com/playlist/abc123", "spotify"),
        ("https://spotify.com/track/xyz", "spotify"),
        ("https://artist.bandcamp.com/album/sample", "bandcamp"),
        ("https://bandcamp.com/discover", "bandcamp"),
        ("https://soundcloud.com/artist/track", "soundcloud"),
        ("https://on.soundcloud.com/abc", "soundcloud"),
        ("https://www.instagram.com/reel/abc/", "instagram"),
        ("https://instagram.com/p/abc/", "instagram"),
    ]
    for url, expected in valid_cases:
        assert music.detect_platform(url) == expected

    invalid_cases = [
        "",
        "   ",
        "not-a-url",
        "https://evil.test/?q=youtube.com",
        "https://evil.test/spotify.com/playlist/1",
        "https://youtube.com.evil.test/watch?v=1",
        "https://spotify.com.evil.test/playlist/1",
        "https://bandcamp.com.evil.test/album/1",
        "https://soundcloud.com.evil.test/a/b",
        "https://instagram.com.evil.test/reel/1",
        "https://notyoutu.be/abc",
        "https://youtube.com@evil.test/watch?v=1",
        "https://user:pass@youtube.com/watch?v=1",
        "javascript:youtube.com",
        "file:///tmp/youtube.com",
        "ftp://youtube.com/watch?v=1",
        "https://youtube.com/watch?v=1\n--inject",
        "https://[invalid-host",
    ]
    for bad in invalid_cases:
        assert music.detect_platform(bad) is None, f"應拒絕無效網址: {bad!r}"

    # 介面約定：download 支援五平台，scrape_download / cards / shazam 僅限 YouTube
    assert music.resolve_url("https://youtu.be/abc") == {
        "platform": "youtube",
        "actions": ["download", "scrape_download", "cards", "shazam"],
    }
    for url, plat in [
        ("https://open.spotify.com/playlist/1", "spotify"),
        ("https://a.bandcamp.com/album/1", "bandcamp"),
        ("https://soundcloud.com/a/b", "soundcloud"),
        ("https://www.instagram.com/reel/1/", "instagram"),
    ]:
        assert music.resolve_url(url) == {"platform": plat, "actions": ["download"]}
        assert music.build_command(url, "download") is not None
        for yt_only in ("scrape_download", "cards", "shazam"):
            assert music.build_command(url, yt_only) is None

    assert music.resolve_url("https://evil.test/?youtube.com") == {
        "platform": None,
        "actions": [],
    }


# ---------------------------------------------------------------------------
# 3. 統一 YouTube 卡片解析與 URL 正規化
# ---------------------------------------------------------------------------

def test_youtube_cards_normalization_and_parsing():
    # URL 正規化
    assert (
        youtube_cards.normalize_youtube_url(
            "https://www.youtube.com/watch?v=abc123&list=PL_TEST_1&index=2"
        )
        == "https://www.youtube.com/playlist?list=PL_TEST_1"
    )
    assert (
        youtube_cards.normalize_youtube_url("https://youtu.be/abc123?list=PL_TEST_2")
        == "https://www.youtube.com/playlist?list=PL_TEST_2"
    )
    plain = "https://www.youtube.com/watch?v=abc123"
    assert youtube_cards.normalize_youtube_url(plain) == plain
    # 非 YouTube 網址不應被改寫
    non_yt = "https://evil.test/watch?v=1&list=PL999"
    assert youtube_cards.normalize_youtube_url(non_yt) == non_yt
    assert audio_source.normalize_url(
        "https://www.youtube.com/watch?v=abc&list=PL777"
    ) == "https://www.youtube.com/playlist?list=PL777"

    # ytInitialData JSON 解析（含字串內出現 ';</script>' 的邊界情況）
    payload = {
        "contents": {
            "cards": [
                {
                    "onTap": {
                        "innertubeCommand": {
                            "watchEndpoint": {"videoId": "directVid99"}
                        }
                    },
                    "videoAttributeViewModel": {
                        "title": "Groove ;</script> Night",
                        "subtitle": "DJ Alpha",
                        "secondarySubtitle": {"content": "Night EP"},
                    },
                },
                {
                    "videoAttributeViewModel": {
                        "title": "Silent Cut",
                        "subtitle": "",
                    }
                },
            ]
        }
    }
    html = f"<html><script>var ytInitialData = {json.dumps(payload)};</script></html>"
    parsed = youtube_cards.parse_yt_initial_data(html)
    assert parsed is not None

    cards_basic = youtube_cards.extract_cards_from_data(parsed, include_video_id=False)
    assert cards_basic == [
        {"song": "Groove ;</script> Night", "artist": "DJ Alpha", "album": "Night EP"},
        {"song": "Silent Cut", "artist": "Unknown", "album": None},
    ]

    cards_with_id = youtube_cards.extract_cards_from_data(parsed, include_video_id=True)
    assert cards_with_id[0]["yt_video_id"] == "directVid99"
    assert cards_with_id[1]["yt_video_id"] is None


# ---------------------------------------------------------------------------
# 4. Checkpoint 與卡片快取原子寫入 + 路徑穿越防護
# ---------------------------------------------------------------------------

def test_atomic_checkpoint_and_cache_preserves_existing_on_failure(isolated_env, monkeypatch):
    _, fake_cwd = isolated_env
    cache_dir = fake_cwd / "shazam_cache"
    monkeypatch.setenv("SHAZAM_CACHE_DIR", str(cache_dir))

    initial = [{"song": "First Song", "artist": "Artist 1", "pos": 12.0}]
    recognizer.save_checkpoint("vid_atomic", initial)
    assert recognizer.load_checkpoint("vid_atomic") == initial
    # 不得殘留 .tmp 暫存檔
    assert [p.name for p in cache_dir.iterdir()] == ["vid_atomic.json"]

    # 空結果不覆蓋既有 checkpoint
    recognizer.save_checkpoint("vid_atomic", [])
    assert recognizer.load_checkpoint("vid_atomic") == initial

    # 模擬寫入中斷（os.replace 失敗）：既有檔案必須完整保留且清理暫存檔
    updated = [{"song": "New Song", "artist": "Artist 2", "pos": 24.0}]
    with patch.object(utils.os, "replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            recognizer.save_checkpoint("vid_atomic", updated)

    assert recognizer.load_checkpoint("vid_atomic") == initial
    assert [p.name for p in cache_dir.iterdir()] == ["vid_atomic.json"]

    # 路徑穿越字元不得寫出 cache_dir 之外
    recognizer.save_checkpoint("../../escape", initial)
    assert not (fake_cwd.parent / "escape.json").exists()
    assert recognizer.load_checkpoint("../../escape") == initial


# ---------------------------------------------------------------------------
# 5. 共用進度計算（ProgressTracker / StepProgressTracker）
# ---------------------------------------------------------------------------

def test_progress_tracker_pct_hits_and_eta():
    now = [100.0]

    def fake_clock():
        return now[0]

    tracker = progress.ProgressTracker(duration=120.0, clock=fake_clock)

    # 剛起步（pct <= 2%），eta 必須為 None
    ev0 = tracker.update(0.0, None)
    assert ev0["type"] == "progress"
    assert ev0["pct"] == 0.0
    assert ev0["hits"] == 0
    assert ev0["eta"] is None

    # 經過 30 秒掃到一半（60s / 120s），pct=50.0，預估剩餘 30.0 秒
    now[0] = 130.0
    tracker.record_hit(30.0, {"song": "A", "artist": "B"})
    ev1 = tracker.update(60.0, {"title": "A"})
    assert ev1["pct"] == 50.0
    assert ev1["hits"] == 1
    assert ev1["eta"] == 30.0

    # 完成時 pct=100.0，eta=0.0
    done_ev = tracker.complete()
    assert done_ev["pct"] == 100.0
    assert done_ev["eta"] == 0.0

    # 多步驟（cards）進度
    step = progress.StepProgressTracker(total_steps=4, clock=fake_clock)
    now[0] = 140.0
    sev = step.advance(2, hits=5)
    assert sev == {"type": "progress", "pct": 50.0, "hits": 5, "eta": 10.0}
    assert step.advance(4, hits=9)["pct"] == 100.0


# ---------------------------------------------------------------------------
# 6. Web 非互動 Spotify OAuth（SPOTIFY_TOKEN_CACHE + YT_TOOL_WEB=1）
# ---------------------------------------------------------------------------

def test_web_mode_spotify_auth_uses_token_cache_and_forbids_interactive(isolated_env, monkeypatch):
    _, fake_cwd = isolated_env
    cache_file = fake_cwd / "web-token.cache"
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "dummy-client-id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "dummy-client-secret")
    monkeypatch.setenv("SPOTIFY_TOKEN_CACHE", str(cache_file))
    monkeypatch.setenv("YT_TOOL_WEB", "1")

    # 尚無快取 token：立即失敗，不得呼喚 input() 或開瀏覽器
    with patch("builtins.input", side_effect=AssertionError("禁止呼叫 input()")), \
         patch("webbrowser.open", side_effect=AssertionError("禁止開啟瀏覽器")):
        assert spotify_client.has_valid_token() is False
        assert spotify_client.get_authorized_client() is None
        with pytest.raises(spotify_client.SpotifyAuthError):
            spotify_client.get_client()

    # NonInteractiveSpotifyOAuth 永遠禁止 get_auth_response
    oauth = spotify_client.create_oauth(non_interactive=True)
    assert isinstance(oauth, spotify_client.NonInteractiveSpotifyOAuth)
    with pytest.raises(spotify_client.SpotifyAuthError):
        oauth.get_auth_response()

    # 寫入未過期的有效快取 token：可非互動取得已授權 client
    token_payload = {
        "access_token": "mock-access-token",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": config.SPOTIFY_SCOPE_WRITE,
        "expires_at": int(time.time()) + 3600,
        "refresh_token": "mock-refresh-token",
    }
    cache_file.write_text(json.dumps(token_payload), encoding="utf-8")

    with patch("builtins.input", side_effect=AssertionError("禁止呼叫 input()")), \
         patch("webbrowser.open", side_effect=AssertionError("禁止開啟瀏覽器")):
        assert spotify_client.has_valid_token() is True
        sp = spotify_client.get_client()
        assert sp is not None


# ---------------------------------------------------------------------------
# 7. Spotify 狀態語意（已存在 / 新增 / 找不到 / API 錯誤）
# ---------------------------------------------------------------------------

def test_spotify_status_semantics_added_existing_not_found_and_error(isolated_env):
    _, fake_cwd = isolated_env
    tracklist = fake_cwd / "list.txt"

    sp = MagicMock()
    sp.playlist_add_items = MagicMock()

    def fake_search(q, type="track", limit=5):
        ql = q.lower()
        if "broken" in ql:
            raise RuntimeError("HTTP 503 Service Unavailable")
        if "existing" in ql:
            return {"tracks": {"items": [{"name": "Existing Song", "artists": [{"name": "Band A"}], "uri": "spotify:track:exist1"}]}}
        if "fresh" in ql:
            return {"tracks": {"items": [{"name": "Fresh Song", "artists": [{"name": "Band B"}], "uri": "spotify:track:fresh1"}]}}
        if "failadd" in ql:
            return {"tracks": {"items": [{"name": "FailAdd Song", "artists": [{"name": "Band C"}], "uri": "spotify:track:failadd1"}]}}
        return {"tracks": {"items": []}}

    sp.search.side_effect = fake_search

    def fake_add(playlist_id, uris):
        if "spotify:track:failadd1" in uris:
            raise RuntimeError("HTTP 429 rate limited")

    sp.playlist_add_items.side_effect = fake_add

    wf = Waterfall(sp, enable_ytmusic=False, enable_soundcloud=False)
    sink = service.TrackSink(
        tracklist_path=str(tracklist),
        sp=sp,
        wf=wf,
        playlist_id="pl_1",
        existing={"spotify:track:exist1"},
    )

    r_exist = sink.handle({"song": "Existing Song", "artist": "Band A", "pos": 10.0, "source": "Shazam"})
    r_fresh = sink.handle({"song": "Fresh Song", "artist": "Band B", "pos": 20.0, "source": "Shazam"})
    r_miss = sink.handle({"song": "Unknown Tune", "artist": "Nobody", "pos": 30.0, "source": "Shazam"})
    r_err_search = sink.handle({"song": "Broken Song", "artist": "Band X", "pos": 40.0, "source": "Shazam"})
    r_err_add = sink.handle({"song": "FailAdd Song", "artist": "Band C", "pos": 50.0, "source": "Shazam"})
    # 重複歌曲應被去重忽略
    r_dup = sink.handle({"song": "Fresh Song (Radio Edit)", "artist": "Band B", "pos": 60.0, "source": "Shazam"})

    assert r_exist["status"] == "already_exists"
    assert r_exist["uri"] == "spotify:track:exist1"
    assert r_fresh["status"] == "spotify"
    assert r_miss["status"] == "not_found"
    assert r_err_search["status"] == "spotify_error"  # 不可誤判為 not_found
    assert r_err_add["status"] == "spotify_error"
    assert r_dup is None

    # 統計正確區分新增、已存在、找不到、錯誤
    assert sink.added == 1
    assert sink.already_exists == 1
    assert sink.not_found == 1
    assert sink.errors == 2

    # 已存在的曲目絕不重複呼叫 playlist_add_items
    called_uris = [call.args[1][0] for call in sp.playlist_add_items.call_args_list]
    assert "spotify:track:exist1" not in called_uris
    assert "spotify:track:fresh1" in called_uris

    # 即使 Spotify 發生錯誤，tracklist 仍完整記下所有歌名
    content = tracklist.read_text(encoding="utf-8")
    assert "Existing Song - Band A  [已在清單]" in content
    assert "Broken Song - Band X  [Spotify 失敗(已記名)]" in content
    assert "FailAdd Song - Band C  [Spotify 失敗(已記名)]" in content


# ---------------------------------------------------------------------------
# 8. Waterfall 錯誤不誤快取 + YT Music 相同正規化名稱免重複重查
# ---------------------------------------------------------------------------

def test_waterfall_error_not_cached_and_skips_redundant_requery():
    sp = MagicMock()
    calls = {"n": 0}

    def flaky_search(q, type="track", limit=5):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("temporary failure")
        if "midnight" in q.lower():
            return {"tracks": {"items": [{"name": "Midnight", "artists": [{"name": "DJ One"}], "uri": "spotify:track:m1"}]}}
        return {"tracks": {"items": []}}

    sp.search.side_effect = flaky_search
    wf = Waterfall(sp, enable_ytmusic=True, enable_soundcloud=False)

    # 第一次暫時失敗 -> 回 spotify_error，且不快取該錯誤
    first = wf.search("Midnight", "DJ One")
    assert first["status"] == "spotify_error"

    # 第二次恢復正常 -> 成功找到
    second = wf.search("Midnight", "DJ One")
    assert second["status"] == "spotify"
    assert second["uri"] == "spotify:track:m1"

    # Level 1 找不到、Level 2 YT Music 回相同正規化名稱時，不重複重打 Spotify
    sp_miss = MagicMock()
    sp_miss.search.return_value = {"tracks": {"items": []}}
    wf2 = Waterfall(sp_miss, enable_ytmusic=True, enable_soundcloud=False)
    wf2._ytmusic_meta = MagicMock(return_value=("Ghost Track (Remix)", "Ghost Artist"))

    res = wf2.search("Ghost Track", "Ghost Artist")
    assert res["status"] == "not_found"
    assert res["exists_on"] == ["ytmusic"]
    # 因為 normalize("Ghost Track (Remix)") == normalize("Ghost Track")，不再重查 Spotify
    assert sp_miss.search.call_count <= 4


# ---------------------------------------------------------------------------
# 9. Spotify 查詢快取與重複查詢改善量測
# ---------------------------------------------------------------------------

def test_spotify_search_cache_measures_duplicate_query_reduction():
    catalog = {
        "solar flare": {"name": "Solar Flare", "artists": [{"name": "Nova"}], "uri": "spotify:track:t1"},
        "velvet bass": {"name": "Velvet Bass", "artists": [{"name": "Koda"}], "uri": "spotify:track:t2"},
        "night bus": {"name": "Night Bus", "artists": [{"name": "Mina"}], "uri": "spotify:track:t3"},
        "echoes": {"name": "Echoes", "artists": [{"name": "Ryo"}], "uri": "spotify:track:t4"},
    }

    # 20 筆查詢：包含重複曲目、不同版本後綴 (Radio Edit / Remix / Mix) 與查無此曲的重複查詢
    workload = [
        ("Solar Flare", "Nova"),
        ("Solar Flare (Radio Edit)", "Nova"),
        ("Solar Flare [Remix]", "Nova"),
        ("Velvet Bass", "Koda"),
        ("Velvet Bass - Instrumental", "Koda"),
        ("Night Bus", "Mina"),
        ("Night Bus (Edit)", "Mina"),
        ("Echoes", "Ryo"),
        ("Unreleased ID", "Unknown DJ"),
        ("Unreleased ID (Mix)", "Unknown DJ"),
    ] * 2  # 20 次查詢，實際僅 5 首獨立正規化曲目

    def make_mock_sp():
        sp = MagicMock()

        def fake_search(q, type="track", limit=5):
            ql = q.lower()
            # 僅純文字/正規化查詢命中（模擬實務需跑 1~2 輪查詢，未命中跑 3~4 輪）
            if ql.startswith("track:"):
                return {"tracks": {"items": []}}
            for title_key, item in catalog.items():
                if title_key in ql:
                    return {"tracks": {"items": [item]}}
            return {"tracks": {"items": []}}

        sp.search.side_effect = fake_search
        return sp

    # Baseline：每次查都給全新的空快取（等同無快取）
    sp_uncached = make_mock_sp()
    uncached_uris = []
    for song, artist in workload:
        fresh_cache = spotify_client.SpotifySearchCache()
        matched = spotify_client.search_track(sp_uncached, song, artist, cache=fresh_cache)
        uncached_uris.append(matched["uri"] if matched else None)
    uncached_calls = sp_uncached.search.call_count

    # Optimized：共用同一個 client 快取
    sp_cached = make_mock_sp()
    shared_cache = spotify_client.get_search_cache(sp_cached)
    cached_uris = []
    for song, artist in workload:
        matched = spotify_client.search_track(sp_cached, song, artist)
        cached_uris.append(matched["uri"] if matched else None)
    cached_calls = sp_cached.search.call_count
    stats = shared_cache.stats()

    # 結果完全一致
    assert cached_uris == uncached_uris
    # 量測重複查詢改善：API 呼叫次數減少超過 70%
    reduction_pct = (uncached_calls - cached_calls) / uncached_calls * 100.0
    assert uncached_calls >= 40
    assert cached_calls < uncached_calls
    assert reduction_pct >= 70.0, f"期望重複查詢減少 >=70%，實測 {reduction_pct:.1f}% ({uncached_calls} -> {cached_calls})"
    assert stats["track_hits"] == 15
    assert stats["api_calls"] == cached_calls


# ---------------------------------------------------------------------------
# 10. service.run_job (shazam) 端對端非同步流程、事件格式與 ACRCloud 開關
# ---------------------------------------------------------------------------

def test_service_run_job_shazam_events_dedup_and_acrcloud_flag(isolated_env, monkeypatch):
    _, fake_cwd = isolated_env
    audio_file = fake_cwd / "sample.m4a"
    audio_file.write_bytes(b"fake-audio")

    events: list[dict] = []

    def emit(ev: dict):
        events.append(ev)

    sp = MagicMock()
    sp.me.return_value = {"id": "user123"}
    sp.current_user_playlists.return_value = {"items": [], "next": None}
    sp._post.return_value = {
        "id": "pl_new",
        "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_new"},
    }
    sp.playlist_items.return_value = {
        "items": [{"item": {"uri": "spotify:track:card_exist"}}],
        "next": None,
    }

    def fake_sp_search(q, type="track", limit=5):
        ql = q.lower()
        if "card track" in ql:
            return {"tracks": {"items": [{"name": "Card Track", "artists": [{"name": "Card Artist"}], "uri": "spotify:track:card_exist"}]}}
        if "scanned track" in ql:
            return {"tracks": {"items": [{"name": "Scanned Track", "artists": [{"name": "DJ Scan"}], "uri": "spotify:track:scan1"}]}}
        return {"tracks": {"items": []}}

    sp.search.side_effect = fake_sp_search

    async def fake_shazam_recognize(self, data):
        if data == b"win-0":
            # 與 YouTube 卡片重複 -> 應去重不重複發送
            return {"track_id": "s0", "title": "Card Track", "artist": "Card Artist", "source": "Shazam"}
        if data == b"win-30":
            return {"track_id": "s1", "title": "Scanned Track", "artist": "DJ Scan", "source": "Shazam"}
        return None

    created_engines: list[str] = []

    orig_build = service.build_recognizer

    def spy_build(*, enable_acrcloud=False, log_fn=None):
        chain = orig_build(enable_acrcloud=enable_acrcloud, log_fn=log_fn)
        created_engines.extend(e.name for e in chain.engines)
        return chain

    monkeypatch.setenv("ACRCLOUD_HOST", "acr.test")
    monkeypatch.setenv("ACRCLOUD_ACCESS_KEY", "k")
    monkeypatch.setenv("ACRCLOUD_ACCESS_SECRET", "s")

    with patch.object(audio_source, "parse_playlist", return_value=("Mix Title", [{"id": "vid1", "title": "Mix 1"}])), \
         patch.object(audio_source, "fetch_youtube_cards", return_value=[{"song": "Card Track", "artist": "Card Artist", "album": None}]), \
         patch.object(audio_source, "download_audio", return_value=str(audio_file)), \
         patch.object(slicer, "probe_duration", return_value=75.0), \
         patch.object(slicer, "cut", side_effect=lambda p, st, dur: f"win-{int(st)}".encode()), \
         patch.object(recognizer.ShazamRecognizer, "recognize", fake_shazam_recognize), \
         patch.object(service, "build_recognizer", spy_build):
        result = asyncio.run(
            service.run_job(
                "https://www.youtube.com/watch?v=vid1",
                "shazam",
                "My Mix",
                emit,
                sp=sp,
                fine=False,
                refresh=False,
                acrcloud=False,
            )
        )

    assert result["status"] == "completed"
    assert result["playlist_url"] == "https://open.spotify.com/playlist/pl_new"
    assert len(result["songs"]) == 2
    by_song = {s["song"]: s for s in result["songs"]}
    assert by_song["Card Track"]["status"] == "already_exists"
    assert by_song["Scanned Track"]["status"] == "spotify"
    assert by_song["Scanned Track"]["uri"] == "spotify:track:scan1"
    assert by_song["Scanned Track"]["pos"] == 30.0

    # acrcloud=False 即使有環境變數也不應啟用 ACRCloud
    assert created_engines == ["Shazam"]

    # 驗證 emit 事件格式符合介面約定
    progress_events = [e for e in events if e["type"] == "progress"]
    song_events = [e for e in events if e["type"] == "song"]
    log_events = [e for e in events if e["type"] == "log"]
    assert progress_events and song_events and log_events
    assert len(song_events) == 2
    for pe in progress_events:
        assert 0.0 <= pe["pct"] <= 100.0
        assert isinstance(pe["hits"], int)
        assert pe["eta"] is None or pe["eta"] >= 0.0
    for se in song_events:
        for field in ("song", "artist", "pos", "status", "uri"):
            assert field in se
    for le in log_events:
        assert isinstance(le["message"], str)

    # 確認 acrcloud=True 時會啟用 ACRCloudEngine
    chain_with_acr = service.build_recognizer(enable_acrcloud=True)
    assert [e.name for e in chain_with_acr.engines] == ["Shazam", "ACRCloud"]


# ---------------------------------------------------------------------------
# 11. service.run_job (cards) 流程、sp=None 與快取重用
# ---------------------------------------------------------------------------

def test_service_run_job_cards_no_spotify_and_cache_reuse(isolated_env):
    events = []
    fetch_mock = MagicMock(
        side_effect=[
            [{"song": "Track One", "artist": "Artist A", "album": None}],
            [
                {"song": "Track One", "artist": "Artist A", "album": None},  # 跨片重複
                {"song": "Track Two", "artist": "Artist B", "album": None},
            ],
        ]
    )

    async def no_sleep(_sec):
        return None

    with patch.object(
        audio_source,
        "parse_playlist",
        return_value=("PL Cards", [{"id": "v1", "title": "V1"}, {"id": "v2", "title": "V2"}]),
    ), patch.object(youtube_cards, "fetch_youtube_cards", fetch_mock), \
       patch.object(service.asyncio, "sleep", no_sleep):
        res1 = asyncio.run(
            service.run_job(
                "https://www.youtube.com/playlist?list=PL1",
                "cards",
                None,
                events.append,
                sp=None,
                refresh=False,
            )
        )
        assert res1["status"] == "completed"
        assert res1["playlist_url"] is None
        assert len(res1["songs"]) == 2
        assert all(s["status"] == "recognized" and s["uri"] is None for s in res1["songs"])
        assert fetch_mock.call_count == 2

        # 第二次不帶 refresh -> 命中原子卡片快取，不再呼叫 fetch_youtube_cards
        res2 = asyncio.run(
            service.run_job(
                "https://www.youtube.com/playlist?list=PL1",
                "cards",
                None,
                events.append,
                sp=None,
                refresh=False,
            )
        )
        assert res2["status"] == "completed"
        assert len(res2["songs"]) == 2
        assert fetch_mock.call_count == 2


# ---------------------------------------------------------------------------
# 12. service.run_job 限流退避、部分結果保留、取消與錯誤輸入
# ---------------------------------------------------------------------------

def test_service_run_job_partial_on_rate_limit_and_cancel(isolated_env):
    _, fake_cwd = isolated_env
    audio_file = fake_cwd / "mix.m4a"
    audio_file.write_bytes(b"audio")

    sleeps: list[float] = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    call_idx = {"n": 0}

    async def blocking_recognize(self, data):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return {"track_id": "t1", "title": "Saved Before Block", "artist": "DJ Ok", "source": "Shazam"}
        raise recognizer.RecognitionBlocked(reason="Shazam: 429 Too Many Requests")

    with patch.object(
        audio_source,
        "parse_playlist",
        return_value=("PL", [{"id": "vb1", "title": "V1"}, {"id": "vb2", "title": "V2"}]),
    ), patch.object(audio_source, "fetch_youtube_cards", return_value=[]), \
       patch.object(audio_source, "download_audio", return_value=str(audio_file)), \
       patch.object(slicer, "probe_duration", return_value=90.0), \
       patch.object(slicer, "cut", return_value=b"wav"), \
       patch.object(recognizer.ShazamRecognizer, "recognize", blocking_recognize), \
       patch.object(service.asyncio, "sleep", fake_sleep):
        res = asyncio.run(
            service.run_job(
                "https://www.youtube.com/playlist?list=PLblock",
                "shazam",
                "Block Test",
                lambda e: None,
                sp=None,
            )
        )

    assert res["status"] == "partial"
    assert [s["song"] for s in res["songs"]] == ["Saved Before Block"]
    assert sleeps == [service.COOLDOWN_SEC]

    # 取消事件應立即停止並保留已辨識歌曲
    cancel = asyncio.Event()

    async def recognize_then_cancel(self, data):
        cancel.set()
        return {"track_id": "c1", "title": "Before Cancel", "artist": "DJ C", "source": "Shazam"}

    with patch.object(
        audio_source,
        "parse_playlist",
        return_value=("PL", [{"id": "vc1", "title": "VC1"}]),
    ), patch.object(audio_source, "fetch_youtube_cards", return_value=[]), \
       patch.object(audio_source, "download_audio", return_value=str(audio_file)), \
       patch.object(slicer, "probe_duration", return_value=120.0), \
       patch.object(slicer, "cut", return_value=b"wav"), \
       patch.object(recognizer.ShazamRecognizer, "recognize", recognize_then_cancel):
        res_cancel = asyncio.run(
            service.run_job(
                "https://www.youtube.com/watch?v=vc1",
                "shazam",
                "Cancel Test",
                lambda e: None,
                sp=None,
                cancel_event=cancel,
            )
        )
    assert res_cancel["status"] == "partial"
    assert [s["song"] for s in res_cancel["songs"]] == ["Before Cancel"]

    # 無效 URL 與無效 action
    bad_url_res = asyncio.run(
        service.run_job("https://evil.test/?youtube.com", "cards", None, lambda e: None)
    )
    assert bad_url_res["status"] == "failed"
    with pytest.raises(ValueError):
        asyncio.run(service.run_job("https://youtu.be/abc", "download", None, lambda e: None))


# ---------------------------------------------------------------------------
# 13. 阻塞操作移出事件迴圈驗證
# ---------------------------------------------------------------------------

def test_service_offloads_blocking_calls_from_event_loop(isolated_env):
    _, fake_cwd = isolated_env
    audio_file = fake_cwd / "slow.m4a"
    audio_file.write_bytes(b"audio")

    def slow_download(vid, dest):
        time.sleep(0.06)
        return str(audio_file)

    def slow_cut(path, start, dur):
        time.sleep(0.06)
        return b"wav"

    async def fast_recognize(self, data):
        return {"track_id": "x1", "title": "Async Track", "artist": "Loop Safe", "source": "Shazam"}

    async def run_with_heartbeat():
        ticks = 0
        stop = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        hb = asyncio.create_task(heartbeat())
        try:
            with patch.object(audio_source, "parse_playlist", return_value=("T", [{"id": "v1", "title": "V1"}])), \
                 patch.object(audio_source, "fetch_youtube_cards", return_value=[]), \
                 patch.object(audio_source, "download_audio", side_effect=slow_download), \
                 patch.object(slicer, "probe_duration", return_value=20.0), \
                 patch.object(slicer, "cut", side_effect=slow_cut), \
                 patch.object(recognizer.ShazamRecognizer, "recognize", fast_recognize):
                res = await service.run_job(
                    "https://www.youtube.com/watch?v=v1",
                    "shazam",
                    "Loop Test",
                    lambda e: None,
                    sp=None,
                )
        finally:
            stop.set()
            await hb
        return res, ticks

    res, ticks = asyncio.run(run_with_heartbeat())
    assert res["status"] == "completed"
    # 兩次 60ms 同步阻塞呼叫期間（共 ~120ms），若移出事件迴圈，10ms 心跳必能跳動多次
    assert ticks >= 4, f"事件迴圈疑似被阻塞，心跳僅執行 {ticks} 次"


# ---------------------------------------------------------------------------
# 14. 下載與 CLI 子程序在 YT_TOOL_WEB=1 禁止互動 + 退出碼反映失敗
# ---------------------------------------------------------------------------

def test_cli_subprocesses_web_mode_non_interactive_and_failure_exit_codes(isolated_env):
    fake_home, fake_cwd = isolated_env
    web_env = _clean_subproc_env(fake_home, {"YT_TOOL_WEB": "1"})

    # 無參數時所有支援互動模式的腳本在 YT_TOOL_WEB=1 皆必須立刻以非零碼退出（不可卡在 input）
    no_arg_scripts = [
        ["spotify-to-mp3.py"],
        ["yt-to-mp3.py"],
        ["bandcamp-to-mp3.py"],
        ["soundcloud-to-mp3.py"],
        ["instagram-to-mp3.py"],
        ["yt-to-spotify.py"],
        ["shazam_pipeline.py"],
        ["music.py"],
    ]
    for cmd_args in no_arg_scripts:
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / cmd_args[0]), *cmd_args[1:]],
            cwd=str(fake_cwd),
            env=web_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode != 0, f"{cmd_args} 在 YT_TOOL_WEB=1 無參數應回非零退出碼"

    # spotify-to-mp3.py 在 YT_TOOL_WEB=1 有憑證但無有效 SPOTIFY_TOKEN_CACHE -> 立即失敗
    sp_web_env = _clean_subproc_env(
        fake_home,
        {
            "YT_TOOL_WEB": "1",
            "SPOTIFY_CLIENT_ID": "dummy-id",
            "SPOTIFY_CLIENT_SECRET": "dummy-secret",
            "SPOTIFY_TOKEN_CACHE": str(fake_cwd / "missing-token.cache"),
        },
    )
    proc_sp = subprocess.run(
        [sys.executable, str(ROOT_DIR / "spotify-to-mp3.py"), "https://open.spotify.com/playlist/abc123"],
        cwd=str(fake_cwd),
        env=sp_web_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_sp.returncode != 0
    assert "授權" in (proc_sp.stdout + proc_sp.stderr)

    # 惡意仿冒網址在各下載腳本非互動模式一律回傳非零退出碼
    spoof_cases = [
        ["yt-to-mp3.py", "download", "https://evil.test/?youtube.com"],
        ["bandcamp-to-mp3.py", "https://bandcamp.com.evil.test/album/x"],
        ["bandcamp-to-mp3.py", "https://www.youtube.com/watch?v=1&list=PL123"],
        ["soundcloud-to-mp3.py", "https://soundcloud.com.evil.test/a/b"],
        ["instagram-to-mp3.py", "https://instagram.com.evil.test/reel/x"],
        ["yt-to-spotify.py", "https://youtube.com.evil.test/watch?v=1"],
    ]
    for cmd_args in spoof_cases:
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / cmd_args[0]), *cmd_args[1:]],
            cwd=str(fake_cwd),
            env=web_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode != 0, f"仿冒/不支援網址應以非零碼退出: {cmd_args}"


def test_download_scripts_return_nonzero_when_yt_dlp_fails(isolated_env):
    bandcamp = _load_script_module("bandcamp-to-mp3.py", "test_bandcamp_mod")
    soundcloud = _load_script_module("soundcloud-to-mp3.py", "test_soundcloud_mod")
    yt_mp3 = _load_script_module("yt-to-mp3.py", "test_yt_mp3_mod")

    with patch.object(bandcamp.yt_dlp, "YoutubeDL") as ydl:
        ydl.return_value.__enter__.return_value.extract_info.return_value = None
        assert bandcamp.main(["https://artist.bandcamp.com/album/a"]) == 1

    with patch.object(soundcloud.yt_dlp, "YoutubeDL") as ydl:
        ydl.return_value.__enter__.return_value.extract_info.return_value = None
        assert soundcloud.main(["https://soundcloud.com/artist/track"]) == 1

    with patch.object(yt_mp3.yt_dlp, "YoutubeDL") as ydl:
        ydl.return_value.__enter__.return_value.extract_info.return_value = None
        assert yt_mp3.main(["download", "https://www.youtube.com/watch?v=abc"]) == 1
        assert yt_mp3.main(["scrape", "https://www.youtube.com/watch?v=abc"]) == 1


# ---------------------------------------------------------------------------
# 15. Tracklist TXT / CSV 輸出格式
# ---------------------------------------------------------------------------

def test_tracklist_txt_and_csv_formatting():
    songs = [
        {
            "pos": 65.0,
            "song": 'Track, "One"',
            "artist": "DJ A",
            "status": "spotify",
            "uri": "spotify:track:111",
            "source": "Shazam",
        },
        {
            "pos": None,
            "song": "Card Song",
            "artist": "Artist B",
            "status": "already_exists",
            "uri": "spotify:track:222",
            "source": "YouTube卡片",
        },
    ]
    txt = service.format_tracklist_txt(songs, playlist_name="Demo Set")
    assert "# Demo Set" in txt
    assert '01:05  Track, "One" - DJ A  [已加入]（Shazam）  spotify:track:111' in txt
    assert "--:--  Card Song - Artist B  [已在清單]（YouTube卡片）  spotify:track:222" in txt

    csv_text = service.format_tracklist_csv(songs)
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[0] == ["pos", "song", "artist", "status", "uri", "source"]
    assert rows[1] == ["01:05", 'Track, "One"', "DJ A", "spotify", "spotify:track:111", "Shazam"]
    assert rows[2] == ["--:--", "Card Song", "Artist B", "already_exists", "spotify:track:222", "YouTube卡片"]
