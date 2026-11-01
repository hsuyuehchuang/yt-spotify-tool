"""CLI 與 Web 共用的核心工作管線服務。

提供 async run_job(url, action, playlist_name, emit, sp=None, fine=False,
refresh=False, acrcloud=False) 處理 cards 與 shazam 動作：
- 絕不呼叫 input()、os._exit() 或互動式 OAuth（sp 由呼叫方注入或為 None）
- 所有阻塞操作（yt-dlp、ffmpeg、HTTP 卡片爬取、Spotify/Waterfall 搜尋與寫入、
  checkpoint 讀寫）一律透過 asyncio.to_thread 移出事件迴圈
- 透過同步 emit(dict) callback 回報 progress / song / log 事件
- 支援去重、限流退避、部分結果保留與取消
"""

import asyncio
import csv
import io
import os
import random
import shutil
import tempfile
import time
from typing import Any, Callable

import audio_source
import config
import music
import recognizer
import slicer
import spotify_client
import youtube_cards
from progress import ProgressTracker, StepProgressTracker, format_mmss
from recognizer import (
    ACRCloudEngine,
    EngineChain,
    RecognitionBlocked,
    ShazamRecognizer,
    scan_track,
)
from waterfall import Waterfall

COOLDOWN_SEC = 90            # 某片被限流後，冷卻多久再繼續下一支
MAX_CONSECUTIVE_BLOCKS = 3   # 連續幾片都被限流才整個放棄
DEFAULT_STEP = 30.0          # 預設步長：30 秒一窗（--fine 才切回 6/12 秒密掃）
CARD_DELAY_MIN = 1.5
CARD_DELAY_MAX = 3.0

STATUS_LABEL = {
    "spotify_direct": "已加入(ACRCloud 直接給 Spotify ID)",
    "spotify": "已加入",
    "spotify_via_ytmusic": "已加入(經 YT Music)",
    "spotify_via_soundcloud": "已加入(經 SoundCloud)",
    "already_exists": "已在清單",
    "not_found": "Spotify 無",
    "recognized": "辨識到(未檢查 Spotify)",
    "spotify_error": "Spotify 失敗(已記名)",
}

ADDED_STATUSES = frozenset({
    "spotify_direct",
    "spotify",
    "spotify_via_ytmusic",
    "spotify_via_soundcloud",
})


def _safe_emit(emit: Callable[[dict], Any] | None, event: dict) -> None:
    if emit is not None:
        emit(event)


def _emit_log(emit: Callable[[dict], Any] | None, message: str) -> None:
    _safe_emit(emit, {"type": "log", "message": message})


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def build_recognizer(
    *,
    enable_acrcloud: bool = False,
    log_fn: Callable[[str], Any] | None = None,
) -> EngineChain:
    """建立辨識引擎鏈：Shazam 必備，ACRCloud 僅在啟用且三組環境變數皆設時加入。"""
    engines = [ShazamRecognizer()]
    if enable_acrcloud:
        host, access_key, access_secret = config.get_acrcloud_config()
        if host and access_key and access_secret:
            engines.append(ACRCloudEngine(host, access_key, access_secret))
            if log_fn:
                log_fn("第二引擎: ACRCloud 已啟用")
        elif log_fn:
            log_fn("已勾選 ACRCloud，但未完整設定 ACRCLOUD_* 環境變數，改用 Shazam")
    return EngineChain(engines)


def reset_engines(rec: EngineChain) -> None:
    """冷卻後讓所有引擎重新啟用，給被限流的引擎再一次機會。"""
    for eng in rec.engines:
        eng._disabled = False
        eng._consecutive_fail = 0


