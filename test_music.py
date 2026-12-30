"""Offline regression checks for the local/origin integration."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import music
import utils

spec = importlib.util.spec_from_file_location(
    "instagram_download", Path(__file__).with_name("instagram-to-mp3.py")
)
instagram = importlib.util.module_from_spec(spec)
spec.loader.exec_module(instagram)

yt_spec = importlib.util.spec_from_file_location(
    "youtube_download", Path(__file__).with_name("yt-to-mp3.py")
)
youtube = importlib.util.module_from_spec(yt_spec)
yt_spec.loader.exec_module(youtube)


class IntegrationTests(unittest.TestCase):
    def test_first_hour_menu_command(self):
        url = "https://youtu.be/example"
        with patch("builtins.input", return_value="5"):
            command = music._ask_youtube(url)
        self.assertEqual(command[2:], ["download", "--first-hour", url])

    def test_partial_download_range_and_separate_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            # A full copy must not cause the partial download to be skipped.
            Path(directory, "Mix.mp3").touch()
            with patch.object(youtube, "make_output_dir", return_value=directory), \
                 patch.object(youtube.yt_dlp, "YoutubeDL") as ydl, \
                 patch.object(youtube.time, "sleep"), \
                 patch.object(youtube, "print_summary") as summary:
                client = ydl.return_value.__enter__.return_value
                client.extract_info.return_value = {"id": "example", "title": "Mix"}
                client.download.return_value = 0
                self.assertTrue(youtube.mode_download("https://youtu.be/example", first_hour=True))
                opts = ydl.call_args.args[0]
                ranges = list(opts["download_ranges"]({"duration": 10800}, None))
                self.assertEqual(ranges, [{"start_time": 0, "end_time": 3600}])
                self.assertIn("[前一小時]", opts["outtmpl"])
                self.assertEqual(opts["postprocessor_args"]["ffmpeg"], ["-metadata", "genre="])
                summary.assert_called_once_with(["Mix"], [], [])
                Path(directory, "Mix [前一小時].mp3").touch()
                client.download.reset_mock()
                self.assertTrue(youtube.mode_download("https://youtu.be/example", first_hour=True))
                client.download.assert_not_called()

    def test_full_download_keeps_range_unset_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(youtube, "make_output_dir", return_value=directory), \
                 patch.object(youtube.yt_dlp, "YoutubeDL") as ydl, \
                 patch.object(youtube.time, "sleep"), \
                 patch.object(youtube, "print_summary") as summary:
                client = ydl.return_value.__enter__.return_value
                client.extract_info.return_value = {"id": "example", "title": "Mix"}
                client.download.return_value = 1
                self.assertFalse(youtube.mode_download("https://youtu.be/example"))
                self.assertNotIn("download_ranges", ydl.call_args.args[0])
                summary.assert_called_once_with([], [], ["Mix"])

    def test_first_hour_cli_preserves_exit_status(self):
        url = "https://youtu.be/example"
        for success in (True, False):
            with self.subTest(success=success), patch.object(
                youtube, "mode_download", return_value=success
            ) as download:
                self.assertEqual(youtube.main(["download", "--first-hour", url]),
                                 0 if success else 1)
                download.assert_called_once_with(url, first_hour=True)

    def test_first_hour_keeps_url_validation_and_web_noninteractive_mode(self):
        with patch.object(youtube.yt_dlp, "YoutubeDL") as ydl:
            self.assertFalse(youtube.mode_download("https://youtube.com.example.org/x",
                                                  first_hour=True))
            ydl.assert_not_called()
        with patch.object(youtube.config, "is_web_mode", return_value=True), \
             patch("builtins.input", side_effect=AssertionError("must not prompt")):
            self.assertEqual(youtube.main(["download", "--first-hour"]), 1)

    def test_all_platforms_use_active_python(self):
        cases = [
            ("https://www.instagram.com/reel/example/", None, "instagram-to-mp3.py"),
            ("https://open.spotify.com/playlist/example", None, "spotify-to-mp3.py"),
            ("https://artist.bandcamp.com/album/example", None, "bandcamp-to-mp3.py"),
            ("https://soundcloud.com/artist/song", None, "soundcloud-to-mp3.py"),
            ("https://youtu.be/example", "1", "yt-to-mp3.py"),
            ("https://youtu.be/example", "2", "shazam_pipeline.py"),
            ("https://youtu.be/example", "3", "yt-to-spotify.py"),
        ]
        for url, choice, script in cases:
            with self.subTest(url=url, choice=choice):
                command = music.build_command(url, choice)
                self.assertEqual(command[0], sys.executable)
                self.assertEqual(Path(command[1]).name, script)
                self.assertIn(url, command)

    def test_instagram_hostname_boundary(self):
        for url in ("https://instagram.com.example.org/reel/x",
                    "https://example.org/?url=instagram.com", "https://[invalid"):
            self.assertIsNone(music.detect_platform(url))

    def test_output_is_under_home_music(self):
        with tempfile.TemporaryDirectory() as home:
            with patch.object(utils.Path, "home", return_value=Path(home)):
                output = Path(utils.make_output_dir())
                self.assertEqual(output.parent, Path(home) / "Music")
                self.assertTrue(output.is_dir())
                self.assertEqual(utils.make_output_dir(), str(output))

    @patch.object(instagram.yt_dlp, "YoutubeDL")
    def test_instagram_success_and_failure(self, ydl):
        download = ydl.return_value.__enter__.return_value.download
        download.return_value = 0
        self.assertTrue(instagram.download_one("https://instagram.com/reel/x", "/tmp"))
        download.return_value = 1
        self.assertFalse(instagram.download_one("https://instagram.com/reel/x", "/tmp"))
        download.side_effect = instagram.yt_dlp.utils.DownloadError("offline")
        self.assertFalse(instagram.download_one("https://instagram.com/reel/x", "/tmp"))


if __name__ == "__main__":
    unittest.main()
