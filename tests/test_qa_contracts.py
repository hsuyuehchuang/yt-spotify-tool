"""Integrated interface contract tests for service.py and Web FastAPI app.

Runs 100% offline with zero skipped tests by staging pure source files (from local
merged repo or read-only sibling core-opt / web-gui worktrees) into an isolated
temporary directory with a synthetic credential-free config.py, mocked external
services/subprocesses/OAuth, and Host/Origin-compliant TestClient requests.

Contract verified:
  - music.detect_platform(url) -> lowercase platform or None (strict host boundary)
  - actions: 'download' (all 5 platforms), 'scrape_download' / 'cards' / 'shazam' (YouTube only)
  - service.run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False)
      * async coroutine handling 'cards' and 'shazam'
      * emit(dict) synchronous callback:
          - type='progress': pct (0-100), hits, eta (seconds or None)
          - type='song': song, artist, pos, status, uri
          - type='log': message
      * returns dict: songs (list), playlist_url (str|None), status ('completed'|'partial'|'failed')
  - Web FastAPI endpoints (with LocalSecurityMiddleware Host/Origin enforcement):
      * GET  /, /static/app.js, /static/styles.css
      * POST /api/resolve {url} -> {platform, actions: list[str]}
      * POST /api/jobs {url, action, playlist_name?, fine?, refresh?, acrcloud?, spotify?} -> {job_id}
      * GET  /api/jobs/{id} -> {status, songs, ...}
      * GET  /api/jobs/{id}/events -> text/event-stream (SSE + Last-Event-ID replay)
      * POST /api/jobs/{id}/cancel
      * GET  /api/jobs/{id}/tracklist?format=txt|csv
      * GET  /api/auth/status -> {authenticated: bool}
      * GET  /login, GET /callback, POST /api/auth/logout
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import qa_env  # noqa: E402
import qa_playwright_e2e as qa_e2e  # noqa: E402

VALID_JOB_STATUSES = {"completed", "partial", "failed"}
VALID_ACTIONS_ALL = {"download", "scrape_download", "cards", "shazam"}

LOCAL_BASE_URL = "http://127.0.0.1:8888"
LOCAL_ORIGIN_HEADERS = {
    "Host": "127.0.0.1:8888",
    "Origin": LOCAL_BASE_URL,
}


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


def _parse_sse_frames(raw_text: str) -> list[dict]:
    """Parse SSE text into a list of {'id', 'event', 'data'} frames."""
    frames: list[dict] = []
    cur: dict = {}
    for line in raw_text.splitlines():
        if not line:
            if cur:
                frames.append(cur)
                cur = {}
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            cur["id"] = int(line[3:].strip())
        elif line.startswith("event:"):
            cur["event"] = line[6:].strip()
        elif line.startswith("data:"):
            cur["data"] = json.loads(line[5:].strip())
    if cur:
        frames.append(cur)
    return frames


class ContractSchemaTests(unittest.TestCase):
    """Offline schema validator self-checks."""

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

        self.assertTrue(validate_emit_event({"type": "progress", "pct": 120, "hits": 0, "eta": None}))
        self.assertTrue(validate_emit_event({"type": "song", "song": "OnlyTitle"}))
        self.assertTrue(validate_emit_event({"type": "log"}))
        self.assertEqual(
            validate_run_job_result({"songs": [], "playlist_url": None, "status": "completed"}),
            [],
        )
        self.assertTrue(validate_run_job_result({"songs": [], "playlist_url": None, "status": "unknown"}))


class ServiceIntegrationContractTests(unittest.TestCase):
    """Offline integration tests against the real staged service.py (0 skips)."""

    def setUp(self):
        self._ctx = qa_env.staged_integrated_env()
        self.staged = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.service = self.staged["service"]

    def test_service_run_job_signature_and_async_contract(self):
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

    def test_service_run_job_cards_without_and_with_mock_spotify(self):
        audio_source = sys.modules["audio_source"]
        youtube_cards = sys.modules["youtube_cards"]
        spotify_client = sys.modules["spotify_client"]

        cards_payload = [
            {"song": "Existing Track", "artist": "DJ A", "album": None},
            {"song": "Fresh Track", "artist": "DJ B", "album": None},
        ]

        # 1) sp=None -> recognize-only mode
        emitted_no_sp: list[dict] = []
        with (
            patch.object(audio_source, "parse_playlist", return_value=("Card Mix", [{"id": "v1", "title": "Mix 1"}])),
            patch.object(youtube_cards, "fetch_youtube_cards", return_value=cards_payload),
        ):
            res_no_sp = asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=v1",
                    "cards",
                    "Card Mix",
                    emitted_no_sp.append,
                    sp=None,
                    refresh=True,
                )
            )
        self.assertEqual(validate_run_job_result(res_no_sp), [])
        self.assertEqual(res_no_sp["status"], "completed")
        self.assertIsNone(res_no_sp["playlist_url"])
        self.assertEqual([s["status"] for s in res_no_sp["songs"]], ["recognized", "recognized"])
        for ev in emitted_no_sp:
            self.assertEqual(validate_emit_event(ev), [], f"Invalid emit event: {ev}")

        # 2) Mock authorized Spotipy client -> existing URI deduped, new URI added
        sp = MagicMock()
        sp.me.return_value = {"id": "qa_user"}
        sp.current_user_playlists.return_value = {
            "items": [{
                "id": "pl_cards",
                "name": "Card Mix",
                "owner": {"id": "qa_user"},
                "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_cards"},
            }],
            "next": None,
        }
        sp.playlist_items.return_value = {
            "items": [{"item": {"uri": "spotify:track:exist1"}}],
            "next": None,
        }

        def fake_search(_sp, song, _artist, cache=None):
            if song == "Existing Track":
                return {"uri": "spotify:track:exist1", "name": song, "artists": [{"name": "DJ A"}]}
            return {"uri": "spotify:track:fresh2", "name": song, "artists": [{"name": "DJ B"}]}

        emitted_sp: list[dict] = []
        with (
            patch.object(audio_source, "parse_playlist", return_value=("Card Mix", [{"id": "v1", "title": "Mix 1"}])),
            patch.object(youtube_cards, "fetch_youtube_cards", return_value=cards_payload),
            patch.object(spotify_client, "search_track", side_effect=fake_search),
        ):
            res_sp = asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=v1",
                    "cards",
                    "Card Mix",
                    emitted_sp.append,
                    sp=sp,
                    refresh=True,
                )
            )
        self.assertEqual(validate_run_job_result(res_sp), [])
        self.assertEqual(res_sp["status"], "completed")
        self.assertEqual(res_sp["playlist_url"], "https://open.spotify.com/playlist/pl_cards")
        self.assertEqual([s["status"] for s in res_sp["songs"]], ["already_exists", "spotify"])
        sp.playlist_add_items.assert_called_once_with("pl_cards", ["spotify:track:fresh2"])

    def test_service_run_job_shazam_progress_song_log_and_blocked_partial(self):
        audio_source = sys.modules["audio_source"]
        slicer = sys.modules["slicer"]
        recognizer = sys.modules["recognizer"]

        fake_audio = self.staged["work"] / "shazam_tmp.webm"
        fake_audio.write_bytes(b"fake-audio")

        async def fake_rec_ok(chunk):
            if chunk == b"w0":
                return {"track_id": "t1", "title": "Midnight Groove", "artist": "DJ QA", "source": "Shazam"}
            return None

        call_idx = {"n": 0}

        def fake_cut(_path, start, _dur):
            idx = call_idx["n"]
            call_idx["n"] += 1
            return f"w{idx}".encode("ascii")

        emitted: list[dict] = []
        fake_chain = MagicMock()
        fake_chain.recognize = fake_rec_ok
        fake_chain.engines = []

        with (
            patch.object(audio_source, "parse_playlist", return_value=("DJ Set", [{"id": "v_ok", "title": "Set 1"}])),
            patch.object(audio_source, "fetch_youtube_cards", return_value=[]),
            patch.object(audio_source, "download_audio", return_value=str(fake_audio)),
            patch.object(slicer, "probe_duration", return_value=60.0),
            patch.object(slicer, "cut", side_effect=fake_cut),
            patch.object(self.service, "build_recognizer", return_value=fake_chain),
        ):
            res = asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=v_ok",
                    "shazam",
                    "DJ Set",
                    emitted.append,
                    sp=None,
                    fine=False,
                    refresh=True,
                )
            )
        self.assertEqual(validate_run_job_result(res), [])
        self.assertEqual(res["status"], "completed")
        self.assertEqual([s["song"] for s in res["songs"]], ["Midnight Groove"])
        types = {e["type"] for e in emitted}
        self.assertTrue({"progress", "song", "log"}.issubset(types))
        for ev in emitted:
            self.assertEqual(validate_emit_event(ev), [], f"Invalid emit event: {ev}")
        self.assertFalse(fake_audio.exists(), "Temp audio file must be cleaned up")

        # Rate-limited mid-video after 1 hit -> status == 'partial' with partial song preserved
        fake_audio2 = self.staged["work"] / "shazam_blk.webm"
        fake_audio2.write_bytes(b"fake-audio")
        blk_step = {"n": 0}

        async def fake_rec_block(_chunk):
            blk_step["n"] += 1
            if blk_step["n"] == 1:
                return {"track_id": "p1", "title": "Saved Before Block", "artist": "DJ QA", "source": "Shazam"}
            raise recognizer.RecognitionBlocked(reason="HTTP 429")

        fake_chain2 = MagicMock()
        fake_chain2.recognize = fake_rec_block
        fake_chain2.engines = []

        with (
            patch.object(audio_source, "parse_playlist", return_value=("DJ Set 2", [{"id": "v_blk", "title": "Set 2"}])),
            patch.object(audio_source, "fetch_youtube_cards", return_value=[]),
            patch.object(audio_source, "download_audio", return_value=str(fake_audio2)),
            patch.object(slicer, "probe_duration", return_value=90.0),
            patch.object(slicer, "cut", return_value=b"wav"),
            patch.object(self.service, "build_recognizer", return_value=fake_chain2),
        ):
            res_partial = asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=v_blk",
                    "shazam",
                    "DJ Set 2",
                    lambda _e: None,
                    sp=None,
                    refresh=True,
                )
            )
        self.assertEqual(validate_run_job_result(res_partial), [])
        self.assertEqual(res_partial["status"], "partial")
        self.assertEqual([s["song"] for s in res_partial["songs"]], ["Saved Before Block"])

    def test_service_run_job_rejects_invalid_action_and_non_youtube_url(self):
        with self.assertRaises(ValueError):
            asyncio.run(
                self.service.run_job(
                    "https://www.youtube.com/watch?v=abc",
                    "download",
                    None,
                    lambda _e: None,
                )
            )

        res = asyncio.run(
            self.service.run_job(
                "https://open.spotify.com/playlist/123",
                "shazam",
                None,
                lambda _e: None,
            )
        )
        self.assertEqual(validate_run_job_result(res), [])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["songs"], [])


class WebAppIntegrationContractTests(unittest.TestCase):
    """Offline integration tests against the real staged web/app.py (0 skips)."""

    def setUp(self):
        self._ctx = qa_env.staged_integrated_env()
        self.staged = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)

    def _build_client(self, *, service_runner=None, subprocess_exec=None) -> TestClient:
        web_app_mod = self.staged["web_app"]

        def oauth_factory(**kwargs):
            return qa_e2e.MockSpotifyOAuth(base_url=LOCAL_BASE_URL, **kwargs)

        settings = web_app_mod.WebSettings(
            host="127.0.0.1",
            port=8888,
            allowed_hosts={"127.0.0.1:8888", "127.0.0.1"},
            allowed_origins={LOCAL_BASE_URL},
            spotify_client_id="qa-dummy-client-id",
            spotify_client_secret="qa-dummy-client-secret",
            spotify_redirect_uri=f"{LOCAL_BASE_URL}/callback",
            token_cache_path=self.staged["token_cache"],
            allow_config_fallback=False,
            heartbeat_interval=5.0,
            oauth_factory=oauth_factory,
            service_runner=service_runner or qa_e2e.mock_service_runner,
            subprocess_exec=subprocess_exec or qa_e2e.mock_subprocess_exec,
        )
        app = web_app_mod.create_app(settings)
        client = TestClient(app, base_url=LOCAL_BASE_URL)
        self.addCleanup(client.close)
        return client

    def test_web_host_origin_referer_and_security_headers(self):
        client = self._build_client()

        # Compliant Host + Origin accepted with full security headers
        ok_html = client.get("/", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(ok_html.status_code, 200)
        self.assertEqual(ok_html.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(ok_html.headers.get("x-frame-options"), "DENY")
        self.assertEqual(ok_html.headers.get("referrer-policy"), "no-referrer")
        self.assertIn("default-src 'self'", ok_html.headers.get("content-security-policy", ""))

        # Spoofed Host rejected (403)
        bad_host = client.get("/api/auth/status", headers={"Host": "evil.example:8888"})
        self.assertEqual(bad_host.status_code, 403)

        # Spoofed Origin rejected (403)
        bad_origin = client.post(
            "/api/resolve",
            json={"url": "https://www.youtube.com/watch?v=abc"},
            headers={"Host": "127.0.0.1:8888", "Origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        # Spoofed Referer on POST rejected (403)
        bad_referer = client.post(
            "/api/resolve",
            json={"url": "https://www.youtube.com/watch?v=abc"},
            headers={"Host": "127.0.0.1:8888", "Referer": "https://evil.example/phish"},
        )
        self.assertEqual(bad_referer.status_code, 403)

    def test_web_static_assets_served_locally(self):
        client = self._build_client()
        for path, ctype_part, marker in (
            ("/", "text/html", "YT Music Tools"),
            ("/static/app.js", "javascript", "resolveCurrentUrl"),
            ("/static/styles.css", "text/css", ".app-shell"),
        ):
            with self.subTest(path=path):
                r = client.get(path, headers={"Host": "127.0.0.1:8888"})
                self.assertEqual(r.status_code, 200)
                self.assertIn(ctype_part, r.headers.get("content-type", "").lower())
                self.assertIn(marker, r.text)

    def test_web_resolve_five_platforms_and_spoofed_urls(self):
        client = self._build_client()

        yt = client.post(
            "/api/resolve",
            json={"url": "https://www.youtube.com/watch?v=abc"},
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(yt.status_code, 200)
        self.assertEqual(yt.json()["platform"], "youtube")
        self.assertEqual(set(yt.json()["actions"]), VALID_ACTIONS_ALL)

        for plat, url in (
            ("spotify", "https://open.spotify.com/playlist/123"),
            ("bandcamp", "https://artist.bandcamp.com/album/demo"),
            ("soundcloud", "https://soundcloud.com/artist/song"),
            ("instagram", "https://www.instagram.com/reel/demo/"),
        ):
            with self.subTest(platform=plat):
                r = client.post("/api/resolve", json={"url": url}, headers=LOCAL_ORIGIN_HEADERS)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["platform"], plat)
                self.assertEqual(r.json()["actions"], ["download"])

        spoofed = client.post(
            "/api/resolve",
            json={"url": "https://evil.example/?q=youtube.com"},
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(spoofed.status_code, 200)
        self.assertIsNone(spoofed.json()["platform"])
        self.assertEqual(spoofed.json()["actions"], [])

        bad_scheme = client.post(
            "/api/resolve",
            json={"url": "file:///etc/passwd"},
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(bad_scheme.status_code, 400)

    def test_web_service_job_sse_replay_tracklist_and_cancel(self):
        async def fast_runner(url, action, playlist_name, emit, **_kwargs):
            emit({"type": "log", "message": "Starting fast job"})
            if "slowCancel" in url:
                emit({"type": "progress", "pct": 15, "hits": 0, "eta": 90})
                await asyncio.Event().wait()
                return {"status": "partial", "songs": [], "playlist_url": None}
            emit({"type": "progress", "pct": 50, "hits": 1, "eta": 10})
            s1 = {
                "song": "Afterhours Drive",
                "artist": "Low Heat",
                "pos": 12.0,
                "status": "recognized",
                "uri": None,
            }
            s2 = {
                "song": "=SUM(A1:A2)",
                "artist": "Formula Artist",
                "pos": 45.0,
                "status": "not_found",
                "uri": None,
            }
            emit({"type": "song", **s1})
            emit({"type": "song", **s2})
            emit({"type": "progress", "pct": 100, "hits": 2, "eta": 0})
            return {"status": "completed", "songs": [s1, s2], "playlist_url": None}

        client = self._build_client(service_runner=fast_runner)

        # 1) Create shazam job (spotify=False)
        created = client.post(
            "/api/jobs",
            json={
                "url": "https://www.youtube.com/watch?v=fast1",
                "action": "shazam",
                "playlist_name": "QA Set",
                "fine": True,
                "refresh": True,
                "spotify": False,
            },
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(created.status_code, 200)
        job_id = created.json()["job_id"]

        # 2) Consume full SSE stream & verify contract frames
        sse = client.get(f"/api/jobs/{job_id}/events", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(sse.status_code, 200)
        self.assertIn("text/event-stream", sse.headers.get("content-type", ""))
        frames = _parse_sse_frames(sse.text)
        events_by_type = [f["event"] for f in frames]
        self.assertIn("progress", events_by_type)
        self.assertIn("song", events_by_type)
        self.assertIn("log", events_by_type)
        self.assertIn("done", events_by_type)
        for frame in frames:
            if frame["event"] in ("progress", "song", "log"):
                self.assertEqual(validate_emit_event(frame["data"]), [], f"Invalid SSE event: {frame}")

        # 3) Last-Event-ID replay returns only newer frames
        mid_id = frames[1]["id"]
        replay = client.get(
            f"/api/jobs/{job_id}/events",
            headers={"Host": "127.0.0.1:8888", "Last-Event-ID": str(mid_id)},
        )
        replayed_frames = _parse_sse_frames(replay.text)
        self.assertTrue(all(f["id"] > mid_id for f in replayed_frames))

        # 4) Job detail & tracklist txt/csv export (including CSV formula escaping)
        detail = client.get(f"/api/jobs/{job_id}", headers={"Host": "127.0.0.1:8888"}).json()
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(len(detail["songs"]), 2)

        txt = client.get(f"/api/jobs/{job_id}/tracklist?format=txt", headers={"Host": "127.0.0.1:8888"})
        csv_r = client.get(f"/api/jobs/{job_id}/tracklist?format=csv", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(txt.status_code, 200)
        self.assertIn("Afterhours Drive - Low Heat", txt.text)
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("'=SUM(A1:A2)", csv_r.text)

        # 5) Cancel slow job
        slow = client.post(
            "/api/jobs",
            json={"url": "https://www.youtube.com/watch?v=slowCancel", "action": "shazam", "spotify": False},
            headers=LOCAL_ORIGIN_HEADERS,
        ).json()
        cancel_r = client.post(
            f"/api/jobs/{slow['job_id']}/cancel",
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(cancel_r.status_code, 200)
        self.assertEqual(cancel_r.json()["status"], "cancelled")
        self.assertTrue(cancel_r.json()["cancelled"])

    def test_web_download_job_mocked_subprocess_and_log_redaction(self):
        async def leaky_subprocess(*_args, **_kwargs):
            class _Stdout:
                def __init__(self):
                    self._lines = [
                        b"[1/2] Downloading 50% Authorization: Bearer topsecret_token_123456\n",
                        b"[2/2] Done 100% client_secret=qa-dummy-client-secret\n",
                    ]

                async def read(self, _n=4096):
                    return self._lines.pop(0) if self._lines else b""

            class _Proc:
                def __init__(self):
                    self.stdout = _Stdout()
                    self.returncode = None

                def terminate(self):
                    self.returncode = -15

                def kill(self):
                    self.returncode = -9

                async def wait(self):
                    self.returncode = 0
                    return 0

            return _Proc()

        client = self._build_client(subprocess_exec=leaky_subprocess)
        created = client.post(
            "/api/jobs",
            json={"url": "https://soundcloud.com/artist/track", "action": "download"},
            headers=LOCAL_ORIGIN_HEADERS,
        )
        self.assertEqual(created.status_code, 200)
        job_id = created.json()["job_id"]

        # Drain SSE until completion
        sse = client.get(f"/api/jobs/{job_id}/events", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(sse.status_code, 200)
        self.assertNotIn("topsecret_token_123456", sse.text)
        self.assertNotIn("qa-dummy-client-secret", sse.text)
        self.assertIn("[REDACTED]", sse.text)

        detail = client.get(f"/api/jobs/{job_id}", headers={"Host": "127.0.0.1:8888"}).json()
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["progress"]["pct"], 100)

    def test_web_oauth_status_login_callback_state_binding_and_logout(self):
        client = self._build_client()

        # Initially unauthenticated in clean temp token cache
        s0 = client.get("/api/auth/status", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(s0.status_code, 200)
        self.assertFalse(s0.json()["authenticated"])
        self.assertTrue(s0.json()["configured"])

        # /login issues state + sets HttpOnly bind cookie
        login_r = client.get("/login", headers={"Host": "127.0.0.1:8888"}, follow_redirects=False)
        self.assertEqual(login_r.status_code, 302)
        loc = login_r.headers["location"]
        state = parse_qs(urlsplit(loc).query)["state"][0]
        self.assertIn("spotify_oauth_bind", login_r.cookies)

        # Bad state rejected (400)
        bad_cb = client.get(
            "/callback?code=qa-mock-code&state=wrong-state",
            headers={"Host": "127.0.0.1:8888"},
            follow_redirects=False,
        )
        self.assertEqual(bad_cb.status_code, 400)

        # Re-issue login so we have a fresh valid state + cookie, then complete callback
        login_r2 = client.get("/login", headers={"Host": "127.0.0.1:8888"}, follow_redirects=False)
        state2 = parse_qs(urlsplit(login_r2.headers["location"]).query)["state"][0]
        cb_ok = client.get(
            f"/callback?code=qa-mock-code&state={state2}",
            headers={"Host": "127.0.0.1:8888"},
            follow_redirects=False,
        )
        self.assertEqual(cb_ok.status_code, 302)
        self.assertEqual(cb_ok.headers["location"], "/?auth=success")
        self.assertTrue(self.staged["token_cache"].is_file())

        # Authenticated == True now
        s1 = client.get("/api/auth/status", headers={"Host": "127.0.0.1:8888"})
        self.assertTrue(s1.json()["authenticated"])

        # Logout removes temp cache file and resets authenticated to False
        lo = client.post("/api/auth/logout", headers=LOCAL_ORIGIN_HEADERS)
        self.assertEqual(lo.status_code, 200)
        self.assertFalse(lo.json()["authenticated"])
        self.assertFalse(self.staged["token_cache"].exists())


if __name__ == "__main__":
    unittest.main()
