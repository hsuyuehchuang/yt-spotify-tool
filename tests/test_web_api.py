"""API, job lifecycle, subprocess, SSE, export, and cleanup tests for web.app.

All tests run in isolated temporary HOME/CWD with cleared secret env vars,
mocked services/subprocesses/time, and zero network or real user data access.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import music
from web.app import WebSettings, create_app

BASE_URL = "http://127.0.0.1:8888"

SECRET_ENV_KEYS = (
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "SPOTIFY_TOKEN_CACHE",
    "ACRCLOUD_HOST",
    "ACRCLOUD_ACCESS_KEY",
    "ACRCLOUD_ACCESS_SECRET",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Force isolated temp HOME/CWD and clear all credential env vars."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in SECRET_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SPOTIFY_TOKEN_CACHE", str(tmp_path / ".cache"))
    return tmp_path


def _make_settings(tmp_path: Path, **overrides) -> WebSettings:
    defaults = dict(
        spotify_client_id="dummy-client-id",
        spotify_client_secret="dummy-client-secret",
        spotify_redirect_uri="http://127.0.0.1:8888/callback",
        token_cache_path=tmp_path / ".cache",
        allow_config_fallback=False,
        heartbeat_interval=0.05,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


def _parse_sse(raw_text: str) -> list[dict]:
    events: list[dict] = []
    cur: dict = {}
    for line in raw_text.splitlines():
        if not line:
            if cur:
                events.append(cur)
                cur = {}
            continue
        if line.startswith(":") or line.startswith("retry:"):
            continue
        if ":" in line:
            field, value = line.split(":", 1)
            val = value.lstrip(" ")
            if field == "id":
                cur["id"] = int(val)
            elif field == "event":
                cur["event"] = val
            elif field == "data":
                cur["data"] = json.loads(val)
    if cur:
        events.append(cur)
    return events


class _FakeStdout:
    def __init__(self, chunks: list[bytes], gate: asyncio.Event | None = None) -> None:
        self._chunks = list(chunks)
        self._gate = gate

    async def read(self, _n: int = 4096) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        if self._gate is not None:
            await self._gate.wait()
        return b""


class _FakeProcess:
    def __init__(
        self,
        chunks: list[bytes],
        returncode: int = 0,
        *,
        block_until_terminated: bool = False,
        ignore_terminate: bool = False,
    ) -> None:
        self._done = asyncio.Event()
        self.stdout = _FakeStdout(chunks, gate=self._done if block_until_terminated else None)
        self._final_rc = returncode
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._block = block_until_terminated
        self._ignore_terminate = ignore_terminate

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignore_terminate:
            self.returncode = -15
            self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()

    async def wait(self) -> int:
        if self._block:
            await self._done.wait()
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode


def test_index_and_static_assets_and_security_headers(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app, base_url=BASE_URL) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "YT Music Tools" in resp.text
        assert "X-Content-Type-Options" in resp.headers
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"
        csp = resp.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp

        css_resp = client.get("/static/styles.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers["content-type"]

        js_resp = client.get("/static/app.js")
        assert js_resp.status_code == 200
        # Ensure frontend avoids dangerous DOM sinks (XSS defense)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert sink not in js_resp.text


def test_resolve_all_five_platforms(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    cases = [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", ["download", "scrape_download", "cards", "shazam"]),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube", ["download", "scrape_download", "cards", "shazam"]),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "spotify", ["download"]),
        ("https://artist.bandcamp.com/album/demo", "bandcamp", ["download"]),
        ("https://soundcloud.com/artist/track", "soundcloud", ["download"]),
        ("https://www.instagram.com/reel/AbCdEf123/", "instagram", ["download"]),
    ]
    with TestClient(app, base_url=BASE_URL) as client:
        for url, expected_platform, expected_actions in cases:
            resp = client.post("/api/resolve", json={"url": url})
            assert resp.status_code == 200
            data = resp.json()
            assert data["platform"] == expected_platform
            assert data["actions"] == expected_actions
            assert all(isinstance(a, str) for a in data["actions"])


def test_resolve_unknown_spoofed_and_invalid_urls(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app, base_url=BASE_URL) as client:
        # Unknown or host-spoofed valid HTTP URLs resolve to None + empty actions
        for url in (
            "https://example.org/music",
            "https://evil.com/?q=youtube.com",
            "https://spotify.com.evil.com/playlist/123",
            "https://instagram.com.evil.org/reel/1",
        ):
            resp = client.post("/api/resolve", json={"url": url})
            assert resp.status_code == 200
            assert resp.json()["platform"] is None
            assert resp.json()["actions"] == []

        # Malicious or malformed URLs are rejected with 400
        for bad_url in (
            "",
            "   ",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "--exec=sh",
            "https://www.youtube.com/watch?v=abc\n--evil",
            "https://user:pass@www.youtube.com/watch?v=abc",
        ):
            resp = client.post("/api/resolve", json={"url": bad_url})
            assert resp.status_code == 400


def test_create_job_rejects_invalid_action_platform_and_playlist_name(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app, base_url=BASE_URL) as client:
        # Non-YouTube platforms cannot run cards / shazam / scrape_download
        for action in ("cards", "shazam", "scrape_download"):
            resp = client.post(
                "/api/jobs",
                json={"url": "https://open.spotify.com/playlist/abc123", "action": action},
            )
            assert resp.status_code == 400

        # Unknown action
        resp = client.post(
            "/api/jobs",
            json={"url": "https://youtu.be/abc123", "action": "unknown_action"},
        )
        assert resp.status_code == 400

        # Unsupported platform
        resp = client.post(
            "/api/jobs",
            json={"url": "https://example.org/video", "action": "download"},
        )
        assert resp.status_code == 400

        # Playlist name with control char
        resp = client.post(
            "/api/jobs",
            json={
                "url": "https://youtu.be/abc123",
                "action": "shazam",
                "playlist_name": "Bad\nName",
            },
        )
        assert resp.status_code == 400


def test_service_shazam_job_full_lifecycle_and_sanitization(tmp_path: Path):
    captured_args: dict = {}

    async def fake_run_job(
        url,
        action,
        playlist_name,
        emit,
        sp=None,
        fine=False,
        refresh=False,
        acrcloud=False,
    ):
        captured_args.update(
            url=url,
            action=action,
            playlist_name=playlist_name,
            sp=sp,
            fine=fine,
            refresh=refresh,
            acrcloud=acrcloud,
        )
        emit({"type": "log", "message": "開始掃描音軌 Authorization: Bearer secret_abc_12345"})
        emit({"type": "progress", "pct": 45, "hits": 1, "eta": 90})
        emit(
            {
                "type": "song",
                "song": "Around The World",
                "artist": "Daft Punk",
                "pos": 62,
                "status": "spotify",
                "uri": "spotify:track:1pKYYY0dkg23sQQXi0Q5zN",
            }
        )
        emit(
            {
                "type": "song",
                "song": "<script>alert(1)</script>",
                "artist": "Tester",
                "pos": 120,
                "status": "not_found",
                "uri": "javascript:alert(1)",
            }
        )
        return {
            "songs": [
                {
                    "song": "Around The World",
                    "artist": "Daft Punk",
                    "pos": 62,
                    "status": "spotify",
                    "uri": "spotify:track:1pKYYY0dkg23sQQXi0Q5zN",
                },
                {
                    "song": "<script>alert(1)</script>",
                    "artist": "Tester",
                    "pos": 120,
                    "status": "not_found",
                    "uri": "javascript:alert(1)",
                },
            ],
            "playlist_url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
            "status": "completed",
        }

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=fake_run_job))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            create_resp = await client.post(
                "/api/jobs",
                json={
                    "url": "https://www.youtube.com/watch?v=test123",
                    "action": "shazam",
                    "playlist_name": "House Mix",
                    "fine": True,
                    "refresh": True,
                    "acrcloud": True,
                    "spotify": False,
                },
            )
            assert create_resp.status_code == 200
            job_id = create_resp.json()["job_id"]

            # Wait for background task to complete
            await asyncio.sleep(0.05)

            detail_resp = await client.get(f"/api/jobs/{job_id}")
            assert detail_resp.status_code == 200
            job = detail_resp.json()

            assert captured_args == {
                "url": "https://www.youtube.com/watch?v=test123",
                "action": "shazam",
                "playlist_name": "House Mix",
                "sp": None,
                "fine": True,
                "refresh": True,
                "acrcloud": True,
            }
            assert job["status"] == "completed"
            assert job["progress"]["pct"] == 100
            assert job["playlist_url"] == "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
            assert len(job["songs"]) == 2
            assert job["songs"][0]["spotify_url"] == "https://open.spotify.com/track/1pKYYY0dkg23sQQXi0Q5zN"
            # Malicious javascript: URI must be neutralized
            assert job["songs"][1]["uri"] is None
            assert job["songs"][1]["spotify_url"] is None
            # Logs must redact Bearer token
            assert any("[REDACTED]" in line for line in job["logs"])
            assert all("secret_abc_12345" not in line for line in job["logs"])

    asyncio.run(run())


def test_service_cards_partial_status_and_xss_playlist_url_blocked(tmp_path: Path):
    async def fake_cards(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        assert action == "cards"
        emit({"type": "log", "message": "爬取音樂卡片完成"})
        return {
            "songs": [
                {"song": "Track A", "artist": "Artist A", "pos": None, "status": "recognized", "uri": None}
            ],
            "playlist_url": "javascript:alert(document.cookie)",
            "status": "partial",
        }

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=fake_cards))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/cards123", "action": "cards", "spotify": False},
            )
            assert r.status_code == 200
            job_id = r.json()["job_id"]
            await asyncio.sleep(0.05)

            job = (await client.get(f"/api/jobs/{job_id}")).json()
            assert job["status"] == "partial"
            assert job["playlist_url"] is None
            assert len(job["songs"]) == 1

    asyncio.run(run())


def test_service_dynamic_import_via_sys_modules_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify web loads service.run_job dynamically when service.py exists."""
    stub_mod = types.ModuleType("service")

    async def stub_run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        emit({"type": "progress", "pct": 100, "hits": 1, "eta": 0})
        return {
            "songs": [{"song": "Stub Song", "artist": "Stub Artist", "pos": 10, "status": "recognized", "uri": None}],
            "playlist_url": None,
            "status": "completed",
        }

    stub_mod.run_job = stub_run_job
    monkeypatch.setitem(sys.modules, "service", stub_mod)

    async def run():
        app = create_app(_make_settings(tmp_path))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/stub01", "action": "shazam", "spotify": False},
            )
            assert r.status_code == 200
            job_id = r.json()["job_id"]
            await asyncio.sleep(0.05)

            job = (await client.get(f"/api/jobs/{job_id}")).json()
            assert job["status"] == "completed"
            assert job["songs"][0]["song"] == "Stub Song"

    asyncio.run(run())


