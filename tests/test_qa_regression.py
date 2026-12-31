"""Independent, re-runnable offline QA regression tests for yt-spotify-tool.

Covers:
  - Platform detection & CLI routing (music.py, yt-to-mp3.py, shazam_pipeline.py)
  - Spotify pagination, owner check, deduplication, 100-item batching, search fallback
  - Cover artwork validation, caching, resolution sorting, ambiguity & version guards
  - Recognition rate limiting, exponential backoff, timeouts, EngineChain, checkpoints,
    TrackSink write-first resilience, cooldown & max consecutive block stopping
  - Waterfall 3-tier fallback & SoundCloud client_id failure latch
  - Audio source URL normalization/cards, slicer subprocess/cleanup, Bandcamp/YT downloaders

All tests run offline inside an isolated temporary HOME/CWD with scrubbed credentials,
mocked services/subprocesses/clocks, and socket-level blocking of external hosts.
"""

from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import qa_env  # noqa: E402
import audio_source  # noqa: E402
import cover_match as cm  # noqa: E402
import music  # noqa: E402
import recognizer  # noqa: E402
import shazam_pipeline  # noqa: E402
import slicer  # noqa: E402
import spotify_client  # noqa: E402
import utils  # noqa: E402
import waterfall  # noqa: E402

spotify_dl = qa_env.load_script_module("spotify-to-mp3.py", "qa_spotify_dl")
bandcamp_dl = qa_env.load_script_module("bandcamp-to-mp3.py", "qa_bandcamp_dl")
yt_dl = qa_env.load_script_module("yt-to-mp3.py", "qa_yt_dl")


def _sample_art(seed_offset: int = 0) -> Image.Image:
    img = Image.new("RGB", (256, 256), (30 + seed_offset, 60, 110))
    draw = ImageDraw.Draw(img)
    draw.rectangle((25, 40, 170, 210), fill=(215, 100 + seed_offset, 55))
    draw.ellipse((95, 20, 240, 165), fill=(45, 195, 135))
    draw.line((10, 245, 230, 15), fill=(250, 250, 250), width=12)
    return img


def _png_bytes(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class OfflineQATestCase(unittest.TestCase):
    """Base test case enforcing temp HOME/CWD, cleared secrets, and offline sockets."""

    def setUp(self):
        self._ctx = qa_env.isolated_workspace()
        self.env = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)


# =====================================================================
# 1. Platform Detection & CLI Routing
# =====================================================================

