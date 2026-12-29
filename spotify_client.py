"""可被 import 的 Spotify 模組。

提供：
- 統一環境設定與 OAuth（支援 SPOTIFY_TOKEN_CACHE 與非互動模式 YT_TOOL_WEB=1）
- 雙層查詢快取（track 層 + query 層，減少重複 API 查詢）
- 搜尋 / 建立清單 / URI 去重 / 精確區分「新增 / 已存在 / 找不到 / 錯誤」狀態
"""

import threading
import weakref

import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth

import config
from utils import artist_matches, normalize, title_matches


class SpotifyAuthError(RuntimeError):
    """Spotify 尚未授權或授權失敗（非互動模式禁止開啟瀏覽器或等待輸入）。"""


class SpotifyConfigError(SpotifyAuthError):
    """缺少 Spotify API 環境變數設定。"""


class NonInteractiveSpotifyOAuth(SpotifyOAuth):
    """非互動 OAuth：永遠不開瀏覽器、永遠不呼喚 input()，無快取 token 立即失敗。"""

    def __init__(self, *args, **kwargs):
        kwargs["open_browser"] = False
        super().__init__(*args, **kwargs)

    def get_auth_response(self, open_browser=None):
        raise SpotifyAuthError("Spotify 尚未授權（非互動模式禁止互動 OAuth 登入）。")


def _validate_cached_token(auth_manager) -> dict | None:
    """檢查並（必要時）刷新快取 token，不觸發互動登入。"""
    cache_handler = getattr(auth_manager, "cache_handler", None)
    validate = getattr(auth_manager, "validate_token", None)
    if cache_handler is not None and callable(validate):
        raw = cache_handler.get_cached_token()
        if not raw:
            return None
        return validate(raw)
    get_cached = getattr(auth_manager, "get_cached_token", None)
    if callable(get_cached):
        return get_cached()
    return None


def create_oauth(
    scope: str = config.SPOTIFY_SCOPE_WRITE,
    *,
    cache_path: str | None = None,
    open_browser: bool | None = None,
    non_interactive: bool | None = None,
    oauth_cls=None,
) -> SpotifyOAuth:
    """依環境變數建立 SpotifyOAuth 物件。缺少憑證立即丟出 SpotifyConfigError。"""
    client_id = config.get_spotify_client_id()
    client_secret = config.get_spotify_client_secret()
    redirect_uri = config.get_spotify_redirect_uri()

    if not client_id or not client_secret:
        raise SpotifyConfigError(
            "尚未設定 SPOTIFY_CLIENT_ID 與 SPOTIFY_CLIENT_SECRET（請透過環境變數或 .env 設定）。"
        )

    is_non_interactive = (
        config.is_web_mode() if non_interactive is None else bool(non_interactive)
    )
    resolved_cache = cache_path or config.get_spotify_token_cache()
    cls = oauth_cls or (NonInteractiveSpotifyOAuth if is_non_interactive else SpotifyOAuth)
    should_open = (
        False
        if is_non_interactive
        else (True if open_browser is None else bool(open_browser))
    )

    return cls(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=scope,
        cache_handler=CacheFileHandler(cache_path=resolved_cache),
        open_browser=should_open,
    )


def get_client(
    scope: str = config.SPOTIFY_SCOPE_WRITE,
    *,
    cache_path: str | None = None,
    non_interactive: bool | None = None,
    oauth_cls=None,
    spotify_cls=None,
) -> spotipy.Spotify:
    """建立帶 OAuth 的 Spotify client。

    在 Web / 非互動模式（YT_TOOL_WEB=1 或 non_interactive=True）下，僅使用
    SPOTIFY_TOKEN_CACHE（或 cache_path）快取 token；無有效授權立即丟出 SpotifyAuthError。
    """
    is_non_interactive = (
        config.is_web_mode() if non_interactive is None else bool(non_interactive)
    )
    auth_manager = create_oauth(
        scope=scope,
        cache_path=cache_path,
        non_interactive=is_non_interactive,
        oauth_cls=oauth_cls,
    )
    if is_non_interactive:
        try:
            token_info = _validate_cached_token(auth_manager)
        except SpotifyAuthError:
            raise
        except Exception as exc:
            raise SpotifyAuthError(f"Spotify token 驗證失敗: {exc}") from exc
        if not token_info:
            raise SpotifyAuthError(
                "Spotify 尚未授權或快取 token 無效（請先完成登入授權，非互動模式禁止互動 OAuth）。"
            )

    client_cls = spotify_cls or spotipy.Spotify
    return client_cls(auth_manager=auth_manager)