def test_download_subprocesses_use_music_build_command_env_and_closed_stdin(tmp_path: Path):
    calls: list[dict] = []

    async def fake_subprocess_exec(*cmd, **kwargs):
        calls.append({"cmd": list(cmd), "kwargs": kwargs})
        return _FakeProcess(
            chunks=[
                b"[1/2] Demo Song\n",
                b"  Demo Song 50%\r  Demo Song 100%\n",
                b"Debug token=topsecret_token_999 client_secret=shh_secret\n",
            ],
            returncode=0,
        )

    cases = [
        ("https://www.youtube.com/watch?v=yt1", "download", music.build_command("https://www.youtube.com/watch?v=yt1", "1")),
        (
            "https://www.youtube.com/watch?v=yt4",
            "scrape_download",
            music.build_command("https://www.youtube.com/watch?v=yt4", "4"),
        ),
        ("https://open.spotify.com/playlist/sp1", "download", music.build_command("https://open.spotify.com/playlist/sp1")),
        ("https://artist.bandcamp.com/album/bc1", "download", music.build_command("https://artist.bandcamp.com/album/bc1")),
        ("https://soundcloud.com/a/sc1", "download", music.build_command("https://soundcloud.com/a/sc1")),
        ("https://www.instagram.com/reel/ig1/", "download", music.build_command("https://www.instagram.com/reel/ig1/")),
    ]

    async def run():
        app = create_app(_make_settings(tmp_path, subprocess_exec=fake_subprocess_exec))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            with patch("web.app.pick_folder", return_value=tmp_path):
                picked = await client.post("/api/folders/pick", headers={"X-YT-Folder": "pick"})
            for idx, (url, action, expected_cmd) in enumerate(cases):
                folder_id = picked.json()["id"] if idx % 2 == 0 else None
                resp = await client.post("/api/jobs", json={"url": url, "action": action, "folder_id": folder_id})
                assert resp.status_code == 200
                job_id = resp.json()["job_id"]
                await asyncio.sleep(0.05)

                job = (await client.get(f"/api/jobs/{job_id}")).json()
                assert job["status"] == "completed"
                assert job["progress"]["pct"] == 100
                assert any("[REDACTED]" in line for line in job["logs"])
                assert all("topsecret_token_999" not in line for line in job["logs"])
                assert all("shh_secret" not in line for line in job["logs"])

                call = calls[idx]
                assert call["cmd"] == expected_cmd
                assert call["kwargs"]["stdin"] == asyncio.subprocess.DEVNULL
                env = call["kwargs"]["env"]
                assert env["YT_TOOL_WEB"] == "1"
                assert env.get("YT_DOWNLOAD_DIR") == (str(tmp_path) if folder_id else None)
                cache_env = Path(env["SPOTIFY_TOKEN_CACHE"])
                assert cache_env.is_absolute()
                assert cache_env == (tmp_path / ".cache").resolve()

    asyncio.run(run())