class PlatformAndCLIRegressionTests(OfflineQATestCase):
    def test_01_detect_platform_valid_urls_always_lowercase(self):
        cases = [
            ("HTTPS://WWW.YOUTUBE.COM/watch?v=abc123", "youtube"),
            ("https://m.youtube.com/playlist?list=PLxyz", "youtube"),
            ("https://YOUTU.BE/abc123?t=42", "youtube"),
            ("https://OPEN.SPOTIFY.COM/playlist/37i9dQZF1DXcBWIGoYBM5M?si=1", "spotify"),
            ("https://ArtistName.BANDCAMP.COM/album/Midnight", "bandcamp"),
            ("https://M.SOUNDCLOUD.COM/artist/sets/mix", "soundcloud"),
            ("https://WWW.INSTAGRAM.COM/reel/CxExample123/", "instagram"),
            ("https://instagram.com/p/CxExample123/", "instagram"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                got = music.detect_platform(url)
                self.assertEqual(got, expected)
                self.assertEqual(got, got.lower())

    def test_02_detect_platform_invalid_and_empty_urls_return_none(self):
        for bad in (
            "",
            "   ",
            "not-a-url",
            "https://[invalid-ipv6",
            "https://example.org/watch?v=123",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ):
            with self.subTest(url=bad):
                self.assertIsNone(music.detect_platform(bad))

    def test_03_detect_platform_strict_hostname_boundary_and_actions(self):
        """Verify updated music.py enforces strict host boundaries across all 5 platforms."""
        with qa_env.staged_integrated_env() as staged:
            smusic = staged["music"]
            for spoofed in (
                "https://evil.example/?redirect=spotify.com",
                "https://youtube.com.evil.example/watch?v=1",
                "https://evil.example/bandcamp.com/album/x",
                "https://soundcloud.com.evil.example/a/b",
                "https://instagram.com.evil.example/reel/1",
                "https://user:pass@www.youtube.com/watch?v=1",
                "ftp://www.youtube.com/watch?v=1",
                "https://www.youtube.com/watch?v=1\n--inject",
            ):
                with self.subTest(url=spoofed):
                    self.assertIsNone(smusic.detect_platform(spoofed))

            # Verify resolve_url & build_command action-name routing on updated music.py
            yt_res = smusic.resolve_url("https://youtu.be/abc123")
            self.assertEqual(yt_res["platform"], "youtube")
            self.assertEqual(yt_res["actions"], ["download", "scrape_download", "cards", "shazam"])

            sp_res = smusic.resolve_url("https://open.spotify.com/playlist/xyz")
            self.assertEqual(sp_res, {"platform": "spotify", "actions": ["download"]})
            self.assertIsNone(smusic.build_command("https://open.spotify.com/playlist/xyz", "shazam"))

            cmd_cards = smusic.build_command("https://youtu.be/abc123", "cards", "My Cards")
            self.assertEqual(Path(cmd_cards[1]).name, "yt-to-spotify.py")
            self.assertEqual(cmd_cards[2:], ["https://youtu.be/abc123", "My Cards"])

    def test_04_music_build_command_youtube_choices_and_playlist_name(self):
        url = "https://www.youtube.com/watch?v=testvid"
        # Default choice None -> download
        cmd_default = music.build_command(url, None, "Ignored Name")
        self.assertEqual(Path(cmd_default[1]).name, "yt-to-mp3.py")
        self.assertEqual(cmd_default[2:], ["download", url])

        # Choice 2 (shazam) and 3 (cards -> spotify) forward playlist_name
        cmd_shazam = music.build_command(url, "2", "My Mix")
        self.assertEqual(Path(cmd_shazam[1]).name, "shazam_pipeline.py")
        self.assertEqual(cmd_shazam[2:], [url, "My Mix"])

        cmd_cards = music.build_command(url, "3", "My Cards")
        self.assertEqual(Path(cmd_cards[1]).name, "yt-to-spotify.py")
        self.assertEqual(cmd_cards[2:], [url, "My Cards"])

        # Choice 4 (scrape download) does NOT append playlist_name
        cmd_scrape = music.build_command(url, "4", "Ignored Name")
        self.assertEqual(Path(cmd_scrape[1]).name, "yt-to-mp3.py")
        self.assertEqual(cmd_scrape[2:], ["scrape", url])

        # Invalid choice returns None
        self.assertIsNone(music.build_command(url, "9"))

    def test_05_music_cli_args_and_interactive_mode(self):
        # Direct CLI args: unknown URL skipped, known URL dispatched
        with (
            patch.object(sys, "argv", ["music.py", "https://unknown.example/x", "https://soundcloud.com/a/b"]),
            patch.object(music.subprocess, "run") as mock_run,
            redirect_stdout(StringIO()) as out,
        ):
            music.main()
        self.assertIn("[跳過]", out.getvalue())
        self.assertEqual(mock_run.call_count, 1)
        called_cmd = mock_run.call_args.args[0]
        self.assertEqual(called_cmd[0], sys.executable)
        self.assertEqual(Path(called_cmd[1]).name, "soundcloud-to-mp3.py")

        # Interactive mode: YouTube choice 4 then blank line exits cleanly
        inputs = iter(["https://youtu.be/abc123", "4", ""])
        with (
            patch.object(sys, "argv", ["music.py"]),
            patch("builtins.input", side_effect=lambda _p="": next(inputs)),
            patch.object(music.subprocess, "run") as mock_run_interactive,
            redirect_stdout(StringIO()),
        ):
            music.main()
        self.assertEqual(mock_run_interactive.call_count, 1)
        cmd = mock_run_interactive.call_args.args[0]
        self.assertEqual(Path(cmd[1]).name, "yt-to-mp3.py")
        self.assertEqual(cmd[2:], ["scrape", "https://youtu.be/abc123"])


# =====================================================================
# 2. Spotify Pagination, Deduplication & Search
# =====================================================================

class SpotifyPaginationAndDedupRegressionTests(OfflineQATestCase):
    def test_06_find_or_create_playlist_paginates_and_checks_owner(self):
        sp = MagicMock()
        # Page 1 has same name owned by someone else -> MUST NOT match
        pages = {
            0: {
                "items": [{"id": "other-pl", "name": "Club Mix", "owner": {"id": "other_user"}}],
                "next": "page2",
            },
            50: {
                "items": [{"id": "unrelated", "name": "Other", "owner": {"id": "me_user"}}],
                "next": "page3",
            },
            100: {
                "items": [{"id": "my-pl", "name": "Club Mix", "owner": {"id": "me_user"}}],
                "next": None,
            },
        }
        sp.current_user_playlists.side_effect = lambda limit=50, offset=0: pages[offset]

        with redirect_stdout(StringIO()):
            found = spotify_client.find_or_create_playlist(sp, "me_user", "Club Mix")
        self.assertEqual(found["id"], "my-pl")
        self.assertEqual(sp.current_user_playlists.call_count, 3)
        sp._post.assert_not_called()

        # When not found across pages -> creates private playlist
        sp2 = MagicMock()
        sp2.current_user_playlists.return_value = {"items": [], "next": None}
        sp2._post.return_value = {"id": "new-pl", "name": "Fresh Mix"}
        with redirect_stdout(StringIO()):
            created = spotify_client.find_or_create_playlist(sp2, "me_user", "Fresh Mix")
        self.assertEqual(created["id"], "new-pl")
        sp2._post.assert_called_once_with(
            "me/playlists", payload={"name": "Fresh Mix", "public": False}
        )

    def test_07_existing_track_uris_paginates_and_handles_item_or_track_keys(self):
        sp = MagicMock()
        pages = {
            0: {
                "items": [
                    {"item": {"uri": "spotify:track:1"}},
                    {"track": {"uri": "spotify:track:2"}},
                    {"item": None, "track": None},
                    {"track": {"name": "Missing URI"}},
                ],
                "next": "page2",
            },
            100: {
                "items": [
                    {"item": {"uri": "spotify:track:2"}},  # duplicate across pages
                    {"track": {"uri": "spotify:track:3"}},
                ],
                "next": None,
            },
        }
        sp.playlist_items.side_effect = lambda pid, offset=0, limit=100: pages[offset]

        uris = spotify_client.existing_track_uris(sp, "pl_123")
        self.assertEqual(uris, {"spotify:track:1", "spotify:track:2", "spotify:track:3"})
        self.assertEqual(sp.playlist_items.call_count, 2)

    def test_08_add_uris_chunks_into_batches_of_100(self):
        sp = MagicMock()
        uris = [f"spotify:track:{i}" for i in range(235)]
        spotify_client.add_uris(sp, "pl_batch", uris)

        self.assertEqual(sp.playlist_add_items.call_count, 3)
        batch_sizes = [len(call.args[1]) for call in sp.playlist_add_items.call_args_list]
        self.assertEqual(batch_sizes, [100, 100, 35])
        reconstructed = [u for call in sp.playlist_add_items.call_args_list for u in call.args[1]]
        self.assertEqual(reconstructed, uris)

    def test_09_build_spotify_playlist_dedups_existing_and_duplicate_inputs(self):
        sp = MagicMock()
        sp.me.return_value = {"id": "tester"}
        sp.current_user_playlists.return_value = {
            "items": [{
                "id": "pl_1",
                "name": "Night Set",
                "owner": {"id": "tester"},
                "external_urls": {"spotify": "https://open.spotify.com/playlist/pl_1"},
            }],
            "next": None,
        }
        sp.playlist_items.return_value = {
            "items": [{"item": {"uri": "spotify:track:already"}}],
            "next": None,
        }

        catalog = {
            "Old Track": {"uri": "spotify:track:already", "name": "Old Track", "artists": [{"name": "DJ A"}]},
            "New Track": {"uri": "spotify:track:new1", "name": "New Track", "artists": [{"name": "DJ B"}]},
        }

        def fake_search(_sp, song, artist, **_kwargs):
            return catalog.get(song)

        songs = [
            {"song": "Old Track", "artist": "DJ A"},
            {"song": "New Track", "artist": "DJ B"},
            {"song": "New Track", "artist": "DJ B"},  # duplicate within same batch
            {"song": "Unknown Song", "artist": "Nobody"},
        ]
        with patch.object(spotify_client, "search_track", side_effect=fake_search), redirect_stdout(StringIO()):
            spotify_client.build_spotify_playlist(songs, "Night Set", sp=sp)

        sp.playlist_add_items.assert_called_once_with("pl_1", ["spotify:track:new1"])

    def test_10_search_track_query_dedup_and_stage_name_fallback(self):
        sp = MagicMock()
        # Title matches bidirectionally >= 0.9, artist changed stage name (Puff Daddy -> Diddy)
        stage_rename_item = {
            "uri": "spotify:track:rename",
            "name": "Bad Boy For Life",
            "artists": [{"name": "Diddy"}],
        }
        seen_queries = []

        def fake_sp_search(q, type="track", limit=5):
            seen_queries.append(q)
            return {"tracks": {"items": [stage_rename_item]}}

        sp.search.side_effect = fake_sp_search
        result = spotify_client.search_track(sp, "Bad Boy For Life", "Puff Daddy")

        self.assertIsNotNone(result)
        self.assertEqual(result["uri"], "spotify:track:rename")
        # Queries must be unique (no duplicate search strings sent)
        self.assertEqual(len(seen_queries), len(set(seen_queries)))

    def test_11_spotify_to_mp3_pagination_and_existing_file_skip(self):
        with (
            patch.dict(
                os.environ,
                {
                    "SPOTIFY_CLIENT_ID": "qa-dummy-client-id",
                    "SPOTIFY_CLIENT_SECRET": "qa-dummy-client-secret",
                    "SPOTIFY_TOKEN_CACHE": str(self.env["root"] / "spotify_cache.json"),
                },
            ),
            patch.object(spotify_dl, "SpotifyOAuth"),
            patch.object(spotify_dl.spotipy, "Spotify") as mock_sp_cls,
        ):
            sp = mock_sp_cls.return_value
            sp.playlist.return_value = {"name": "Two Page List"}
            sp.playlist_items.side_effect = [
                {
                    "items": [
                        None,
                        {"track": None},
                        {"item": {"type": "episode", "name": "Podcast"}},
                        {"track": {
                            "name": "Track: One?",
                            "artists": [{"name": "Artist/A"}],
                            "album": {"name": "Alb 1", "images": [{"url": "https://img.test/1"}]},
                            "duration_ms": 180000,
                        }},
                    ],
                    "next": "page2",
                },
                {
                    "items": [
                        {"item": {
                            "name": "Track Two",
                            "artists": [{"name": "Artist B"}],
                            "album": {"name": "Alb 2", "images": []},
                            "duration_ms": 200000,
                        }},
                    ],
                    "next": None,
                },
            ]
            name, tracks = spotify_dl.get_spotify_tracks(
                "https://open.spotify.com/intl-zh/playlist/PL999?si=tracking123"
            )
        self.assertEqual(name, "Two Page List")
        self.assertEqual(len(tracks), 2)
        sp.playlist.assert_called_once_with("PL999", fields="name")
        self.assertEqual([call.kwargs["offset"] for call in sp.playlist_items.call_args_list], [0, 4])
        self.assertEqual(tracks[0]["cover_url"], "https://img.test/1")
        self.assertIsNone(tracks[1]["cover_url"])

        # Existing sanitized mp3 must be skipped without calling search_youtube or download_track
        out_dir = self.env["work"] / "mp3_out"
        out_dir.mkdir()
        (out_dir / "Track_ One_ - Artist_A.mp3").write_bytes(b"fake-mp3")

        with (
            patch.object(spotify_dl, "get_spotify_tracks", return_value=("List", [tracks[0]])),
            patch.object(spotify_dl, "search_youtube") as mock_search,
            patch.object(spotify_dl, "download_track") as mock_dl,
            patch.object(spotify_dl.time, "sleep") as mock_sleep,
            redirect_stdout(StringIO()) as out,
        ):
            spotify_dl.download_playlist("https://open.spotify.com/playlist/PL999", str(out_dir))
        self.assertIn("已存在，跳過", out.getvalue())
        mock_search.assert_not_called()
        mock_dl.assert_not_called()
        mock_sleep.assert_not_called()

    def test_spotify_empty_page_and_no_tracks(self):
        sp = MagicMock()
        sp.playlist.return_value = {"name": "Empty"}
        sp.playlist_items.return_value = {"items": [], "next": "page2"}
        url = "https://open.spotify.com/playlist/PL999"
        with self.assertRaisesRegex(ValueError, "空白分頁"):
            spotify_dl.get_spotify_tracks(url, sp=sp)
        with (
            patch.object(spotify_dl, "get_spotify_tracks", return_value=("Empty", [])),
            patch.object(spotify_dl, "make_output_dir") as make_dir,
            redirect_stdout(StringIO()) as out,
        ):
            self.assertFalse(spotify_dl.download_playlist(url))
        make_dir.assert_not_called()
        self.assertIn("沒有可讀取", out.getvalue())


# =====================================================================
# 3. Cover Matching & Artwork Guards
# =====================================================================

class CoverMatchRegressionTests(OfflineQATestCase):
    def test_12_load_image_rejects_non_http_tiny_and_oversized_pixels(self):
        # Non-http schemes fail closed without making any HTTP request
        with patch.object(cm.requests, "get") as mock_get:
            self.assertIsNone(cm.load_image("file:///etc/passwd"))
            self.assertIsNone(cm.load_image(""))
            self.assertIsNone(cm.load_image("ftp://example.test/art.png"))
        mock_get.assert_not_called()

        # Tiny (<64px) image rejected
        tiny_bytes = _png_bytes(Image.new("RGB", (32, 32), (100, 120, 140)))
        with patch.object(cm.requests, "get") as mock_get:
            resp = mock_get.return_value.__enter__.return_value
            resp.iter_content.return_value = [tiny_bytes]
            self.assertIsNone(cm.load_image("https://example.test/tiny.png"))

        # Image exceeding MAX_IMAGE_PIXELS rejected
        normal_bytes = _png_bytes(_sample_art())
        with (
            patch.object(cm, "MAX_IMAGE_PIXELS", 1000),
            patch.object(cm.requests, "get") as mock_get,
        ):
            resp = mock_get.return_value.__enter__.return_value
            resp.iter_content.return_value = [normal_bytes]
            self.assertIsNone(cm.load_image("https://example.test/huge.png"))

    def test_13_match_by_cover_clear_winner_margin_and_thumbnail_cache(self):
        shared_thumb = "https://example.test/shared_hi.jpg"
        entries = [
            {
                "id": "v1",
                "url": "https://www.youtube.com/watch?v=v1",
                "title": "Afterhour Drive",
                "channel": "Low Heat",
                "duration": 131,
                "thumbnails": [
                    {"url": "https://example.test/low.jpg", "width": 120, "height": 90},
                    {"url": shared_thumb, "width": 1280, "height": 720},
                    {"url": "https://example.test/mid.jpg", "width": 480, "height": 360},
                ],
            },
            {
                "id": "v2",
                "url": "https://www.youtube.com/watch?v=v2",
                "title": "Afterhour Drive",
                "channel": "Low Heat",
                "duration": 131,
                "thumbnails": [
                    {"url": shared_thumb, "width": 1280, "height": 720},
                    {"url": "https://example.test/alt.jpg", "width": 640, "height": 480},
                ],
            },
        ]

        art_cover = _sample_art(0)
        art_thumb = _sample_art(0)
        load_calls = []

        def fake_load(url):
            load_calls.append(url)
            return art_cover if url == "https://example.test/cover.jpg" else art_thumb

        # Clear winner (96.0 vs 92.0, diff = 4.0 >= 2.0) -> accepted
        scores_by_thumb = {
            shared_thumb: 92.0,
            "https://example.test/mid.jpg": 96.0,
            "https://example.test/alt.jpg": 91.0,
        }
        url_iter = iter([shared_thumb, "https://example.test/mid.jpg", "https://example.test/alt.jpg"])

        with (
            patch.object(cm, "load_image", side_effect=fake_load),
            patch.object(cm, "cover_similarity", side_effect=lambda _c, _t: scores_by_thumb[next(url_iter)]),
            redirect_stdout(StringIO()),
        ):
            winner = cm.match_by_cover(
                entries, "Afterhours Drive", ["Low Heat"], 131,
                "https://example.test/cover.jpg", utils.artist_matches,
            )
        self.assertEqual(winner, "https://www.youtube.com/watch?v=v1")
        # Shared thumbnail URL was cached and fetched only once; lowest-res 3rd thumb never fetched
        self.assertEqual(load_calls.count(shared_thumb), 1)
        self.assertNotIn("https://example.test/low.jpg", load_calls)

    def test_14_match_by_cover_duration_exact_boundary_and_version_keywords(self):
        base = {
            "id": "b1",
            "url": "https://www.youtube.com/watch?v=b1",
            "title": "Afterhour Drive",
            "channel": "Low Heat",
            "duration": 136.0,  # exact +5.0s boundary vs 131
            "thumbnails": [{"url": "https://example.test/t.jpg", "width": 480, "height": 360}],
        }
        with (
            patch.object(cm, "load_image", return_value=_sample_art()),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(
                cm.match_by_cover([base], "Afterhours Drive", ["Low Heat"], 131, "https://example.test/c.jpg", utils.artist_matches),
                base["url"],
            )

        # +5.1s exceeds tolerance 5 -> rejected before loading images
        over = {**base, "id": "b2", "duration": 136.1}
        with patch.object(cm, "load_image") as mock_load, redirect_stdout(StringIO()):
            self.assertIsNone(
                cm.match_by_cover([over], "Afterhours Drive", ["Low Heat"], 131, "https://example.test/c.jpg", utils.artist_matches)
            )
        mock_load.assert_not_called()

        # Version mismatch keywords
        for variant in (
            "Afterhours Drive (Acoustic)",
            "Afterhours Drive Extended",
            "Afterhours Drive Sped Up",
            "Afterhours Drive Instrumental",
        ):
            with self.subTest(variant=variant):
                self.assertFalse(cm.relaxed_title_matches("Afterhours Drive", variant))


# =====================================================================
# 4. Recognition Rate Limiting, Backoff, Checkpoints & Pipeline
# =====================================================================

class RecognitionAndPipelineRegressionTests(OfflineQATestCase):
    def test_15_retrying_engine_backoff_timeout_reset_and_block(self):
        sleep_calls = []

        async def fake_sleep(sec):
            sleep_calls.append(sec)

        outcomes = [
            # Window 1: timeout, RuntimeError, RuntimeError -> fails window (consecutive=1)
            asyncio.TimeoutError(),
            RuntimeError("HTTP 429"),
            RuntimeError("HTTP 429"),
            # Window 2: succeeds with empty result -> resets consecutive to 0
            {"ok": True},
            # Window 3: 3 failures -> consecutive=1
            RuntimeError("429"), RuntimeError("429"), RuntimeError("429"),
            # Window 4: 3 failures -> consecutive=2 == block_after -> raises RecognitionBlocked
            RuntimeError("429"), RuntimeError("429"), RuntimeError("429"),
        ]

        class DummyEngine(recognizer._RetryingEngine):
            name = "Dummy"

            async def _call(self, data: bytes):
                nxt = outcomes.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

            @staticmethod
            def _parse(out):
                return None

        eng = DummyEngine(attempts=3, base_delay=3.0, block_after=2, delay_min=2.0, delay_max=4.0)

        with (
            patch.object(recognizer.asyncio, "sleep", side_effect=fake_sleep),
            patch.object(recognizer.random, "uniform", return_value=2.5),
            redirect_stdout(StringIO()),
        ):
            self.assertIsNone(asyncio.run(eng.recognize(b"w1")))
            self.assertEqual(eng._consecutive_fail, 1)

            self.assertIsNone(asyncio.run(eng.recognize(b"w2")))
            self.assertEqual(eng._consecutive_fail, 0)

            self.assertIsNone(asyncio.run(eng.recognize(b"w3")))
            self.assertEqual(eng._consecutive_fail, 1)

            with self.assertRaises(recognizer.RecognitionBlocked) as ctx:
                asyncio.run(eng.recognize(b"w4"))

        self.assertIn("429", ctx.exception.reason)
        # First window: polite 2.5 + exponential backoff 3.0, 6.0, 12.0
        self.assertEqual(sleep_calls[:4], [2.5, 3.0, 6.0, 12.0])

    def test_16_acrcloud_hmac_signing_and_parse_edge_cases(self):
        eng = recognizer.ACRCloudEngine(
            "identify-mock.example.test", "dummy-key", "dummy-secret",
            attempts=1, base_delay=0.0, delay_min=0.0, delay_max=0.0,
        )
        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            "status": {"code": 0},
            "metadata": {"music": [{"title": "Deep Cut", "artists": []}]},
        }

        with (
            patch.object(recognizer.time, "time", return_value=1700000000),
            patch("requests.post", return_value=fake_resp) as mock_post,
            patch.object(recognizer.asyncio, "sleep", return_value=None),
        ):
            res = asyncio.run(eng.recognize(b"RIFFWAVE"))

        mock_post.assert_called_once()
        called_url = mock_post.call_args.args[0]
        self.assertEqual(called_url, "https://identify-mock.example.test/v1/identify")
        payload = mock_post.call_args.kwargs["data"]
        self.assertEqual(payload["access_key"], "dummy-key")
        self.assertEqual(payload["timestamp"], "1700000000")
        self.assertEqual(payload["sample_bytes"], "8")
        self.assertTrue(len(payload["signature"]) > 10)

        self.assertEqual(res["title"], "Deep Cut")
        self.assertEqual(res["artist"], "Unknown")
        self.assertEqual(res["track_id"], "acr:Deep Cut:Unknown")
        self.assertEqual(res["source"], "ACRCloud")

    def test_17_engine_chain_all_disabled_raises_and_source_tagging(self):
        class FailingEngine(recognizer._RetryingEngine):
            def __init__(self, label):
                super().__init__(attempts=1, base_delay=0.0, block_after=1, delay_min=0.0, delay_max=0.0)
                self.name = label

            async def _call(self, data: bytes):
                raise RuntimeError("rate limited")

            @staticmethod
            def _parse(out):
                return None

        e1, e2 = FailingEngine("E1"), FailingEngine("E2")
        chain = recognizer.EngineChain([e1, e2])
        with (
            patch.object(recognizer.asyncio, "sleep", return_value=None),
            redirect_stdout(StringIO()),
        ):
            with self.assertRaises(recognizer.RecognitionBlocked) as ctx:
                asyncio.run(chain.recognize(b"audio"))
        self.assertTrue(e1._disabled and e2._disabled)
        self.assertIn("所有辨識引擎", ctx.exception.reason)

    def test_18_scan_track_callbacks_positions_and_normalized_dedup(self):
        windows_seen = []
        found_events = []

        async def fake_rec(pos):
            if pos == 0:
                return {"track_id": "1", "title": "Midnight Groove (Radio Edit)", "artist": "DJ X", "source": "Shazam"}
            if pos == 12:
                return {"track_id": "2", "title": "Midnight Groove", "artist": "DJ X", "source": "ACRCloud"}
            if pos == 24:
                return {"track_id": "3", "title": "Sunrise", "artist": "DJ Y", "source": "Shazam"}
            return None

        found = asyncio.run(
            recognizer.scan_track(
                duration=42.0,
                slice_fn=lambda start, _dur: start,
                recognize_fn=fake_rec,
                step_miss=6.0,
                step_hit=12.0,
                window=12.0,
                on_window=lambda pos, tr: windows_seen.append((pos, bool(tr))),
                on_found=lambda pos, song: found_events.append((pos, song["song"])),
            )
        )
        self.assertEqual([s["song"] for s in found], ["Midnight Groove (Radio Edit)", "Sunrise"])
        self.assertEqual([s["pos"] for s in found], [0.0, 24.0])
        self.assertEqual(found_events, [(0.0, "Midnight Groove (Radio Edit)"), (24.0, "Sunrise")])
        self.assertEqual(len(windows_seen), 3)

    def test_19_checkpoint_temp_dir_skips_empty_and_handles_corrupt_json(self):
        cache_dir = self.env["shazam_cache"]
        # Saving empty list must NOT create a checkpoint file
        recognizer.save_checkpoint("vid_empty", [])
        self.assertFalse((cache_dir / "vid_empty.json").exists())
        self.assertIsNone(recognizer.load_checkpoint("vid_empty"))

        # Saving non-empty list writes valid JSON inside temp SHAZAM_CACHE_DIR
        songs = [{"song": "Pulse", "artist": "Synth", "pos": 12.0, "source": "Shazam"}]
        recognizer.save_checkpoint("vid_ok", songs)
        self.assertTrue((cache_dir / "vid_ok.json").exists())
        self.assertEqual(recognizer.load_checkpoint("vid_ok"), songs)

        # Corrupt JSON fails gracefully (returns None)
        (cache_dir / "vid_bad.json").write_text("{corrupt json", encoding="utf-8")
        self.assertIsNone(recognizer.load_checkpoint("vid_bad"))

    def test_20_track_sink_write_first_on_spotify_error_and_dedup(self):
        tracklist = self.env["work"] / "mix_tracklist.txt"
        tracklist.write_text("# Test\n", encoding="utf-8")

        sp = MagicMock()
        wf = MagicMock()
        wf.search.side_effect = RuntimeError("Spotify 429 rate limit")

        sink = shazam_pipeline.TrackSink(
            str(tracklist), sp=sp, wf=wf, playlist_id="pl_1", existing={"spotify:track:exists"}
        )

        with redirect_stdout(StringIO()):
            # 1. Direct ACRCloud URI -> bypasses waterfall, adds to Spotify
            sink.handle({
                "song": "Direct Hit", "artist": "Artist 1", "pos": 15.0,
                "spotify_uri": "spotify:track:direct1", "source": "ACRCloud",
            })
            # 2. Duplicate via YouTube card (normalized match) -> skipped
            sink.handle({
                "song": "Direct Hit (Remix)", "artist": "Artist 1", "pos": None,
                "spotify_uri": None, "source": "YouTube卡片",
            })
            # 3. Waterfall raises error -> song STILL written to tracklist with spotify_error
            sink.handle({
                "song": "Saved Anyway", "artist": "Artist 2", "pos": 65.0,
                "spotify_uri": None, "source": "Shazam",
            })

        self.assertEqual(len(sink.results), 2)
        self.assertEqual(sink.results[0]["status"], "spotify_direct")
        self.assertEqual(sink.results[1]["status"], "spotify_error")
        self.assertEqual(sink.added, 1)
        sp.playlist_add_items.assert_called_once_with("pl_1", ["spotify:track:direct1"])

        content = tracklist.read_text(encoding="utf-8")
        self.assertIn("Direct Hit - Artist 1", content)
        self.assertIn("Saved Anyway - Artist 2", content)
        self.assertIn("Spotify 失敗", content)

        # sp=None mode: recognition-only
        sink_no_sp = shazam_pipeline.TrackSink(str(tracklist), sp=None)
        sink_no_sp.handle({"song": "Offline Only", "artist": "DJ", "pos": 0.0, "source": "Shazam"})
        self.assertEqual(sink_no_sp.results[0]["status"], "recognized")
        self.assertEqual(sink_no_sp.added, 0)

    def test_21_shazam_pipeline_cooldown_max_blocks_and_temp_cleanup(self):
        # Verify temp audio file cleanup on RecognitionBlocked, COOLDOWN_SEC cooldown,
        # engine reset after cooldown, and early stop after MAX_CONSECUTIVE_BLOCKS.
        if hasattr(shazam_pipeline, "_process_video"):
            temp_audio = self.env["work"] / "downloaded_vid.webm"
            temp_audio.write_bytes(b"fake-audio")
            tracklist = self.env["work"] / "t.txt"
            tracklist.write_text("", encoding="utf-8")
            sink = shazam_pipeline.TrackSink(str(tracklist), sp=None)

            async def blocked_scan(*_args, **_kwargs):
                raise recognizer.RecognitionBlocked(reason="HTTP 429")

            with (
                patch.object(audio_source, "fetch_youtube_cards", return_value=[]),
                patch.object(audio_source, "download_audio", return_value=str(temp_audio)),
                patch.object(slicer, "probe_duration", return_value=120.0),
                patch.object(shazam_pipeline, "scan_track", side_effect=blocked_scan),
                redirect_stdout(StringIO()),
            ):
                outcome = asyncio.run(
                    shazam_pipeline._process_video(
                        1, 1, {"id": "v_blk", "title": "Blocked Video"},
                        MagicMock(), sink, str(self.env["work"]), refresh=True, fine=False,
                    )
                )
            self.assertEqual(outcome, "blocked")
            self.assertFalse(temp_audio.exists())

            videos = [{"id": f"v{i}", "title": f"Mix {i}"} for i in range(5)]
            sleep_durations = []
            processed = []

            async def fake_sleep(sec):
                sleep_durations.append(sec)

            async def fake_process(i, total, v, rec, _sink, tmpdir, refresh, fine):
                processed.append(v["id"])
                return "blocked"

            fake_engine = MagicMock(_disabled=True, _consecutive_fail=4)
            fake_rec = MagicMock(engines=[fake_engine])

            with (
                patch.object(sys, "argv", ["shazam_pipeline.py", "https://youtu.be/list1", "TestList", "--no-spotify"]),
                patch.object(audio_source, "parse_playlist", return_value=("ListTitle", videos)),
                patch.object(shazam_pipeline, "_build_recognizer", return_value=fake_rec),
                patch.object(shazam_pipeline, "_process_video", side_effect=fake_process),
                patch.object(shazam_pipeline.asyncio, "sleep", side_effect=fake_sleep),
                redirect_stdout(StringIO()),
            ):
                asyncio.run(shazam_pipeline.main())

            self.assertEqual(len(processed), shazam_pipeline.MAX_CONSECUTIVE_BLOCKS)
            self.assertEqual(
                sleep_durations,
                [shazam_pipeline.COOLDOWN_SEC] * (shazam_pipeline.MAX_CONSECUTIVE_BLOCKS - 1),
            )
            self.assertFalse(fake_engine._disabled)
            self.assertEqual(fake_engine._consecutive_fail, 0)
            return

        # Merged service.py architecture: exercise full shazam_pipeline.main -> service.run_shazam_urls
        import service as svc

        videos = [{"id": f"v{i}", "title": f"Mix {i}"} for i in range(5)]
        created_files: list[Path] = []
        processed: list[str] = []
        sleep_durations: list[float] = []

        def fake_download(vid, dest_dir):
            processed.append(vid)
            p = Path(dest_dir) / f"{vid}.webm"
            p.write_bytes(b"fake-audio")
            created_files.append(p)
            return str(p)

        async def blocked_scan(*_args, **_kwargs):
            raise recognizer.RecognitionBlocked(reason="HTTP 429")

        async def fake_sleep(sec):
            sleep_durations.append(sec)

        fake_engine = MagicMock(_disabled=True, _consecutive_fail=4)
        fake_rec = MagicMock(engines=[fake_engine])

        with (
            patch.object(sys, "argv", ["shazam_pipeline.py", "https://youtu.be/list1", "TestList", "--no-spotify", "--refresh"]),
            patch.object(audio_source, "parse_playlist", return_value=("ListTitle", videos)),
            patch.object(audio_source, "fetch_youtube_cards", return_value=[]),
            patch.object(audio_source, "download_audio", side_effect=fake_download),
            patch.object(slicer, "probe_duration", return_value=120.0),
            patch.object(svc, "build_recognizer", return_value=fake_rec),
            patch.object(svc, "scan_track", side_effect=blocked_scan),
            patch.object(svc.asyncio, "sleep", side_effect=fake_sleep),
            redirect_stdout(StringIO()),
        ):
            rc = asyncio.run(shazam_pipeline.main())

        self.assertEqual(rc, 1)
        self.assertEqual(len(processed), svc.MAX_CONSECUTIVE_BLOCKS)
        self.assertTrue(created_files and all(not p.exists() for p in created_files))
        self.assertEqual(
            sleep_durations,
            [svc.COOLDOWN_SEC] * (svc.MAX_CONSECUTIVE_BLOCKS - 1),
        )
        self.assertFalse(fake_engine._disabled)
        self.assertEqual(fake_engine._consecutive_fail, 0)

    def test_22_shazam_pipeline_parse_args_flags_and_multi_urls(self):
        argv = [
            "shazam_pipeline.py",
            "https://youtu.be/aaa",
            "https://youtu.be/bbb",
            "Late Night Mix",
            "--no-spotify",
            "--refresh",
            "--fine",
        ]
        with patch.object(sys, "argv", argv):
            urls, name, no_sp, refresh, fine = shazam_pipeline._parse_args()
        self.assertEqual(urls, ["https://youtu.be/aaa", "https://youtu.be/bbb"])
        self.assertEqual(name, "Late Night Mix")
        self.assertTrue(no_sp and refresh and fine)

    def test_23_waterfall_three_levels_and_soundcloud_failure_latch(self):
        sp = MagicMock()
        wf = waterfall.Waterfall(sp, enable_ytmusic=True, enable_soundcloud=True)

        # Level 1: Spotify direct hit
        with patch.object(spotify_client, "search_track", return_value={"uri": "spotify:track:L1"}):
            res1 = wf.search("Direct", "Artist")
        self.assertEqual(res1["status"], "spotify")
        self.assertEqual(res1["uri"], "spotify:track:L1")

        # Level 2: Spotify miss -> YT Music canonical -> Spotify hit
        with (
            patch.object(
                spotify_client,
                "search_track",
                side_effect=[None, {"uri": "spotify:track:L2"}],
            ),
            patch.object(wf, "_ytmusic_meta", return_value=("Clean Title", "Clean Artist")),
        ):
            res2 = wf.search("Messy Title", "Messy Artist")
        self.assertEqual(res2["status"], "spotify_via_ytmusic")
        self.assertEqual(res2["uri"], "spotify:track:L2")
        self.assertEqual(res2["exists_on"], ["ytmusic"])

        # Level 3: SoundCloud client_id fetch fails once -> latched so never retried
        wf_sc = waterfall.Waterfall(sp, enable_ytmusic=False, enable_soundcloud=True)
        with (
            patch.object(spotify_client, "search_track", return_value=None),
            patch.object(waterfall.requests, "get", side_effect=RuntimeError("offline")) as mock_get,
        ):
            r_a = wf_sc.search("Rare Track", "DJ")
            r_b = wf_sc.search("Another Rare", "DJ")
        self.assertEqual(r_a["status"], "not_found")
        self.assertEqual(r_b["status"], "not_found")
        self.assertTrue(wf_sc._sc_failed)
        self.assertEqual(mock_get.call_count, 1)


# =====================================================================
# 5. Audio Source, Slicer & Downloader Scripts
# =====================================================================

class AudioSourceSlicerAndDownloaderTests(OfflineQATestCase):
    def test_24_audio_source_normalize_url_and_fetch_youtube_cards(self):
        self.assertEqual(
            audio_source.normalize_url("https://www.youtube.com/watch?v=abc&list=PL12345"),
            "https://www.youtube.com/playlist?list=PL12345",
        )
        self.assertEqual(
            audio_source.normalize_url("https://www.youtube.com/watch?v=abc"),
            "https://www.youtube.com/watch?v=abc",
        )

        yt_data = {
            "contents": [
                {
                    "videoAttributeViewModel": {
                        "title": "Extra, Extra!!",
                        "subtitle": "Paula Perry",
                        "secondarySubtitle": {"content": "Tales From Fort Knox"},
                    }
                }
            ]
        }
        html = f"<html><script>var ytInitialData = {json.dumps(yt_data)};</script></html>"

        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = html.encode("utf-8")
        with patch("urllib.request.urlopen", return_value=fake_resp):
            cards = audio_source.fetch_youtube_cards("vid123")
        self.assertEqual(
            cards,
            [{"song": "Extra, Extra!!", "artist": "Paula Perry", "album": "Tales From Fort Knox"}],
        )

        # Malformed JSON returns [] gracefully
        bad_resp = MagicMock()
        bad_resp.__enter__.return_value.read.return_value = b"<script>var ytInitialData = {bad};</script>"
        with patch("urllib.request.urlopen", return_value=bad_resp):
            self.assertEqual(audio_source.fetch_youtube_cards("vid_bad"), [])

    def test_25_slicer_probe_duration_and_cut_mocked_subprocess(self):
        # probe_duration success
        ok_proc = subprocess.CompletedProcess(args=["ffprobe"], returncode=0, stdout="245.75\n", stderr="")
        with patch.object(slicer.subprocess, "run", return_value=ok_proc):
            self.assertAlmostEqual(slicer.probe_duration("fake.webm"), 245.75)

        # probe_duration missing ffprobe -> FfmpegError
        with patch.object(slicer.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaises(slicer.FfmpegError):
                slicer.probe_duration("fake.webm")

        # cut verifies -ss before -i, 16kHz mono wav, and deletes temp wav
        captured_cmds = []
        created_tmp_paths = []

        def fake_ffmpeg_run(cmd, **_kwargs):
            captured_cmds.append(cmd)
            out_path = cmd[-1]
            created_tmp_paths.append(Path(out_path))
            Path(out_path).write_bytes(b"RIFF_WAV_DATA")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

        with patch.object(slicer.subprocess, "run", side_effect=fake_ffmpeg_run):
            wav_bytes = slicer.cut("input.webm", 30.0, 12.0)

        self.assertEqual(wav_bytes, b"RIFF_WAV_DATA")
        cmd = captured_cmds[0]
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertIn("16000", cmd)
        self.assertIn("1", cmd)
        # Temp wav file was cleaned up
        self.assertFalse(created_tmp_paths[0].exists())

    def test_26_bandcamp_album_subfolder_and_yt_playlist_rejection(self):
        self.assertIsNotNone(bandcamp_dl._validate_url("https://www.youtube.com/watch?v=x&list=PL1"))
        self.assertIsNotNone(bandcamp_dl._validate_url("https://www.youtube.com/playlist?list=PL1"))
        self.assertIsNone(bandcamp_dl._validate_url("https://www.youtube.com/watch?v=x"))
        self.assertIsNone(bandcamp_dl._validate_url("https://artist.bandcamp.com/album/ep"))
        self.assertIsNotNone(bandcamp_dl._validate_url("https://example.org/song"))

        out_dir = self.env["work"] / "bc_out"
        out_dir.mkdir()
        fake_info = {
            "album": "Night: Sessions/01",
            "uploader": "BeatMaker",
            "entries": [
                {"track": "Intro", "artist": "BeatMaker", "webpage_url": "https://artist.bandcamp.com/track/intro"},
            ],
        }
        # Pre-create mp3 in expected sanitized album folder to verify skip + subfolder path
        expected_album_dir = out_dir / "Night_ Sessions_01"
        expected_album_dir.mkdir()
        (expected_album_dir / "Intro - BeatMaker.mp3").write_bytes(b"mp3")

        with (
            patch.object(bandcamp_dl.yt_dlp, "YoutubeDL") as mock_ydl,
            patch.object(bandcamp_dl.time, "sleep") as mock_sleep,
            redirect_stdout(StringIO()) as out,
        ):
            ydl_inst = mock_ydl.return_value.__enter__.return_value
            ydl_inst.extract_info.return_value = fake_info
            bandcamp_dl.download_one("https://artist.bandcamp.com/album/night-sessions", str(out_dir))

        self.assertIn("專輯資料夾", out.getvalue())
        self.assertIn("已存在，跳過", out.getvalue())
        ydl_inst.download.assert_not_called()
        mock_sleep.assert_not_called()

    def test_27_yt_to_mp3_scrape_direct_vs_fallback_and_existing_skip(self):
        out_dir = self.env["work"] / "yt_scrape_out"
        out_dir.mkdir()
        (out_dir / "Existing Song - Old Artist.mp3").write_bytes(b"mp3")

        scraped_songs = [
            {"song": "Existing Song", "artist": "Old Artist", "album": None, "yt_video_id": "v_exist"},
            {"song": "Direct Song", "artist": "Artist A", "album": None, "yt_video_id": "v_direct"},
            {"song": "Fallback Song", "artist": "Artist B", "album": None, "yt_video_id": None},
        ]
        dl_calls = []

        def fake_download_mp3(url, tmp_path):
            dl_calls.append((url, Path(tmp_path).name))
            return True

        with (
            patch.object(yt_dl, "make_output_dir", return_value=str(out_dir)),
            patch.object(yt_dl.yt_dlp, "YoutubeDL") as mock_ydl,
            patch.object(yt_dl, "_extract_music_from_video", return_value=scraped_songs),
            patch.object(yt_dl, "_search_youtube_fallback", return_value="v_fb123"),
            patch.object(yt_dl, "download_as_mp3", side_effect=fake_download_mp3),
            patch.object(yt_dl.time, "sleep"),
            redirect_stdout(StringIO()) as out,
        ):
            mock_ydl.return_value.__enter__.return_value.extract_info.return_value = {
                "title": "Demo Mix",
                "entries": [{"id": "src_vid", "title": "Source Video"}],
            }
            yt_dl.mode_scrape("https://www.youtube.com/watch?v=src_vid")

        self.assertEqual(
            dl_calls,
            [
                ("https://www.youtube.com/watch?v=v_direct", "Direct Song - Artist A"),
                ("https://www.youtube.com/watch?v=v_fb123", "Fallback Song - Artist B"),
            ],
        )
        text = out.getvalue()
        self.assertIn("直接下載: 1 首", text)
        self.assertIn("相似下載: 1 首", text)


if __name__ == "__main__":
    unittest.main()
