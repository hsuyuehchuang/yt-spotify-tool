"""Background job manager for downloads (subprocess) and recognition (service.run_job)."""

from __future__ import annotations

import asyncio
import csv
import importlib
import io
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

import music
from .auth import SpotifyAuthManager
from .security import (
    redact_log,
    sanitize_csv_cell,
    sanitize_spotify_uri,
    sanitize_spotify_url,
)

TERMINAL_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
SERVICE_ACTIONS = frozenset({"cards", "shazam"})
DOWNLOAD_ACTIONS = frozenset({"download", "scrape_download"})

_PCT_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d+)?)\s*%")
_ITEM_COUNT_RE = re.compile(r"\[(\d+)\s*/\s*(\d+)\]")

_STATUS_LABELS: dict[str, str] = {
    "spotify_direct": "已加入 (ACRCloud)",
    "spotify": "已加入",
    "spotify_via_ytmusic": "已加入 (經 YT Music)",
    "spotify_via_soundcloud": "已加入 (經 SoundCloud)",
    "not_found": "Spotify 無此曲",
    "recognized": "僅辨識",
    "spotify_error": "Spotify 寫入失敗",
    "already_in_playlist": "已在清單中",
    "already_exists": "已在清單中",
}

ServiceRunner = Callable[..., Awaitable[dict[str, Any]]]
SubprocessFactory = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class JobEvent:
    id: int
    event: str
    data: dict[str, Any]

    def to_sse(self) -> str:
        payload = json.dumps(self.data, ensure_ascii=False)
        return f"id: {self.id}\nevent: {self.event}\ndata: {payload}\n\n"