def test_download_nonzero_exit_marks_job_failed(tmp_path: Path):
    async def failing_subprocess(*_cmd, **_kwargs):
        return _FakeProcess(chunks=[b"ERROR: download failed\n"], returncode=1)

    async def run():
        app = create_app(_make_settings(tmp_path, subprocess_exec=failing_subprocess))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/fail1", "action": "download"},
            )
            assert r.status_code == 200
            job_id = r.json()["job_id"]
            await asyncio.sleep(0.05)

            job = (await client.get(f"/api/jobs/{job_id}")).json()
            assert job["status"] == "failed"
            assert "1" in (job["error"] or "")

    asyncio.run(run())


def test_sse_events_replay_last_event_id_and_subscriber_cleanup(tmp_path: Path):
    async def fake_run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        emit({"type": "progress", "pct": 30, "hits": 1, "eta": 40})
        emit({"type": "song", "song": "Song 1", "artist": "Artist 1", "pos": 15, "status": "recognized", "uri": None})
        emit({"type": "log", "message": "掃描中"})
        return {
            "songs": [{"song": "Song 1", "artist": "Artist 1", "pos": 15, "status": "recognized", "uri": None}],
            "playlist_url": None,
            "status": "completed",
        }

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=fake_run_job))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/sse123", "action": "shazam", "spotify": False},
            )
            job_id = r.json()["job_id"]
            await asyncio.sleep(0.05)

            # Full SSE replay
            sse_full = await client.get(f"/api/jobs/{job_id}/events")
            assert sse_full.status_code == 200
            assert "text/event-stream" in sse_full.headers["content-type"]
            assert "retry: 3000" in sse_full.text
            events = _parse_sse(sse_full.text)
            event_names = [e["event"] for e in events]
            assert "progress" in event_names
            assert "song" in event_names
            assert "log" in event_names
            assert event_names[-1] == "done"

            # Reconnect via Last-Event-ID header (skip first 3 events)
            cutoff_id = events[2]["id"]
            sse_resume = await client.get(
                f"/api/jobs/{job_id}/events",
                headers={"Last-Event-ID": str(cutoff_id)},
            )
            resumed = _parse_sse(sse_resume.text)
            assert len(resumed) > 0
            assert all(e["id"] > cutoff_id for e in resumed)
            assert resumed[-1]["event"] == "done"

            # Reconnect via query param after final event yields no duplicate events
            final_id = events[-1]["id"]
            sse_caught_up = await client.get(f"/api/jobs/{job_id}/events?last_event_id={final_id}")
            assert _parse_sse(sse_caught_up.text) == []

            # Subscriber set must be cleaned up (zero leaked queues)
            job_rec = app.state.job_manager.get_job(job_id)
            assert len(job_rec.subscribers) == 0

    asyncio.run(run())


