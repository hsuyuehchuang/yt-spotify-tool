"""Interface contract & post-merge integration tests for service.py and Web GUI.

Contract specification verified here:
  - music.detect_platform(url) -> lowercase platform name or None
  - actions: 'download' (all 5 platforms), 'scrape_download' / 'cards' / 'shazam' (YouTube only)
  - service.run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False)
      * async coroutine handling 'cards' and 'shazam'
      * emit(dict) synchronous callback:
          - type='progress': pct (0-100), hits, eta (seconds or None)
          - type='song': song, artist, pos, status, uri
          - type='log': message
      * returns dict: songs (list), playlist_url (str|None), status ('completed'|'partial'|'failed')
  - Web FastAPI endpoints:
      * POST /api/resolve {url} -> {platform, actions: list[str]}
      * POST /api/jobs {url, action, playlist_name?, fine?, refresh?, acrcloud?, spotify?} -> {job_id}
      * GET  /api/jobs/{id} -> {status, songs, ...}
      * GET  /api/jobs/{id}/events -> text/event-stream (SSE)
      * POST /api/jobs/{id}/cancel
      * GET  /api/jobs/{id}/tracklist?format=txt|csv
      * GET  /api/auth/status -> {authenticated: bool}
      * GET  /login, GET /callback

Note: On the qa-tests branch prior to merging core-opt and web-gui, live module
integration tests skip cleanly with explicit PENDING INTEGRATION notices while
schema validator tests and local loopback mock-contract tests run immediately.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audio_source  # noqa: E402
import qa_env  # noqa: E402
import qa_playwright_e2e as qa_e2e  # noqa: E402

VALID_JOB_STATUSES = {"completed", "partial", "failed"}
VALID_ACTIONS_ALL = {"download", "scrape_download", "cards", "shazam"}


def validate_emit_event(event: dict) -> list[str]:
    """Return a list of contract violation strings (empty means valid)."""
    errors: list[str] = []
    if not isinstance(event, dict):
        return [f"event must be dict, got {type(event).__name__}"]
    etype = event.get("type")
    if etype == "progress":
        pct = event.get("pct")
        if not isinstance(pct, (int, float)) or not (0 <= pct <= 100):
            errors.append(f"progress.pct must be in 0..100, got {pct!r}")
        hits = event.get("hits")
        if not isinstance(hits, int) or hits < 0:
            errors.append(f"progress.hits must be non-negative int, got {hits!r}")
        eta = event.get("eta")
        if eta is not None and not isinstance(eta, (int, float)):
            errors.append(f"progress.eta must be number or None, got {eta!r}")
    elif etype == "song":
        for req in ("song", "artist", "pos", "status", "uri"):
            if req not in event:
                errors.append(f"song event missing key {req!r}")
        if not isinstance(event.get("song"), str) or not event.get("song"):
            errors.append(f"song.song must be non-empty str, got {event.get('song')!r}")
        if not isinstance(event.get("artist"), str):
            errors.append(f"song.artist must be str, got {event.get('artist')!r}")
        pos = event.get("pos")
        if pos is not None and not isinstance(pos, (int, float)):
            errors.append(f"song.pos must be number or None, got {pos!r}")
    elif etype == "log":
        if not isinstance(event.get("message"), str):
            errors.append(f"log.message must be str, got {event.get('message')!r}")
    else:
        errors.append(f"unknown emit event type: {etype!r}")
    return errors


def validate_run_job_result(result: dict) -> list[str]:
    """Validate service.run_job return dict against the agreed contract."""
    errors: list[str] = []
    if not isinstance(result, dict):
        return [f"result must be dict, got {type(result).__name__}"]
    for key in ("songs", "playlist_url", "status"):
        if key not in result:
            errors.append(f"result missing required key {key!r}")
    if not isinstance(result.get("songs"), list):
        errors.append(f"result.songs must be list, got {type(result.get('songs')).__name__}")
    purl = result.get("playlist_url")
    if purl is not None and not isinstance(purl, str):
        errors.append(f"result.playlist_url must be str or None, got {purl!r}")
    status = result.get("status")
    if status not in VALID_JOB_STATUSES:
        errors.append(f"result.status must be in {sorted(VALID_JOB_STATUSES)}, got {status!r}")
    return errors


class ContractValidatorAndMockServerTests(unittest.TestCase):
    """Always-runnable offline contract schema & loopback mock API/SSE verification."""

    def setUp(self):
        self._ctx = qa_env.isolated_workspace()
        self.env = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)

    def test_emit_and_result_contract_validators(self):
        self.assertEqual(validate_emit_event({"type": "progress", "pct": 0, "hits": 0, "eta": None}), [])
        self.assertEqual(validate_emit_event({"type": "progress", "pct": 75.5, "hits": 3, "eta": 18}), [])
        self.assertEqual(
            validate_emit_event({
                "type": "song", "song": "Track", "artist": "Artist",
                "pos": 12.0, "status": "recognized", "uri": None,
            }),
            [],
        )
        self.assertEqual(validate_emit_event({"type": "log", "message": "Scanning..."}), [])

        # Invalid cases caught
        self.assertTrue(validate_emit_event({"type": "progress", "pct": 120, "hits": 0, "eta": None}))
        self.assertTrue(validate_emit_event({"type": "song", "song": "OnlyTitle"}))
        self.assertTrue(validate_emit_event({"type": "log"}))

        self.assertEqual(
            validate_run_job_result({"songs": [], "playlist_url": None, "status": "completed"}),
            [],
        )
        self.assertTrue(validate_run_job_result({"songs": [], "playlist_url": None, "status": "unknown"}))

    def test_loopback_mock_server_satisfies_full_web_contract(self):
        server, _state, base_url = qa_e2e.start_mock_server()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with httpx.Client(base_url=base_url, follow_redirects=False, timeout=5.0) as client:
            # 1. /api/resolve for all 5 platforms + unknown
            yt = client.post("/api/resolve", json={"url": "https://www.youtube.com/watch?v=abc"}).json()
            self.assertEqual(yt["platform"], "youtube")
            self.assertEqual(set(yt["actions"]), VALID_ACTIONS_ALL)

            for plat, url in (
                ("spotify", "https://open.spotify.com/playlist/123"),
                ("bandcamp", "https://artist.bandcamp.com/album/demo"),
                ("soundcloud", "https://soundcloud.com/artist/song"),
                ("instagram", "https://www.instagram.com/reel/demo/"),
            ):
                r = client.post("/api/resolve", json={"url": url}).json()
                self.assertEqual(r["platform"], plat)
                self.assertEqual(r["actions"], ["download"])

            unknown = client.post("/api/resolve", json={"url": "https://example.org/unknown"}).json()
            self.assertIsNone(unknown["platform"])
            self.assertEqual(unknown["actions"], [])

            # 2. /api/jobs + GET /api/jobs/{id} + SSE /events
            job_id = client.post(
                "/api/jobs",
                json={"url": "https://www.youtube.com/watch?v=abc", "action": "shazam", "spotify": False},
            ).json()["job_id"]
            self.assertTrue(job_id)

            detail = client.get(f"/api/jobs/{job_id}").json()
            self.assertIn("status", detail)
            self.assertIsInstance(detail["songs"], list)

            sse_resp = client.get(f"/api/jobs/{job_id}/events")
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("text/event-stream", sse_resp.headers.get("content-type", ""))
            events = [
                json.loads(line[6:])
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            types = [e["type"] for e in events]
            self.assertIn("progress", types)
            self.assertIn("song", types)
            self.assertIn("log", types)
            for ev in events:
                if ev["type"] != "done":
                    self.assertEqual(validate_emit_event(ev), [], f"Invalid SSE event: {ev}")

            # 3. Tracklist txt & csv
            txt = client.get(f"/api/jobs/{job_id}/tracklist?format=txt")
            csv_r = client.get(f"/api/jobs/{job_id}/tracklist?format=csv")
            self.assertEqual(txt.status_code, 200)
            self.assertIn("Afterhours Drive", txt.text)
            self.assertEqual(csv_r.status_code, 200)
            self.assertIn("song,artist", csv_r.text)

            # 4. Cancel endpoint
            slow_id = client.post(
                "/api/jobs",
                json={"url": "https://www.youtube.com/watch?v=slow1", "action": "shazam"},
            ).json()["job_id"]
            cancel_r = client.post(f"/api/jobs/{slow_id}/cancel")
            self.assertEqual(cancel_r.status_code, 200)

            # 5. Auth status + /login + /callback
            self.assertEqual(client.get("/api/auth/status").json(), {"authenticated": False})
            login_r = client.get("/login")
            self.assertIn(login_r.status_code, (302, 303, 307))
            cb_r = client.get(login_r.headers["location"])
            self.assertIn(cb_r.status_code, (200, 302, 303, 307))
            self.assertEqual(client.get("/api/auth/status").json(), {"authenticated": True})


class ServiceModuleContractTests(unittest.TestCase):
    """Post-merge contract tests for service.py (skips cleanly until core-opt is merged)."""

    def setUp(self):
        self._ctx = qa_env.isolated_workspace()
        self.env = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.service, self.skip_reason = qa_env.discover_service_module()

    def test_service_run_job_signature_and_async_contract(self):
        if self.service is None:
            self.skipTest(self.skip_reason)
        fn = self.service.run_job
        self.assertTrue(inspect.iscoroutinefunction(fn), "service.run_job must be async")
        sig = inspect.signature(fn)
        params = list(sig.parameters.keys())
        for required in ("url", "action", "playlist_name", "emit"):
            self.assertIn(required, params)
        expected_defaults = {"sp": None, "fine": False, "refresh": False, "acrcloud": False}
        for pname, pdefault in expected_defaults.items():
            self.assertIn(pname, sig.parameters)
            self.assertEqual(sig.parameters[pname].default, pdefault)

    def test_service_run_job_cards_offline_without_spotify(self):
        if self.service is None:
            self.skipTest(self.skip_reason)
        emitted: list[dict] = []
        with (
            patch.object(audio_source, "parse_playlist", return_value=("Card Mix", [{"id": "v1", "title": "Mix 1"}])),
            patch.object(
                audio_source,
                "fetch_youtube_cards",
                return_value=[{"song": "Card Song", "artist": "Card Artist", "album": None}],
            ),
        ):
            result = asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=v1",
                    "cards",
                    "Card Mix",
                    emitted.append,
                    sp=None,
                )
            )
        self.assertEqual(validate_run_job_result(result), [])
        self.assertGreaterEqual(len(result["songs"]), 1)
        for ev in emitted:
            self.assertEqual(validate_emit_event(ev), [], f"Invalid emit event: {ev}")


class WebAppContractTests(unittest.TestCase):
    """Post-merge contract tests for FastAPI Web app (skips cleanly until web-gui is merged)."""

    def setUp(self):
        self._ctx = qa_env.isolated_workspace()
        self.env = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.app, self.skip_reason = qa_env.discover_web_app()

    def test_web_resolve_and_auth_status_offline(self):
        if self.app is None:
            self.skipTest(self.skip_reason)
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            auth = client.get("/api/auth/status")
            self.assertEqual(auth.status_code, 200)
            self.assertEqual(auth.json().get("authenticated"), False)

            yt = client.post("/api/resolve", json={"url": "https://www.youtube.com/watch?v=abc"})
            self.assertEqual(yt.status_code, 200)
            yt_data = yt.json()
            self.assertEqual(yt_data.get("platform"), "youtube")
            self.assertEqual(set(yt_data.get("actions") or []), VALID_ACTIONS_ALL)

            sp = client.post("/api/resolve", json={"url": "https://open.spotify.com/playlist/abc"})
            self.assertEqual(sp.status_code, 200)
            self.assertEqual(sp.json().get("platform"), "spotify")
            self.assertEqual(sp.json().get("actions"), ["download"])


if __name__ == "__main__":
    unittest.main()