@dataclass
class JobRecord:
    job_id: str
    url: str
    platform: str
    action: str
    playlist_name: str | None = None
    fine: bool = False
    refresh: bool = False
    acrcloud: bool = False
    spotify: bool = False
    status: str = "queued"
    progress: dict[str, Any] = field(default_factory=lambda: {"pct": 0, "hits": 0, "eta": None})
    songs: list[dict[str, Any]] = field(default_factory=list)
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=500))
    playlist_url: str | None = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float | None = None

    events: deque[JobEvent] = field(default_factory=lambda: deque(maxlen=2000))
    next_event_id: int = 1
    subscribers: set[asyncio.Queue[JobEvent | None]] = field(default_factory=set)
    task: asyncio.Task[Any] | None = None
    process: Any = None
    cancel_requested: bool = False

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "url": self.url,
            "platform": self.platform,
            "action": self.action,
            "playlist_name": self.playlist_name,
            "options": {
                "fine": self.fine,
                "refresh": self.refresh,
                "acrcloud": self.acrcloud,
                "spotify": self.spotify,
            },
            "status": self.status,
            "progress": dict(self.progress),
            "songs": [dict(s) for s in self.songs],
            "logs": list(self.logs),
            "playlist_url": self.playlist_url,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "last_event_id": max(0, self.next_event_id - 1),
        }

    def to_summary(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "url": self.url,
            "platform": self.platform,
            "action": self.action,
            "playlist_name": self.playlist_name,
            "status": self.status,
            "progress": dict(self.progress),
            "songs_count": len(self.songs),
            "playlist_url": self.playlist_url,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


def _normalize_pct(value: Any, fallback: float | int = 0) -> int | float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return fallback
    clamped = max(0.0, min(100.0, num))
    rounded = round(clamped, 1)
    return int(rounded) if rounded.is_integer() else rounded


def _normalize_eta(value: Any) -> int | float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num < 0:
        return 0
    return int(round(num))


def _normalize_song(raw: dict[str, Any]) -> dict[str, Any]:
    song_name = str(raw.get("song", "") or "").strip()
    artist_name = str(raw.get("artist", "") or "").strip()
    pos = raw.get("pos")
    if isinstance(pos, (int, float)):
        pos_val: Any = round(float(pos), 1) if not float(pos).is_integer() else int(pos)
    elif isinstance(pos, str) and pos.strip():
        pos_val = pos.strip()
    else:
        pos_val = None
    status = str(raw.get("status", "recognized") or "recognized").strip()
    safe_uri, safe_url = sanitize_spotify_uri(raw.get("uri"))
    return {
        "song": song_name,
        "artist": artist_name,
        "pos": pos_val,
        "status": status,
        "uri": safe_uri,
        "spotify_url": safe_url,
    }


def _format_mmss(pos: Any) -> str:
    if isinstance(pos, (int, float)):
        total = max(0, int(pos))
        minutes, seconds = divmod(total, 60)
        return f"{minutes:02d}:{seconds:02d}"
    if isinstance(pos, str) and pos.strip():
        return pos.strip()
    return ""


def load_service_runner() -> ServiceRunner:
    """Dynamically load service.run_job so web works even before service.py is merged."""
    service_mod = importlib.import_module("service")
    runner = getattr(service_mod, "run_job", None)
    if runner is None or not callable(runner):
        raise RuntimeError("service.py 缺少可呼叫的 run_job 函式")
    return runner


def build_download_command(url: str, platform: str, action: str) -> list[str]:
    """Use music.build_command to construct download commands (YT 1/4, others direct)."""
    if platform == "youtube":
        if action == "download":
            cmd = music.build_command(url, yt_choice="1")
        elif action == "scrape_download":
            cmd = music.build_command(url, yt_choice="4")
        else:
            raise ValueError(f"YouTube 不支援下載動作 {action}")
    elif action == "download":
        cmd = music.build_command(url)
    else:
        raise ValueError(f"平台 {platform} 不支援下載動作 {action}")

    if not cmd or not isinstance(cmd, list) or not all(isinstance(part, str) for part in cmd):
        raise ValueError("無法建立下載指令")
    return cmd


class JobManager:
    """In-memory job coordinator with SSE streaming, reconnection replay, cancellation, and cleanup."""

    def __init__(
        self,
        auth_manager: SpotifyAuthManager,
        *,
        max_jobs: int = 100,
        job_ttl_seconds: float = 3600.0,
        heartbeat_interval: float = 15.0,
        clock: Callable[[], float] | None = None,
        service_runner: ServiceRunner | None = None,
        subprocess_exec: SubprocessFactory | None = None,
    ) -> None:
        self.auth_manager = auth_manager
        self.max_jobs = max_jobs
        self.job_ttl_seconds = job_ttl_seconds
        self.heartbeat_interval = heartbeat_interval
        self._clock = clock or time.time
        self._service_runner_override = service_runner
        self._subprocess_exec = subprocess_exec or asyncio.create_subprocess_exec
        self._jobs: dict[str, JobRecord] = {}

    def _now(self) -> float:
        return self._clock()

    def _redact(self, message: str) -> str:
        return redact_log(message, extra_secrets=self.auth_manager.known_secrets())

    def _publish(self, job: JobRecord, event_type: str, data: dict[str, Any]) -> JobEvent:
        ev = JobEvent(id=job.next_event_id, event=event_type, data=data)
        job.next_event_id += 1
        job.updated_at = self._now()
        job.events.append(ev)

        dead_queues: list[asyncio.Queue[JobEvent | None]] = []
        for queue in list(job.subscribers):
            try:
                queue.put_nowait(ev)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(ev)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    dead_queues.append(queue)
        for q in dead_queues:
            job.subscribers.discard(q)
        return ev

    def _finish_job(
        self,
        job: JobRecord,
        status: str,
        *,
        error: str | None = None,
        playlist_url: str | None = None,
    ) -> None:
        if job.is_terminal:
            return
        now = self._now()
        job.status = status
        job.finished_at = now
        job.updated_at = now
        if error:
            job.error = self._redact(error)
        if playlist_url is not None:
            job.playlist_url = sanitize_spotify_url(playlist_url)
        if status == "completed" and job.progress.get("pct", 0) < 100:
            job.progress = {
                "pct": 100,
                "hits": max(int(job.progress.get("hits", 0)), len(job.songs)),
                "eta": 0,
            }
            self._publish(job, "progress", {"type": "progress", **job.progress})

        self._publish(
            job,
            "done",
            {
                "type": "done",
                "status": job.status,
                "playlist_url": job.playlist_url,
                "songs_count": len(job.songs),
                "error": job.error,
            },
        )
        for queue in list(job.subscribers):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def cleanup_expired_jobs(self) -> int:
        """Remove expired or excess finished jobs (active jobs are never evicted)."""
        now = self._now()
        removed = 0
        for job_id, job in list(self._jobs.items()):
            if job.is_terminal and job.finished_at is not None:
                if (now - job.finished_at) >= self.job_ttl_seconds and not job.subscribers:
                    self._jobs.pop(job_id, None)
                    removed += 1

        if len(self._jobs) > self.max_jobs:
            finished = sorted(
                (j for j in self._jobs.values() if j.is_terminal and not j.subscribers),
                key=lambda j: j.finished_at or j.created_at,
            )
            excess = len(self._jobs) - self.max_jobs
            for job in finished[:excess]:
                self._jobs.pop(job.job_id, None)
                removed += 1
        return removed

    def get_job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict[str, Any]]:
        self.cleanup_expired_jobs()
        ordered = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.to_summary() for j in ordered]

    async def create_job(
        self,
        *,
        url: str,
        platform: str,
        action: str,
        playlist_name: str | None = None,
        fine: bool = False,
        refresh: bool = False,
        acrcloud: bool = False,
        spotify: bool = False,
        sp: Any = None,
    ) -> JobRecord:
        self.cleanup_expired_jobs()
        now = self._now()
        job_id = uuid.uuid4().hex[:16]
        job = JobRecord(
            job_id=job_id,
            url=url,
            platform=platform,
            action=action,
            playlist_name=playlist_name,
            fine=bool(fine),
            refresh=bool(refresh),
            acrcloud=bool(acrcloud),
            spotify=bool(spotify),
            status="queued",
            created_at=now,
            updated_at=now,
        )
        self._jobs[job_id] = job
        self._publish(job, "status", {"type": "status", "status": "queued"})

        if action in DOWNLOAD_ACTIONS:
            job.task = asyncio.create_task(self._run_download_job(job))
        elif action in SERVICE_ACTIONS:
            job.task = asyncio.create_task(self._run_service_job(job, sp=sp))
        else:
            self._finish_job(job, "failed", error=f"不支援的動作：{action}")

        return job

    def _handle_service_emit(self, job: JobRecord, payload: dict[str, Any]) -> None:
        if job.is_terminal or not isinstance(payload, dict):
            return
        event_type = str(payload.get("type", "")).strip().lower()
        if event_type == "progress":
            pct = _normalize_pct(payload.get("pct"), fallback=job.progress.get("pct", 0))
            try:
                hits = max(0, int(payload.get("hits", job.progress.get("hits", 0))))
            except (TypeError, ValueError):
                hits = int(job.progress.get("hits", 0))
            eta = _normalize_eta(payload.get("eta"))
            job.progress = {"pct": pct, "hits": hits, "eta": eta}
            self._publish(job, "progress", {"type": "progress", **job.progress})
        elif event_type == "song":
            song = _normalize_song(payload)
            job.songs.append(song)
            if job.progress.get("hits", 0) < len(job.songs):
                job.progress["hits"] = len(job.songs)
            self._publish(job, "song", {"type": "song", **song})
        elif event_type == "log":
            msg = self._redact(str(payload.get("message", "")))
            if msg:
                job.logs.append(msg)
                self._publish(job, "log", {"type": "log", "message": msg})

    async def _run_service_job(self, job: JobRecord, *, sp: Any) -> None:
        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()

        def emit(payload: dict[str, Any]) -> None:
            if not isinstance(payload, dict):
                return
            snapshot = dict(payload)
            if threading.get_ident() == loop_thread_id:
                self._handle_service_emit(job, snapshot)
            else:
                loop.call_soon_threadsafe(self._handle_service_emit, job, snapshot)

        job.status = "running"
        self._publish(job, "status", {"type": "status", "status": "running"})

        try:
            runner = self._service_runner_override or load_service_runner()
        except Exception as exc:
            err_msg = f"無法載入辨識服務模組：{exc}"
            job.logs.append(self._redact(err_msg))
            self._publish(job, "log", {"type": "log", "message": self._redact(err_msg)})
            self._finish_job(job, "failed", error=err_msg)
            return

        try:
            result = await runner(
                job.url,
                job.action,
                job.playlist_name,
                emit,
                sp=sp,
                fine=job.fine,
                refresh=job.refresh,
                acrcloud=job.acrcloud,
            )
        except asyncio.CancelledError:
            cancel_msg = "工作已取消"
            job.logs.append(cancel_msg)
            self._publish(job, "log", {"type": "log", "message": cancel_msg})
            self._finish_job(job, "cancelled")
            return
        except Exception as exc:
            err_msg = f"執行失敗：{exc}"
            safe_err = self._redact(err_msg)
            job.logs.append(safe_err)
            self._publish(job, "log", {"type": "log", "message": safe_err})
            self._finish_job(job, "failed", error=safe_err)
            return

        if job.cancel_requested:
            self._finish_job(job, "cancelled")
            return

        if not isinstance(result, dict):
            self._finish_job(job, "failed", error="服務回傳格式無效")
            return

        raw_songs = result.get("songs")
        if isinstance(raw_songs, list) and (len(raw_songs) > 0 or not job.songs):
            job.songs = [_normalize_song(item) for item in raw_songs if isinstance(item, dict)]

        playlist_url = sanitize_spotify_url(result.get("playlist_url"))
        raw_status = str(result.get("status", "completed") or "completed").strip().lower()
        final_status = raw_status if raw_status in {"completed", "partial", "failed"} else "failed"
        error_text = result.get("error") if isinstance(result.get("error"), str) else None
        if final_status == "failed" and not error_text:
            error_text = "辨識工作失敗"

        self._finish_job(job, final_status, error=error_text, playlist_url=playlist_url)

    def _emit_download_line(self, job: JobRecord, raw_line: str) -> None:
        cleaned = self._redact(raw_line).strip()
        if not cleaned:
            return
        job.logs.append(cleaned)
        self._publish(job, "log", {"type": "log", "message": cleaned})

        # Best-effort progress extraction from download script output
        updated = False
        pct = job.progress.get("pct", 0)
        hits = job.progress.get("hits", 0)

        pct_match = _PCT_RE.search(cleaned)
        if pct_match:
            pct = _normalize_pct(pct_match.group(1), fallback=pct)
            updated = True

        count_match = _ITEM_COUNT_RE.search(cleaned)
        if count_match:
            current = int(count_match.group(1))
            total = int(count_match.group(2))
            if total > 0:
                hits = max(hits, current)
                if not pct_match:
                    pct = _normalize_pct((current / total) * 100.0, fallback=pct)
                updated = True

        if updated:
            job.progress = {"pct": pct, "hits": hits, "eta": None}
            self._publish(job, "progress", {"type": "progress", **job.progress})

    async def _terminate_process(self, proc: Any) -> None:
        if proc is None:
            return
        if getattr(proc, "returncode", None) is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

    async def _run_download_job(self, job: JobRecord) -> None:
        job.status = "running"
        self._publish(job, "status", {"type": "status", "status": "running"})

        try:
            cmd = build_download_command(job.url, job.platform, job.action)
        except Exception as exc:
            err_msg = f"建立下載指令失敗：{exc}"
            self._emit_download_line(job, err_msg)
            self._finish_job(job, "failed", error=err_msg)
            return

        env = os.environ.copy()
        env["YT_TOOL_WEB"] = "1"
        env["SPOTIFY_TOKEN_CACHE"] = str(self.auth_manager.cache_path)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = None
        try:
            proc = await self._subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            job.process = proc

            if proc.stdout is not None:
                buffer = ""
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                    buffer += text
                    while True:
                        nl_idx = buffer.find("\n")
                        cr_idx = buffer.find("\r")
                        candidates = [idx for idx in (nl_idx, cr_idx) if idx != -1]
                        if not candidates:
                            break
                        split_at = min(candidates)
                        line = buffer[:split_at]
                        buffer = buffer[split_at + 1 :]
                        self._emit_download_line(job, line)
                if buffer.strip():
                    self._emit_download_line(job, buffer)

            returncode = await proc.wait()
        except asyncio.CancelledError:
            await self._terminate_process(proc)
            cancel_msg = "下載工作已取消"
            job.logs.append(cancel_msg)
            self._publish(job, "log", {"type": "log", "message": cancel_msg})
            self._finish_job(job, "cancelled")
            return
        except Exception as exc:
            await self._terminate_process(proc)
            err_msg = f"啟動下載程序失敗：{exc}"
            self._emit_download_line(job, err_msg)
            self._finish_job(job, "failed", error=err_msg)
            return
        finally:
            job.process = None

        if job.cancel_requested:
            self._finish_job(job, "cancelled")
            return

        if returncode == 0:
            self._finish_job(job, "completed")
        else:
            self._finish_job(job, "failed", error=f"下載失敗（結束碼 {returncode}）")

    async def cancel_job(self, job_id: str) -> JobRecord | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.is_terminal:
            return job

        job.cancel_requested = True
        if job.process is not None and getattr(job.process, "returncode", None) is None:
            try:
                job.process.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                pass

        if job.task is not None and not job.task.done():
            job.task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(job.task), timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        if not job.is_terminal:
            self._finish_job(job, "cancelled")
        return job

    async def subscribe(
        self,
        job: JobRecord,
        *,
        last_event_id: int | None = None,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> AsyncIterator[str]:
        """Yield SSE frames with Last-Event-ID replay, keepalive heartbeats, and disconnect cleanup."""
        queue: asyncio.Queue[JobEvent | None] = asyncio.Queue(maxsize=512)
        job.subscribers.add(queue)
        try:
            yield "retry: 3000\n\n"
            last_sent_id = last_event_id if last_event_id is not None else 0
            sent_done = False

            for ev in list(job.events):
                if ev.id > last_sent_id:
                    yield ev.to_sse()
                    last_sent_id = ev.id
                    if ev.event == "done":
                        sent_done = True

            # If job already completed and client caught up past/at done event, end stream cleanly
            if job.is_terminal:
                if sent_done:
                    return
                if job.events and job.events[-1].event == "done" and last_sent_id >= job.events[-1].id:
                    return
                # Fallback if terminal event rolled out of ring buffer
                fallback_done = JobEvent(
                    id=job.next_event_id,
                    event="done",
                    data={
                        "type": "done",
                        "status": job.status,
                        "playlist_url": job.playlist_url,
                        "songs_count": len(job.songs),
                        "error": job.error,
                    },
                )
                yield fallback_done.to_sse()
                return

            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=self.heartbeat_interval)
                except asyncio.TimeoutError:
                    if job.is_terminal:
                        break
                    if is_disconnected is not None and await is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue

                if ev is None:
                    break
                if ev.id <= last_sent_id:
                    continue
                yield ev.to_sse()
                last_sent_id = ev.id
                if ev.event == "done":
                    break
        finally:
            job.subscribers.discard(queue)

    async def shutdown(self) -> None:
        """Cancel all active jobs and terminate any running subprocesses on server shutdown."""
        for job in list(self._jobs.values()):
            if not job.is_terminal:
                await self.cancel_job(job.job_id)

    @staticmethod
    def format_tracklist_txt(job: JobRecord) -> str:
        lines: list[str] = []
        title = job.playlist_name or f"Tracklist ({job.job_id})"
        lines.append(f"# {title}")
        if job.playlist_url:
            lines.append(f"# Spotify: {job.playlist_url}")
        lines.append("")
        for idx, item in enumerate(job.songs, start=1):
            ts = _format_mmss(item.get("pos"))
            prefix = f"[{ts}] " if ts else ""
            status_code = item.get("status") or ""
            status_label = _STATUS_LABELS.get(status_code, status_code)
            suffix = f" ({status_label})" if status_label else ""
            url_part = f" | {item['spotify_url']}" if item.get("spotify_url") else ""
            lines.append(f"{idx}. {prefix}{item['song']} - {item['artist']}{suffix}{url_part}")
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def format_tracklist_csv(job: JobRecord) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["pos", "song", "artist", "status", "uri", "spotify_url"])
        for item in job.songs:
            pos_val = item.get("pos")
            pos_str = "" if pos_val is None else str(pos_val)
            writer.writerow(
                [
                    pos_str,
                    sanitize_csv_cell(item.get("song", "")),
                    sanitize_csv_cell(item.get("artist", "")),
                    sanitize_csv_cell(item.get("status", "")),
                    sanitize_csv_cell(item.get("uri") or ""),
                    sanitize_csv_cell(item.get("spotify_url") or ""),
                ]
            )
        return buf.getvalue()