def test_cancel_running_service_and_download_jobs(tmp_path: Path):
    started = asyncio.Event()

    async def slow_service(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        started.set()
        await asyncio.sleep(60)
        return {"songs": [], "playlist_url": None, "status": "completed"}

    created_procs: list[_FakeProcess] = []

    async def slow_subprocess(*_cmd, **_kwargs):
        proc = _FakeProcess(chunks=[b"starting download...\n"], block_until_terminated=True)
        created_procs.append(proc)
        return proc

    async def run():
        app = create_app(
            _make_settings(
                tmp_path,
                service_runner=slow_service,
                subprocess_exec=slow_subprocess,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            # 1. Cancel running service job
            r1 = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/cancel1", "action": "shazam", "spotify": False},
            )
            job1 = r1.json()["job_id"]
            await asyncio.wait_for(started.wait(), timeout=2.0)

            c1 = await client.post(f"/api/jobs/{job1}/cancel")
            assert c1.status_code == 200
            assert c1.json()["status"] == "cancelled"
            assert c1.json()["cancelled"] is True
            assert (await client.get(f"/api/jobs/{job1}")).json()["status"] == "cancelled"

            # 2. Cancel running download subprocess
            r2 = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/cancel2", "action": "download"},
            )
            job2 = r2.json()["job_id"]
            await asyncio.sleep(0.05)

            c2 = await client.post(f"/api/jobs/{job2}/cancel")
            assert c2.status_code == 200
            assert c2.json()["status"] == "cancelled"
            assert created_procs[0].terminated is True

            # 3. Cancel unknown job -> 404
            c3 = await client.post("/api/jobs/nonexistent/cancel")
            assert c3.status_code == 404

    asyncio.run(run())


def test_tracklist_export_txt_csv_and_formula_injection_protection(tmp_path: Path):
    async def fake_run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        return {
            "songs": [
                {
                    "song": "=CMD|'/C calc'!A0",
                    "artist": "+BadArtist",
                    "pos": 65,
                    "status": "spotify",
                    "uri": "spotify:track:4uLU6hMCjMI75M1A2tKUQC",
                },
                {
                    "song": "Normal Track",
                    "artist": "Clean Artist",
                    "pos": 130,
                    "status": "not_found",
                    "uri": None,
                },
            ],
            "playlist_url": "https://open.spotify.com/playlist/test1234567890",
            "status": "completed",
        }

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=fake_run_job))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/exp01", "action": "shazam", "playlist_name": "Export Set", "spotify": False},
            )
            job_id = r.json()["job_id"]
            await asyncio.sleep(0.05)

            # TXT export
            txt_resp = await client.get(f"/api/jobs/{job_id}/tracklist?format=txt")
            assert txt_resp.status_code == 200
            assert "text/plain" in txt_resp.headers["content-type"]
            assert f'tracklist_{job_id}.txt' in txt_resp.headers["content-disposition"]
            assert "# Export Set" in txt_resp.text
            assert "[01:05]" in txt_resp.text
            assert "Normal Track - Clean Artist" in txt_resp.text
            assert "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC" in txt_resp.text

            # CSV export with formula injection neutralization
            csv_resp = await client.get(f"/api/jobs/{job_id}/tracklist?format=csv")
            assert csv_resp.status_code == 200
            assert "text/csv" in csv_resp.headers["content-type"]
            rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
            assert len(rows) == 2
            assert rows[0]["song"].startswith("'=CMD")
            assert rows[0]["artist"].startswith("'+BadArtist")
            assert rows[0]["spotify_url"] == "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
            assert rows[1]["song"] == "Normal Track"

            # Unsupported format -> 400
            bad_fmt = await client.get(f"/api/jobs/{job_id}/tracklist?format=xml")
            assert bad_fmt.status_code == 400

            # Unknown job -> 404
            missing = await client.get("/api/jobs/missing/tracklist?format=txt")
            assert missing.status_code == 404

    asyncio.run(run())


