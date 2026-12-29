"""Shared offline QA isolation & temporary staging helpers for yt-spotify-tool.

All QA tests run inside an isolated temporary HOME/CWD, with credential
environment variables scrubbed, cache directories redirected to temp folders,
and non-loopback network connections blocked at the socket layer.

For pre-merge integration & Playwright GUI verification, `staged_integrated_env`
copies only pure source files (never config.py, .env, .cache, or user data) from
the current repo (if merged) or read-only sibling worktrees (`core-opt`, `web-gui`)
into an isolated temporary directory paired with a synthetic credential-free
`config.py`.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent

SECRET_ENV_VARS = (
    "ACRCLOUD_HOST",
    "ACRCLOUD_ACCESS_KEY",
    "ACRCLOUD_ACCESS_SECRET",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "SPOTIFY_SCOPE_WRITE",
    "SPOTIFY_TOKEN_CACHE",
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIPY_REDIRECT_URI",
    "SPOTIPY_CACHE",
    "YT_TOOL_WEB",
)

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", ""}

# Pure Python modules staged from core-opt (or local merged repo). Never includes config.py.
_CORE_STAGE_FILES = (
    "music.py",
    "service.py",
    "progress.py",
    "youtube_cards.py",
    "audio_source.py",
    "recognizer.py",
    "spotify_client.py",
    "utils.py",
    "waterfall.py",
    "slicer.py",
    "cover_match.py",
    "shazam_pipeline.py",
)

# Module names swapped/restored during staged_integrated_env so tests remain isolated.
_STAGED_MODULE_NAMES = (
    "config",
    "music",
    "service",
    "progress",
    "youtube_cards",
    "audio_source",
    "recognizer",
    "spotify_client",
    "utils",
    "waterfall",
    "slicer",
    "cover_match",
    "shazam_pipeline",
    "web",
    "web.app",
    "web.auth",
    "web.jobs",
    "web.security",
)


def _is_loopback_host(host: str | None) -> bool:
    if host is None:
        return True
    h = str(host).strip().lower()
    return h in _LOOPBACK_HOSTS or h.startswith("127.")


@contextmanager
def block_external_network():
    """Block any non-loopback INET/INET6 socket connection during offline tests."""
    orig_create_connection = socket.create_connection
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _guard_address(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) and address:
            host = address[0]
            if not _is_loopback_host(host):
                raise RuntimeError(f"Offline QA blocked external network connection to {host!r}")

    def guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else address
        if not _is_loopback_host(host):
            raise RuntimeError(f"Offline QA blocked external network connection to {host!r}")
        return orig_create_connection(address, *args, **kwargs)

    def guarded_connect(self, address):
        _guard_address(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _guard_address(self, address)
        return orig_connect_ex(self, address)

    with (
        patch.object(socket, "create_connection", guarded_create_connection),
        patch.object(socket.socket, "connect", guarded_connect),
        patch.object(socket.socket, "connect_ex", guarded_connect_ex),
    ):
        yield


@contextmanager
def isolated_workspace():
    """Run inside a temporary HOME/CWD with cleared secret env vars and temp caches."""
    with tempfile.TemporaryDirectory(prefix="yt_qa_") as raw_tmp:
        tmp_root = Path(raw_tmp)
        home_dir = tmp_root / "home"
        work_dir = tmp_root / "work"
        xdg_cfg = tmp_root / "xdg_config"
        xdg_cache = tmp_root / "xdg_cache"
        shazam_cache = tmp_root / "shazam_cache"
        yt_cache = tmp_root / "yt_cache"
        for d in (home_dir, work_dir, xdg_cfg, xdg_cache):
            d.mkdir(parents=True, exist_ok=True)

        old_cwd = os.getcwd()
        old_env = os.environ.copy()

        try:
            for key in SECRET_ENV_VARS:
                os.environ.pop(key, None)
            os.environ["HOME"] = str(home_dir)
            os.environ["XDG_CONFIG_HOME"] = str(xdg_cfg)
            os.environ["XDG_CACHE_HOME"] = str(xdg_cache)
            os.chdir(work_dir)

            patches = [patch.object(Path, "home", return_value=home_dir)]

            if "config" in sys.modules:
                cfg = sys.modules["config"]
                token_cache = tmp_root / "spotify_token_cache.json"
                patches.extend([
                    patch.object(cfg, "SHAZAM_CACHE_DIR", str(shazam_cache), create=True),
                    patch.object(cfg, "YT_MUSIC_CACHE_DIR", str(yt_cache), create=True),
                    patch.object(cfg, "ACRCLOUD_HOST", "", create=True),
                    patch.object(cfg, "ACRCLOUD_ACCESS_KEY", "", create=True),
                    patch.object(cfg, "ACRCLOUD_ACCESS_SECRET", "", create=True),
                    patch.object(cfg, "SPOTIFY_CLIENT_ID", "qa-dummy-client-id", create=True),
                    patch.object(cfg, "SPOTIFY_CLIENT_SECRET", "qa-dummy-client-secret", create=True),
                ])
                if hasattr(cfg, "get_shazam_cache_dir"):
                    patches.append(patch.object(cfg, "get_shazam_cache_dir", return_value=str(shazam_cache)))
                if hasattr(cfg, "get_yt_cache_dir"):
                    patches.append(patch.object(cfg, "get_yt_cache_dir", return_value=str(yt_cache)))
                if hasattr(cfg, "get_spotify_token_cache"):
                    patches.append(patch.object(cfg, "get_spotify_token_cache", return_value=str(token_cache)))
            if "recognizer" in sys.modules:
                rec = sys.modules["recognizer"]
                patches.append(
                    patch.object(rec, "SHAZAM_CACHE_DIR", str(shazam_cache), create=True)
                )

            with block_external_network():
                for p in patches:
                    p.start()
                try:
                    yield {
                        "root": tmp_root,
                        "home": home_dir,
                        "work": work_dir,
                        "shazam_cache": shazam_cache,
                        "yt_cache": yt_cache,
                    }
                finally:
                    for p in reversed(patches):
                        p.stop()
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)


def load_script_module(filename: str, module_name: str):
    """Import a hyphenated top-level script without mutating sys.modules permanently."""
    script_path = REPO_ROOT / filename
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script module {filename}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if hasattr(mod, "SPOTIFY_CLIENT_ID"):
        setattr(mod, "SPOTIFY_CLIENT_ID", "qa-dummy-client-id")
    if hasattr(mod, "SPOTIFY_CLIENT_SECRET"):
        setattr(mod, "SPOTIFY_CLIENT_SECRET", "qa-dummy-client-secret")
    return mod


def resolve_core_source_dir() -> tuple[Path, str]:
    """Return (dir, origin_label) for latest core modules (local merged repo or read-only sibling)."""
    env_override = os.environ.get("YT_QA_CORE_DIR", "").strip()
    if env_override:
        p = Path(env_override).resolve()
        if (p / "service.py").is_file():
            return p, f"env:{p.name}"

    if (REPO_ROOT / "service.py").is_file():
        return REPO_ROOT, "local"

    for sibling_name in ("gui-acceptance", "core-opt"):
        sibling = REPO_ROOT.parent / sibling_name
        if (sibling / "service.py").is_file():
            return sibling, f"sibling:{sibling_name}"

    raise FileNotFoundError(
        "Cannot locate core source (service.py) in local workspace or sibling worktrees."
    )


def resolve_web_source_dir() -> tuple[Path, str]:
    """Return (dir, origin_label) for web package & static assets (local merged repo or read-only sibling)."""
    env_override = os.environ.get("YT_QA_WEB_DIR", "").strip()
    if env_override:
        p = Path(env_override).resolve()
        if (p / "web" / "app.py").is_file():
            return p, f"env:{p.name}"

    if (REPO_ROOT / "web" / "app.py").is_file():
        return REPO_ROOT, "local"

    for sibling_name in ("gui-acceptance", "web-gui"):
        sibling = REPO_ROOT.parent / sibling_name
        if (sibling / "web" / "app.py").is_file():
            return sibling, f"sibling:{sibling_name}"

    raise FileNotFoundError(
        "Cannot locate web source (web/app.py & web/static) in local workspace or sibling worktrees."
    )


def _synthetic_config_source(shazam_cache: Path, yt_cache: Path, token_cache: Path) -> str:
    """Return a completely synthetic, credential-free config.py for temp staging."""
    return f'''"""Synthetic offline QA config (never reads .env or real credentials)."""
import os

SPOTIFY_CLIENT_ID = ""
SPOTIFY_CLIENT_SECRET = ""
SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SPOTIFY_SCOPE_WRITE = "playlist-modify-public playlist-modify-private playlist-read-private"
SHAZAM_CACHE_DIR = {str(shazam_cache)!r}
YT_MUSIC_CACHE_DIR = {str(yt_cache)!r}
SOUNDCLOUD_ENABLED = False
ACRCLOUD_HOST = ""
ACRCLOUD_ACCESS_KEY = ""
ACRCLOUD_ACCESS_SECRET = ""


def is_web_mode() -> bool:
    return os.environ.get("YT_TOOL_WEB", "").strip().lower() in ("1", "true", "yes")


def get_shazam_cache_dir() -> str:
    return SHAZAM_CACHE_DIR


def get_yt_cache_dir() -> str:
    return YT_MUSIC_CACHE_DIR


def get_spotify_client_id() -> str:
    return os.environ.get("SPOTIFY_CLIENT_ID", SPOTIFY_CLIENT_ID)


def get_spotify_client_secret() -> str:
    return os.environ.get("SPOTIFY_CLIENT_SECRET", SPOTIFY_CLIENT_SECRET)


def get_spotify_redirect_uri() -> str:
    return os.environ.get("SPOTIFY_REDIRECT_URI", SPOTIFY_REDIRECT_URI)


def get_spotify_token_cache() -> str:
    return os.environ.get("SPOTIFY_TOKEN_CACHE", {str(token_cache)!r})


def get_acrcloud_config() -> tuple[str, str, str]:
    return (
        os.environ.get("ACRCLOUD_HOST", ""),
        os.environ.get("ACRCLOUD_ACCESS_KEY", ""),
        os.environ.get("ACRCLOUD_ACCESS_SECRET", ""),
    )


def is_soundcloud_enabled() -> bool:
    return SOUNDCLOUD_ENABLED
'''


def _copy_web_tree(src_web_dir: Path, dst_web_dir: Path) -> None:
    """Copy web/ package & static/ assets excluding __pycache__ and dotfiles."""
    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {n for n in names if n == "__pycache__" or n.endswith(".pyc") or n.startswith(".")}

    shutil.copytree(src_web_dir, dst_web_dir, ignore=_ignore)


@contextmanager
def staged_integrated_env():
    """Stage pure core + web source files into an isolated temp directory with synthetic config.

    Never reads or copies real config.py, .env, .cache, or user downloads, and never
    modifies sibling worktrees. Restores sys.path and sys.modules cleanly on exit.
    """
    core_dir, core_origin = resolve_core_source_dir()
    web_dir, web_origin = resolve_web_source_dir()

    with isolated_workspace() as env:
        stage_dir = env["root"] / "stage"
        stage_dir.mkdir(parents=True, exist_ok=True)
        token_cache = env["root"] / "spotify_token_cache.json"

        # Copy pure core Python modules (never config.py / .env / .cache)
        for fname in _CORE_STAGE_FILES:
            src = core_dir / fname
            if src.is_file():
                shutil.copy2(src, stage_dir / fname)

        # Copy real web package & web/static HTML/JS/CSS
        _copy_web_tree(web_dir / "web", stage_dir / "web")

        # Write synthetic credential-free config.py
        (stage_dir / "config.py").write_text(
            _synthetic_config_source(env["shazam_cache"], env["yt_cache"], token_cache),
            encoding="utf-8",
        )

        saved_path = list(sys.path)
        saved_modules = {name: sys.modules.get(name) for name in _STAGED_MODULE_NAMES}

        try:
            for name in _STAGED_MODULE_NAMES:
                sys.modules.pop(name, None)
            sys.path.insert(0, str(stage_dir))
            importlib.invalidate_caches()

            staged_config = importlib.import_module("config")
            staged_music = importlib.import_module("music")
            staged_service = importlib.import_module("service")
            staged_web_security = importlib.import_module("web.security")
            staged_web_auth = importlib.import_module("web.auth")
            staged_web_jobs = importlib.import_module("web.jobs")
            staged_web_app = importlib.import_module("web.app")

            yield {
                **env,
                "stage_dir": stage_dir,
                "token_cache": token_cache,
                "core_origin": core_origin,
                "web_origin": web_origin,
                "config": staged_config,
                "music": staged_music,
                "service": staged_service,
                "web_security": staged_web_security,
                "web_auth": staged_web_auth,
                "web_jobs": staged_web_jobs,
                "web_app": staged_web_app,
            }
        finally:
            sys.path[:] = saved_path
            for name in _STAGED_MODULE_NAMES:
                prev = saved_modules.get(name)
                if prev is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = prev
            importlib.invalidate_caches()
