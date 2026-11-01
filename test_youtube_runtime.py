import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audio_source
from utils import youtube_runtime_options


class RuntimeTests(unittest.TestCase):
    def test_venv_deno_found_without_path_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            deno = Path(directory) / 'deno'
            deno.touch()
            with patch.object(sys, 'executable', str(Path(directory) / 'python')):
                self.assertEqual(youtube_runtime_options(),
                                 {'js_runtimes': {'deno': {'path': str(deno)}}})

    @patch('utils.Path.is_file', return_value=False)
    @patch('utils.shutil.which', return_value='/usr/bin/deno')
    def test_path_fallback(self, which, exists):
        self.assertEqual(youtube_runtime_options()['js_runtimes']['deno']['path'], '/usr/bin/deno')

    @patch('utils.Path.is_file', return_value=False)
    @patch('utils.shutil.which', return_value=None)
    def test_missing_runtime_is_not_fabricated(self, which, exists):
        self.assertEqual(youtube_runtime_options(), {})

    @patch.object(audio_source, 'youtube_runtime_options', return_value={'js_runtimes': {'deno': {'path': '/test/deno'}}})
    @patch.object(audio_source.yt_dlp, 'YoutubeDL')
    def test_recognition_download_receives_runtime(self, ydl, runtime):
        with tempfile.TemporaryDirectory() as directory:
            audio_source.download_audio('example', directory)
        self.assertEqual(ydl.call_args.args[0]['js_runtimes']['deno']['path'], '/test/deno')
        ydl.return_value.__enter__.return_value.extract_info.assert_called_once_with(
            'https://www.youtube.com/watch?v=example', download=True)


if __name__ == '__main__':
    unittest.main()