def has_valid_token(
    scope: str = config.SPOTIFY_SCOPE_WRITE,
    *,
    cache_path: str | None = None,
) -> bool:
    """非互動檢查快取中是否已有有效 Spotify token（供 Web /api/auth/status 使用）。"""
    try:
        auth_manager = create_oauth(
            scope=scope,
            cache_path=cache_path,
            non_interactive=True,
        )
        return _validate_cached_token(auth_manager) is not None
    except Exception:
        return False


def get_authorized_client(
    scope: str = config.SPOTIFY_SCOPE_WRITE,
    *,
    cache_path: str | None = None,
) -> spotipy.Spotify | None:
    """非互動取得已授權 Spotify client；未授權回 None，絕不觸發互動登入。"""
    try:
        return get_client(scope=scope, cache_path=cache_path, non_interactive=True)
    except SpotifyAuthError:
        return None


class SpotifySearchCache:
    """執行緒安全的雙層 Spotify 查詢快取（track 層 + query 層）。

    不快取例外錯誤，避免暫時性限流或網路失敗被誤快取成找不到。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._tracks: dict[tuple[str, str], dict | None] = {}
        self._queries: dict[str, list[dict]] = {}
        self.track_hits = 0
        self.track_misses = 0
        self.query_hits = 0
        self.query_misses = 0
        self.api_calls = 0

    @staticmethod
    def track_key(song: str, artist: str) -> tuple[str, str]:
        ns = normalize(song) or song.strip().casefold()
        na = normalize(artist) or artist.strip().casefold()
        return (ns, na)

    @staticmethod
    def query_key(q: str) -> str:
        return " ".join(q.strip().casefold().split())

    def get_track(self, song: str, artist: str) -> tuple[bool, dict | None]:
        key = self.track_key(song, artist)
        with self._lock:
            if key in self._tracks:
                self.track_hits += 1
                return True, self._tracks[key]
            self.track_misses += 1
            return False, None

    def set_track(self, song: str, artist: str, item: dict | None) -> None:
        key = self.track_key(song, artist)
        with self._lock:
            self._tracks[key] = item

    def get_query(self, q: str) -> tuple[bool, list[dict] | None]:
        key = self.query_key(q)
        with self._lock:
            if key in self._queries:
                self.query_hits += 1
                return True, self._queries[key]
            self.query_misses += 1
            return False, None

    def set_query(self, q: str, items: list[dict]) -> None:
        key = self.query_key(q)
        with self._lock:
            self._queries[key] = items
            self.api_calls += 1

    def stats(self) -> dict:
        with self._lock:
            return {
                "track_hits": self.track_hits,
                "track_misses": self.track_misses,
                "query_hits": self.query_hits,
                "query_misses": self.query_misses,
                "api_calls": self.api_calls,
                "cached_tracks": len(self._tracks),
                "cached_queries": len(self._queries),
            }

    def clear(self) -> None:
        with self._lock:
            self._tracks.clear()
            self._queries.clear()
            self.track_hits = 0
            self.track_misses = 0
            self.query_hits = 0
            self.query_misses = 0
            self.api_calls = 0


_CLIENT_CACHES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_CLIENT_CACHE_LOCK = threading.Lock()


def get_search_cache(sp) -> SpotifySearchCache:
    """取得綁定於特定 Spotipy client 實例的查詢快取（不同實例互不汙染）。"""
    with _CLIENT_CACHE_LOCK:
        try:
            cache = _CLIENT_CACHES.get(sp)
            if cache is None:
                cache = SpotifySearchCache()
                _CLIENT_CACHES[sp] = cache
            return cache
        except TypeError:
            cache = getattr(sp, "_yt_tool_search_cache", None)
            if cache is None:
                cache = SpotifySearchCache()
                setattr(sp, "_yt_tool_search_cache", cache)
            return cache


def search_track(
    sp,
    song: str,
    artist: str,
    *,
    cache: SpotifySearchCache | None = None,
) -> dict | None:
    """多輪搜尋，由精準到寬鬆。每輪結果都過 title_matches + artist_matches 驗證。

    自動使用雙層查詢快取，大幅減少重複歌曲與相近查詢的 Spotify API 呼叫。
    API 例外不會被吞掉，交由上層正確標記為 spotify_error。
    """
    active_cache = cache if cache is not None else get_search_cache(sp)
    found_in_cache, cached_item = active_cache.get_track(song, artist)
    if found_in_cache:
        return cached_item

    artists = [a.strip() for a in artist.split(",") if a.strip()] or [artist]
    main_artist = artists[0]
    # 標題「雙向」高度吻合但 artist 對不上時的後備（常見於藝名/改名，如 Puff Daddy=Diddy）
    title_fallback = None

    def pick(items):
        nonlocal title_fallback
        for item in items:
            r_name = item["name"]
            r_artist = ", ".join(a["name"] for a in item["artists"])
            if title_matches(song, r_name) and artist_matches(artists, r_artist):
                return item
            if (
                title_fallback is None
                and title_matches(song, r_name, 0.9)
                and title_matches(r_name, song, 0.9)
            ):
                title_fallback = item
        return None

    # 收集多種查詢策略
    queries = [
        f"track:{song} artist:{artist}",                # 結構化
        f"{song} {artist}",                             # 純文字（完整）
        f"{normalize(song)} {main_artist}",             # 移掉 (Radio Edit) 等補充資訊
        f"{normalize(song)} {normalize(main_artist)}",  # 雙邊 normalize
    ]

    seen_queries: set[str] = set()
    for q in queries:
        qk = SpotifySearchCache.query_key(q)
        if not qk or qk in seen_queries:
            continue
        seen_queries.add(qk)

        q_hit, items = active_cache.get_query(q)
        if not q_hit:
            r = sp.search(q=q, type="track", limit=5)
            items = list((r or {}).get("tracks", {}).get("items") or [])
            active_cache.set_query(q, items)

        matched = pick(items)
        if matched:
            active_cache.set_track(song, artist, matched)
            return matched

    active_cache.set_track(song, artist, title_fallback)
    return title_fallback


def find_or_create_playlist(sp, user_id: str, playlist_name: str) -> dict:
    """找同名的既有播放清單，找不到才新建。"""
    offset = 0
    while True:
        resp = sp.current_user_playlists(limit=50, offset=offset)
        for pl in resp["items"]:
            if pl["name"] == playlist_name and pl["owner"]["id"] == user_id:
                print(f"  使用已存在的播放清單: {playlist_name}")
                return pl
        if not resp.get("next"):
            break
        offset += 50

    print(f"  建立新播放清單: {playlist_name}")
    return sp._post("me/playlists", payload={"name": playlist_name, "public": False})


def existing_track_uris(sp, playlist_id: str) -> set[str]:
    """取得播放清單裡已有的 track URI，用於去重。"""
    # 注意：Spotify API 的 key 是 "item" 不是 "track"，舊版相容兩種
    uris: set[str] = set()
    offset = 0
    while True:
        resp = sp.playlist_items(playlist_id, offset=offset, limit=100)
        for entry in resp.get("items", []):
            t = entry.get("item") or entry.get("track")
            if t and t.get("uri"):
                uris.add(t["uri"])
        if not resp.get("next"):
            break
        offset += 100
    return uris


def add_uris(sp, playlist_id: str, uris: list[str]) -> None:
    """分批加入（Spotify playlist_add_items 單次上限 100）。"""
    for i in range(0, len(uris), 100):
        sp.playlist_add_items(playlist_id, uris[i : i + 100])


def build_spotify_playlist(
    songs: list[dict],
    playlist_name: str,
    sp=None,
    *,
    cache: SpotifySearchCache | None = None,
) -> dict:
    """songs: [{'song','artist'}, ...]，搜尋後寫入（去重）指定播放清單並回傳結構化統計。"""
    if sp is None:
        sp = get_client()

    user_id = sp.me()["id"]
    print(f"\n登入成功，Spotify 帳號: {user_id}")

    playlist = find_or_create_playlist(sp, user_id, playlist_name)
    playlist_id = playlist["id"]
    playlist_url = (playlist.get("external_urls") or {}).get("spotify")

    existing_uris = existing_track_uris(sp, playlist_id)
    print(f"  播放清單已有 {len(existing_uris)} 首歌")

    pending_records: list[dict] = []
    song_results: list[dict] = []
    seen_in_playlist = set(existing_uris)
    seen_songs: set[tuple[str, str]] = set()

    print("\n搜尋 Spotify 歌曲中...")
    for s in songs:
        key = SpotifySearchCache.track_key(s["song"], s["artist"])
        if key in seen_songs:
            continue
        seen_songs.add(key)

        try:
            matched = search_track(sp, s["song"], s["artist"], cache=cache)
        except Exception as exc:
            rec = {
                "song": s["song"],
                "artist": s["artist"],
                "pos": s.get("pos"),
                "status": "spotify_error",
                "uri": None,
                "error": str(exc),
            }
            song_results.append(rec)
            print(f"  [錯誤] {s['song']} - {s['artist']}: {exc}")
            continue

        if matched:
            uri = matched["uri"]
            if uri in seen_in_playlist:
                rec = {
                    "song": s["song"],
                    "artist": s["artist"],
                    "pos": s.get("pos"),
                    "status": "already_exists",
                    "uri": uri,
                }
                song_results.append(rec)
                print(f"  [已在清單] {s['song']} - {s['artist']}")
            else:
                rec = {
                    "song": s["song"],
                    "artist": s["artist"],
                    "pos": s.get("pos"),
                    "status": "spotify",
                    "uri": uri,
                }
                seen_in_playlist.add(uri)
                pending_records.append(rec)
                song_results.append(rec)
                print(f"  [找到] {s['song']} - {s['artist']}")
        else:
            rec = {
                "song": s["song"],
                "artist": s["artist"],
                "pos": s.get("pos"),
                "status": "not_found",
                "uri": None,
            }
            song_results.append(rec)
            print(f"  [找不到] {s['song']} - {s['artist']}")

    # 分批寫入；若某批次失敗則該批次歌曲標為 spotify_error
    for i in range(0, len(pending_records), 100):
        batch = pending_records[i : i + 100]
        uris = [r["uri"] for r in batch]
        try:
            sp.playlist_add_items(playlist_id, uris)
        except Exception as exc:
            print(f"  [錯誤] 加入播放清單批次失敗: {exc}")
            for rec in batch:
                rec["status"] = "spotify_error"
                rec["error"] = str(exc)

    added = [r for r in song_results if r["status"] == "spotify"]
    already_exists = [r for r in song_results if r["status"] == "already_exists"]
    not_found = [r for r in song_results if r["status"] == "not_found"]
    errors = [r for r in song_results if r["status"] == "spotify_error"]

    print("\n播放清單更新完成！")
    print(f"名稱: {playlist_name}")
    print(f"新增: {len(added)} 首 | 已在清單: {len(already_exists)} 首 | 找不到: {len(not_found)} 首 | 錯誤: {len(errors)} 首")
    if not_found:
        for r in not_found:
            print(f"  - 找不到: {r['song']} - {r['artist']}")
    if errors:
        for r in errors:
            print(f"  - 錯誤: {r['song']} - {r['artist']} ({r.get('error', '')})")
    if playlist_url:
        print(f"連結: {playlist_url}")

    return {
        "playlist_id": playlist_id,
        "playlist_name": playlist_name,
        "playlist_url": playlist_url,
        "added": len(added),
        "already_exists": len(already_exists),
        "not_found": len(not_found),
        "errors": len(errors),
        "songs": song_results,
    }
