"""Exercise Finder-style startup with fake OS commands and no network."""
import os
from pathlib import Path
import subprocess


def test_mac_launcher_preserves_incompatible_venv(tmp_path):
    root = Path(__file__).resolve().parents[1]
    work = tmp_path / "Music Tools"
    work.mkdir()
    for name in ("start.sh", "requirements.txt"):
        (work / name).write_bytes((root / name).read_bytes())
    script = (root / "start.command").read_text().replace(
        "/opt/homebrew/bin:/usr/local/bin:", "").replace("/usr/bin/open", "mock-open")
    (work / "start.command").write_text(script)
    tools = work / "bin"
    tools.mkdir()

    def tool(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    tool(tools / "uname", "echo Darwin")
    tool(tools / "curl", "test -f ready && echo '<title>YT Music Tools</title>'")
    tool(tools / "mock-open", 'echo "$1" >> opened')
    tool(tools / "ffmpeg", "exit 0")
    tool(tools / "ffprobe", "exit 0")
    old = work / ".venv/bin/python"
    tool(old, "exit 1")
    tool(tools / "python3.12", """
if [ "$2" = venv ]; then
  mkdir -p "$3/bin"
  cp bin/runtime "$3/bin/python"
fi
""")
    tool(tools / "runtime", """
if [ "$2" = uvicorn ]; then
  echo "$0" > launched
  touch ready
  for i in 1 2 3 4 5; do
    test -e opened && exit 0
    sleep 1
  done
  exit 1
fi
exit 0
""")
    for _ in range(2):
        subprocess.run(["/bin/bash", str(work / "start.command")], cwd=tmp_path,
                       env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path)},
                       timeout=12, check=True)
    assert old.read_text().endswith("exit 1\n")
    assert ".venv-mac/bin/python" in (work / "launched").read_text()
    assert (work / "opened").read_text().splitlines() == ["http://127.0.0.1:8888/"] * 2

    # The app is already running, but the default URL handler fails.
    tool(tools / "mock-open", 'test "$1" = -a || exit 1; echo "$2 $3" > fallback')
    subprocess.run(["/bin/bash", str(work / "start.command")], cwd=tmp_path,
                   env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path)},
                   timeout=12, check=True)
    assert (work / "fallback").read_text().strip() == "Safari http://127.0.0.1:8888/"