def test_job_cleanup_evicts_expired_finished_jobs_with_mocked_clock(tmp_path: Path):
    now = [1000.0]

    async def fast_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        return {"songs": [], "playlist_url": None, "status": "completed"}

    async def run():
        app = create_app(
            _make_settings(
                tmp_path,
                service_runner=fast_job,
                job_ttl_seconds=60.0,
                clock=lambda: now[0],
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r1 = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/ttl1", "action": "cards", "spotify": False},
            )
            job1 = r1.json()["job_id"]
            await asyncio.sleep(0.05)
            assert (await client.get(f"/api/jobs/{job1}")).status_code == 200

            # Advance mocked clock past TTL and trigger cleanup via new job / list
            now[0] += 120.0
            list_resp = await client.get("/api/jobs")
            assert list_resp.status_code == 200
            assert list_resp.json()["jobs"] == []
            assert (await client.get(f"/api/jobs/{job1}")).status_code == 404

    asyncio.run(run())


def test_live_sse_streaming_threadsafe_emit_and_disconnect_cleanup(tmp_path: Path):
    """Verify thread-safe sync emit, live SSE delivery, keepalive, and disconnect cleanup."""
    allow_finish = asyncio.Event()

    async def live_service(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        # Emit from a worker thread to verify thread-safety of synchronous emit callback
        await asyncio.to_thread(emit, {"type": "progress", "pct": 25, "hits": 1, "eta": 30})
        await asyncio.to_thread(
            emit,
            {
                "type": "song",
                "song": "Thread Song",
                "artist": "Worker Artist",
                "pos": 20,
                "status": "recognized",
                "uri": None,
            },
        )
        await allow_finish.wait()
        emit({"type": "log", "message": "全部完成"})
        return {
            "songs": [
                {
                    "song": "Thread Song",
                    "artist": "Worker Artist",
                    "pos": 20,
                    "status": "recognized",
                    "uri": None,
                }
            ],
            "playlist_url": None,
            "status": "completed",
        }

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=live_service, heartbeat_interval=0.05))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            r = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/live1", "action": "shazam", "spotify": False},
            )
            job_id = r.json()["job_id"]
            job_rec = app.state.job_manager.get_job(job_id)

            # Subscribe directly to verify mid-stream disconnect cleans up subscriber while job keeps running
            stream = app.state.job_manager.subscribe(job_rec)
            first_frame = await anext(stream)
            assert first_frame == "retry: 3000\n\n"
            assert len(job_rec.subscribers) == 1
            await stream.aclose()
            assert len(job_rec.subscribers) == 0
            assert not job_rec.is_terminal

            # Finish job and verify thread-safe emitted song + log arrived cleanly
            allow_finish.set()
            await asyncio.sleep(0.05)

            detail = (await client.get(f"/api/jobs/{job_id}")).json()
            assert detail["status"] == "completed"
            assert len(detail["songs"]) == 1
            assert detail["songs"][0]["song"] == "Thread Song"
            assert "全部完成" in detail["logs"]

    asyncio.run(run())