def format_tracklist_txt(songs: list[dict], playlist_name: str = "") -> str:
    """將歌曲結果清單轉為純文字 tracklist（供 CLI 檔或 Web /tracklist?format=txt 使用）。"""
    lines: list[str] = []
    if playlist_name:
        lines.append(f"# {playlist_name}")
        lines.append("")
    for r in songs:
        ts = format_mmss(r.get("pos"))
        label = STATUS_LABEL.get(r.get("status", ""), r.get("status", ""))
        src = r.get("source") or "?"
        uri = r.get("uri") or ""
        suffix = f"  {uri}" if uri else ""
        lines.append(f"{ts}  {r['song']} - {r['artist']}  [{label}]（{src}）{suffix}")
    return "\n".join(lines) + ("\n" if lines else "")


def format_tracklist_csv(songs: list[dict]) -> str:
    """將歌曲結果清單轉為 CSV（供 Web /tracklist?format=csv 使用）。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["pos", "song", "artist", "status", "uri", "source"])
    for r in songs:
        writer.writerow([
            format_mmss(r.get("pos")),
            r.get("song", ""),
            r.get("artist", ""),
            r.get("status", ""),
            r.get("uri") or "",
            r.get("source") or "",
        ])
    return buf.getvalue()


class TrackSink:
    """歸戶器：跨影片去重、Spotify 搜尋與寫入、精確狀態標記與即時 tracklist 落地。

    狀態語意：
      - spotify / spotify_direct / spotify_via_ytmusic / spotify_via_soundcloud: 新加入清單
      - already_exists: 播放清單中已存在（不重複呼叫 add_uris）
      - not_found: Spotify 查無此曲
      - spotify_error: Spotify API 搜尋或寫入發生錯誤（不誤判為 not_found，不計入 added）
      - recognized: 未啟用 Spotify（純辨識/純爬取）
    """

    def __init__(
        self,
        tracklist_path: str | None = None,
        sp=None,
        wf: Waterfall | None = None,
        playlist_id: str | None = None,
        existing: set[str] | None = None,
        *,
        use_waterfall: bool = True,
        search_cache: spotify_client.SpotifySearchCache | None = None,
        spotify_unavailable: bool = False,
        log_fn: Callable[[str], Any] | None = None,
    ):
        self.path = tracklist_path
        self.sp = sp
        self.wf = wf
        self.playlist_id = playlist_id
        self.existing = existing if existing is not None else set()
        self.use_waterfall = use_waterfall
        self.search_cache = (
            search_cache
            if search_cache is not None
            else (spotify_client.get_search_cache(sp) if sp is not None else None)
        )
        self.spotify_unavailable = spotify_unavailable
        self._log_fn = log_fn
        self.seen: set[tuple[str, str]] = set()
        self.results: list[dict] = []

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            self._log_fn(msg)

    def _append(self, song: dict, status: str) -> None:
        if not self.path:
            return
        ts = format_mmss(song.get("pos"))
        label = STATUS_LABEL.get(status, status)
        src = song.get("source") or "?"
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(f"{ts}  {song['song']} - {song['artist']}  [{label}]（{src}）\n")

    def _resolve_and_add(self, song: dict) -> tuple[str, str | None, list[str]]:
        """回傳 (status, uri, exists_on)。"""
        exists_on: list[str] = []
        uri: str | None = None
        status = "not_found"

        if song.get("spotify_uri"):
            uri = song["spotify_uri"]
            status = "spotify_direct"
        elif self.use_waterfall and self.wf is not None:
            res = self.wf.search(song["song"], song["artist"])
            uri = res.get("uri")
            status = res.get("status", "not_found")
            exists_on = list(res.get("exists_on") or [])
            if status == "spotify_error":
                self._log(f"Spotify 搜尋失敗（歌名已記）: {res.get('error', '')}")
                return "spotify_error", None, exists_on
        else:
            matched = spotify_client.search_track(
                self.sp, song["song"], song["artist"], cache=self.search_cache
            )
            if matched:
                uri = matched["uri"]
                status = "spotify"
            else:
                return "not_found", None, exists_on

        if not uri:
            return "not_found", None, exists_on

        if uri in self.existing:
            return "already_exists", uri, exists_on

        try:
            spotify_client.add_uris(self.sp, self.playlist_id, [uri])
        except Exception as exc:
            self._log(f"Spotify 寫入失敗（歌名已記）: {exc}")
            return "spotify_error", uri, exists_on

        self.existing.add(uri)
        return status, uri, exists_on

    def handle(self, song: dict) -> dict | None:
        """處理單首歌曲：去重 →（選用）寫入 Spotify →（選用）寫檔 → 記錄結果。

        若為重複曲目回傳 None；否則回傳已記錄的歌曲字典。
        """
        key = spotify_client.SpotifySearchCache.track_key(song["song"], song["artist"])
        if key in self.seen:
            return None
        self.seen.add(key)

        status = "recognized"
        uri: str | None = None
        exists_on: list[str] = []

        if self.spotify_unavailable:
            status = "spotify_error"
        elif self.sp is not None:
            try:
                status, uri, exists_on = self._resolve_and_add(song)
            except Exception as exc:
                status = "spotify_error"
                self._log(f"Spotify 步驟失敗（歌名已記）: {exc}")

        self._append(song, status)
        record = {
            "song": song["song"],
            "artist": song["artist"],
            "pos": song.get("pos"),
            "status": status,
            "uri": uri,
            "exists_on": exists_on,
            "source": song.get("source"),
        }
        self.results.append(record)
        return record

    @property
    def added(self) -> int:
        return sum(1 for r in self.results if r["status"] in ADDED_STATUSES)

    @property
    def already_exists(self) -> int:
        return sum(1 for r in self.results if r["status"] == "already_exists")

    @property
    def not_found(self) -> int:
        return sum(1 for r in self.results if r["status"] == "not_found")

    @property
    def errors(self) -> int:
        return sum(1 for r in self.results if r["status"] == "spotify_error")

    def summary(self) -> dict:
        return {
            "total": len(self.results),
            "added": self.added,
            "already_exists": self.already_exists,
            "not_found": self.not_found,
            "errors": self.errors,
        }


def _emit_song(emit: Callable[[dict], Any] | None, record: dict | None) -> None:
    if record is None:
        return
    _safe_emit(
        emit,
        {
            "type": "song",
            "song": record["song"],
            "artist": record["artist"],
            "pos": record.get("pos"),
            "status": record["status"],
            "uri": record.get("uri"),
            "source": record.get("source"),
            "exists_on": list(record.get("exists_on") or []),
        },
    )


def _setup_spotify_sync(sp, playlist_name: str, *, use_waterfall: bool):
    user_id = sp.me()["id"]
    playlist = spotify_client.find_or_create_playlist(sp, user_id, playlist_name)
    playlist_id = playlist["id"]
    playlist_url = (playlist.get("external_urls") or {}).get("spotify")
    existing = spotify_client.existing_track_uris(sp, playlist_id)
    cache = spotify_client.get_search_cache(sp)
    wf = Waterfall(sp, search_cache=cache) if use_waterfall else None
    return user_id, playlist_id, playlist_url, existing, wf, cache


def _is_cancelled(cancel_event: asyncio.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


async def _run_cards_videos(
    videos: list[dict],
    playlist_name: str,
    *,
    emit: Callable[[dict], Any] | None = None,
    sp=None,
    refresh: bool = False,
    cancel_event: asyncio.Event | None = None,
    tracklist_path: str | None = None,
    clock=None,
) -> dict:
    playlist_id = None
    playlist_url = None
    existing: set[str] = set()
    search_cache = None
    spotify_unavailable = False
    had_error = False

    if sp is not None:
        try:
            (
                user_id,
                playlist_id,
                playlist_url,
                existing,
                _,
                search_cache,
            ) = await asyncio.to_thread(
                _setup_spotify_sync, sp, playlist_name, use_waterfall=False
            )
            _emit_log(emit, f"Spotify 帳號: {user_id}，播放清單已有 {len(existing)} 首歌")
        except Exception as exc:
            had_error = True
            spotify_unavailable = True
            _emit_log(emit, f"Spotify 初始化失敗，將只保留爬取歌名: {exc}")

    sink = TrackSink(
        tracklist_path=tracklist_path,
        sp=None if spotify_unavailable else sp,
        wf=None,
        playlist_id=playlist_id,
        existing=existing,
        use_waterfall=False,
        search_cache=search_cache,
        spotify_unavailable=spotify_unavailable,
        log_fn=lambda m: _emit_log(emit, m),
    )

    total = len(videos)
    tracker = StepProgressTracker(total, clock=clock)
    ok_videos = 0
    cancelled = False

    for i, v in enumerate(videos, 1):
        if _is_cancelled(cancel_event):
            cancelled = True
            _emit_log(emit, "工作已取消，保留目前結果。")
            break

        vid = v["id"]
        vtitle = v.get("title") or vid

        cached = (
            None
            if refresh
            else await asyncio.to_thread(youtube_cards.load_cards_cache, vid)
        )
        used_cache = cached is not None
        if used_cache:
            _emit_log(emit, f"[{i}/{total}] {vtitle} [cache] {len(cached)} 首")
            cards = cached
            ok_videos += 1
        else:
            _emit_log(emit, f"[{i}/{total}] {vtitle}")
            try:
                cards = await asyncio.to_thread(
                    youtube_cards.fetch_youtube_cards,
                    vid,
                    include_video_id=False,
                    raise_on_error=True,
                )
                await asyncio.to_thread(youtube_cards.save_cards_cache, vid, cards)
                ok_videos += 1
            except Exception as exc:
                had_error = True
                _emit_log(emit, f"  [警告] 解析失敗: {exc}")
                cards = []

        for c in cards:
            if _is_cancelled(cancel_event):
                cancelled = True
                break
            song_payload = {
                "song": c["song"],
                "artist": c["artist"],
                "pos": None,
                "spotify_uri": None,
                "source": "YouTube卡片",
            }
            record = await asyncio.to_thread(sink.handle, song_payload)
            _emit_song(emit, record)

        _safe_emit(emit, tracker.advance(i, hits=len(sink.results)))

        if cancelled:
            break
        if not used_cache and i < total:
            await asyncio.sleep(random.uniform(CARD_DELAY_MIN, CARD_DELAY_MAX))

    if sink.errors > 0:
        had_error = True

    if ok_videos == 0 and len(sink.results) == 0:
        final_status = "failed"
    elif cancelled or had_error:
        final_status = "partial" if (ok_videos > 0 or len(sink.results) > 0) else "failed"
    else:
        final_status = "completed"

    return {
        "status": final_status,
        "songs": sink.results,
        "playlist_url": playlist_url,
        "playlist_name": playlist_name,
        "summary": sink.summary(),
    }


async def run_shazam_urls(
    urls: list[str],
    playlist_name: str | None,
    *,
    emit: Callable[[dict], Any] | None = None,
    sp=None,
    fine: bool = False,
    refresh: bool = False,
    acrcloud: bool = False,
    cancel_event: asyncio.Event | None = None,
    tracklist_path: str | None = None,
    tracklist_path_fn: Callable[[str], str] | None = None,
    progress_factory=None,
    clock=None,
) -> dict:
    """執行一或多個 YouTube 網址的 Shazam/ACRCloud 辨識管線（供 CLI 與 Web 共用）。"""
    valid_urls = [u for u in urls if music.detect_platform(u) == "youtube"]
    if not valid_urls or len(valid_urls) != len(urls):
        _emit_log(emit, "只支援有效的 YouTube 網址")
        return {
            "status": "failed",
            "songs": [],
            "playlist_url": None,
            "playlist_name": playlist_name or "",
            "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
            "error": "只支援有效的 YouTube 網址",
        }

    _emit_log(emit, f"解析 {len(valid_urls)} 個 YouTube 來源...")
    videos: list[dict] = []
    first_title: str | None = None
    for u in valid_urls:
        try:
            title, vids = await asyncio.to_thread(audio_source.parse_playlist, u)
        except Exception as exc:
            _emit_log(emit, f"解析來源失敗: {exc}")
            return {
                "status": "failed",
                "songs": [],
                "playlist_url": None,
                "playlist_name": playlist_name or "",
                "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
                "error": str(exc),
            }
        first_title = first_title or title
        videos.extend(vids)

    if not videos:
        _emit_log(emit, "沒有解析到任何影片")
        return {
            "status": "failed",
            "songs": [],
            "playlist_url": None,
            "playlist_name": playlist_name or first_title or "Shazam Import",
            "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
            "error": "沒有解析到任何影片",
        }

    effective_name = playlist_name or first_title or "Shazam Import"
    _emit_log(emit, f"共 {len(videos)} 部影片 -> 清單「{effective_name}」")

    if tracklist_path is None and tracklist_path_fn is not None:
        tracklist_path = tracklist_path_fn(effective_name)

    playlist_id = None
    playlist_url = None
    existing: set[str] = set()
    wf = None
    search_cache = None
    spotify_unavailable = False
    had_error = False

    if sp is not None:
        try:
            (
                user_id,
                playlist_id,
                playlist_url,
                existing,
                wf,
                search_cache,
            ) = await asyncio.to_thread(
                _setup_spotify_sync, sp, effective_name, use_waterfall=True
            )
            _emit_log(emit, f"Spotify 帳號: {user_id}，清單已有 {len(existing)} 首歌")
        except Exception as exc:
            had_error = True
            spotify_unavailable = True
            _emit_log(emit, f"Spotify 初始化失敗，將只保留辨識歌名: {exc}")

    sink = TrackSink(
        tracklist_path=tracklist_path,
        sp=None if spotify_unavailable else sp,
        wf=wf,
        playlist_id=playlist_id,
        existing=existing,
        use_waterfall=True,
        search_cache=search_cache,
        spotify_unavailable=spotify_unavailable,
        log_fn=lambda m: _emit_log(emit, m),
    )

    rec = build_recognizer(
        enable_acrcloud=acrcloud,
        log_fn=lambda m: _emit_log(emit, m),
    )

    clk = clock or time.monotonic
    job_start = clk()
    tmpdir = tempfile.mkdtemp(prefix="shazam_")
    consecutive_blocks = 0
    ok_videos = 0
    cancelled = False
    total = len(videos)

    try:
        for i, v in enumerate(videos, 1):
            if _is_cancelled(cancel_event):
                cancelled = True
                _emit_log(emit, "工作已取消，保留目前已辨識結果。")
                break

            vid = v["id"]
            vtitle = v.get("title") or vid

            # 1. 免費先撈 YouTube 音樂卡片
            cards = await asyncio.to_thread(audio_source.fetch_youtube_cards, vid)
            if cards:
                _emit_log(emit, f"[{i}/{total}] {vtitle} YouTube 卡片 {len(cards)} 首（免費）")
                for c in cards:
                    rec_song = await asyncio.to_thread(
                        sink.handle,
                        {
                            "song": c["song"],
                            "artist": c["artist"],
                            "pos": None,
                            "spotify_uri": None,
                            "source": "YouTube卡片",
                        },
                    )
                    _emit_song(emit, rec_song)

            # 2. 檢查 checkpoint
            cached = (
                None
                if refresh
                else await asyncio.to_thread(recognizer.load_checkpoint, vid)
            )
            if cached is not None:
                _emit_log(emit, f"[{i}/{total}] {vtitle} [cache] {len(cached)} 首")
                for s in cached:
                    rec_song = await asyncio.to_thread(sink.handle, s)
                    _emit_song(emit, rec_song)
                ok_videos += 1
                consecutive_blocks = 0
                pct = round((i / total) * 100.0, 1)
                _safe_emit(
                    emit,
                    {
                        "type": "progress",
                        "pct": pct,
                        "hits": len(sink.results),
                        "eta": 0.0 if i == total else None,
                    },
                )
                continue

            # 3. 下載音軌（移出事件迴圈）
            _emit_log(emit, f"[{i}/{total}] {vtitle} 下載中...")
            try:
                path = await asyncio.to_thread(audio_source.download_audio, vid, tmpdir)
            except Exception as exc:
                had_error = True
                _emit_log(emit, f"[警告] 下載失敗，跳過: {exc}")
                _emit_log(emit, "尚未開始 Shazam 辨識：必須先取得音訊。若遇到 YouTube 403，請先執行 make install 更新下載依賴，再重試。")
                consecutive_blocks = 0
                continue

            outcome = "ok"
            try:
                duration = await asyncio.to_thread(slicer.probe_duration, path)
                if progress_factory is not None:
                    prog = progress_factory(
                        duration,
                        video_index=i - 1,
                        total_videos=total,
                        base_hits=len(sink.results),
                        job_start=job_start,
                        clock=clk,
                    )
                else:
                    prog = ProgressTracker(
                        duration,
                        video_index=i - 1,
                        total_videos=total,
                        base_hits=len(sink.results),
                        job_start=job_start,
                        clock=clk,
                    )

                async def slice_fn(start, dur, _p=path):
                    return await asyncio.to_thread(slicer.cut, _p, start, dur)

                def on_window(pos, track, _prog=prog):
                    ev = _prog.update(pos, track)
                    ev["hits"] = len(sink.results)
                    _safe_emit(emit, ev)

                async def on_found(pos, song, _prog=prog):
                    if hasattr(_prog, "found"):
                        _prog.found(pos, song)
                    else:
                        _prog.record_hit(pos, song)
                    rec_song = await asyncio.to_thread(sink.handle, song)
                    _emit_song(emit, rec_song)

                if fine:
                    sm, sh = recognizer.STEP_MISS, recognizer.STEP_HIT
                    _emit_log(emit, f"細掃模式：每 {int(recognizer.STEP_MISS)} 秒一窗")
                else:
                    sm = sh = DEFAULT_STEP

                found = await scan_track(
                    duration,
                    slice_fn,
                    rec.recognize,
                    step_miss=sm,
                    step_hit=sh,
                    on_window=on_window,
                    on_found=on_found,
                    cancel_check=lambda: _is_cancelled(cancel_event),
                )
                if hasattr(prog, "done"):
                    prog.done()

                if _is_cancelled(cancel_event):
                    cancelled = True
                    _emit_log(emit, "工作已取消，保留目前已辨識結果。")
                    break

                await asyncio.to_thread(recognizer.save_checkpoint, vid, found)
                _emit_log(emit, f"影片 [{vtitle}] 辨識出 {len(found)} 首")
                done_ev = prog.complete()
                done_ev["hits"] = len(sink.results)
                _safe_emit(emit, done_ev)
                ok_videos += 1
            except RecognitionBlocked as exc:
                outcome = "blocked"
                had_error = True
                _emit_log(
                    emit,
                    f"[限流] {vtitle} 連續失敗，跳過此支（已找到的歌已保留）: {exc.reason}",
                )
            except slicer.FfmpegError as exc:
                outcome = "skip"
                had_error = True
                _emit_log(emit, f"[警告] 切片失敗，跳過: {exc}")
            finally:
                _safe_unlink(path)

            if outcome == "blocked":
                consecutive_blocks += 1
                if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                    _emit_log(
                        emit,
                        f"連續 {consecutive_blocks} 支被限流，提早停止並保留目前已辨識結果。",
                    )
                    break
                if i < total:
                    _emit_log(emit, f"冷卻 {COOLDOWN_SEC} 秒後繼續下一支...")
                    await asyncio.sleep(COOLDOWN_SEC)
                    reset_engines(rec)
            else:
                consecutive_blocks = 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if sink.errors > 0:
        had_error = True

    if ok_videos == 0 and len(sink.results) == 0:
        final_status = "failed"
    elif cancelled or had_error:
        final_status = "partial" if (ok_videos > 0 or len(sink.results) > 0) else "failed"
    else:
        final_status = "completed"

    return {
        "status": final_status,
        "songs": sink.results,
        "playlist_url": playlist_url,
        "playlist_name": effective_name,
        "summary": sink.summary(),
    }


async def run_job(
    url: str,
    action: str,
    playlist_name: str | None,
    emit: Callable[[dict], Any] | None,
    sp=None,
    fine: bool = False,
    refresh: bool = False,
    acrcloud: bool = False,
    *,
    cancel_event: asyncio.Event | None = None,
    tracklist_path: str | None = None,
    clock=None,
) -> dict:
    """Web / 服務層統一非同步入口，處理 'cards' 與 'shazam' 動作。

    參數：
      url:           YouTube 影片或播放清單網址
      action:        'cards' 或 'shazam'
      playlist_name: Spotify 播放清單名稱（None 時沿用影片/清單標題）
      emit:          同步 callback(dict)，接收 progress / song / log 事件
      sp:            已授權的 Spotipy client，或 None 表示只辨識/只爬取
      fine:          shazam 是否細掃（6/12 秒窗）
      refresh:       忽略既有快取/checkpoint 重新處理
      acrcloud:      shazam 是否啟用 ACRCloud 第二引擎（需設定環境變數）

    回傳 dict 含：
      songs:         歌曲結果陣列（含 song, artist, pos, status, uri 等）
      playlist_url:  Spotify 播放清單網址或 None
      status:        'completed' | 'partial' | 'failed'
    """
    if action not in ("cards", "shazam"):
        raise ValueError(f"不支援的 service action: {action!r}（僅支援 'cards' 或 'shazam'）")

    if music.detect_platform(url) != "youtube":
        _emit_log(emit, f"只支援 YouTube 網址: {url}")
        return {
            "status": "failed",
            "songs": [],
            "playlist_url": None,
            "playlist_name": playlist_name or "",
            "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
            "error": "只支援 YouTube 網址",
        }

    if action == "shazam":
        return await run_shazam_urls(
            [url],
            playlist_name,
            emit=emit,
            sp=sp,
            fine=fine,
            refresh=refresh,
            acrcloud=acrcloud,
            cancel_event=cancel_event,
            tracklist_path=tracklist_path,
            clock=clock,
        )

    # action == "cards"
    _emit_log(emit, f"解析 YouTube 來源: {url}")
    try:
        yt_title, videos = await asyncio.to_thread(audio_source.parse_playlist, url)
    except Exception as exc:
        _emit_log(emit, f"解析來源失敗: {exc}")
        return {
            "status": "failed",
            "songs": [],
            "playlist_url": None,
            "playlist_name": playlist_name or "",
            "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
            "error": str(exc),
        }

    if not videos:
        _emit_log(emit, "沒有解析到任何影片")
        return {
            "status": "failed",
            "songs": [],
            "playlist_url": None,
            "playlist_name": playlist_name or yt_title or "YT Music Import",
            "summary": {"total": 0, "added": 0, "already_exists": 0, "not_found": 0, "errors": 0},
            "error": "沒有解析到任何影片",
        }

    effective_name = playlist_name or yt_title or "YT Music Import"
    return await _run_cards_videos(
        videos,
        effective_name,
        emit=emit,
        sp=sp,
        refresh=refresh,
        cancel_event=cancel_event,
        tracklist_path=tracklist_path,
        clock=clock,
    )
