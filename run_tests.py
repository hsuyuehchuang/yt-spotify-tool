"""Run the offline suite without importing the working copy or user settings."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="music-tests-") as tmp:
        work = Path(tmp) / "src"
        home = Path(tmp) / "home"
        work.mkdir()
        home.mkdir()
        shutil.copyfile(root / ".env.example", work / ".env.example")
        for name in ("start.command", "start.sh", "requirements.txt"):
            shutil.copyfile(root / name, work / name)
        for path in root.glob("*.py"):
            shutil.copyfile(path, work / path.name)
        for name in ("web", "tests"):
            shutil.copytree(root / name, work / name,
                            ignore=shutil.ignore_patterns(".*", "__pycache__"))
        env = {"PATH": os.environ["PATH"], "HOME": str(home),
               "XDG_CACHE_HOME": str(home / ".cache"), "TMPDIR": tmp,
               "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        command = [sys.executable, "-m", "pytest", "-q", "-ra"]
        if sys.argv[1:] == ["--browser"]:
            command = [sys.executable, "tests/qa_playwright_e2e.py"]
        return subprocess.call(command, cwd=work, env=env)


if __name__ == "__main__":
    sys.exit(main())
