"""Shared offline QA isolation helpers for yt-spotify-tool.

All QA tests run inside an isolated temporary HOME/CWD, with credential
environment variables scrubbed, cache directories redirected to temp folders,
and non-loopback network connections blocked at the socket layer.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import importlib.util
import os
from pathlib import Path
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
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIPY_REDIRECT_URI",
    "SPOTIPY_CACHE",
)

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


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
                patches.extend([
                    patch.object(cfg, "SHAZAM_CACHE_DIR", str(shazam_cache), create=True),
                    patch.object(cfg, "ACRCLOUD_HOST", "", create=True),
                    patch.object(cfg, "ACRCLOUD_ACCESS_KEY", "", create=True),
                    patch.object(cfg, "ACRCLOUD_ACCESS_SECRET", "", create=True),
                    patch.object(cfg, "SPOTIFY_CLIENT_ID", "qa-dummy-client-id", create=True),
                    patch.object(cfg, "SPOTIFY_CLIENT_SECRET", "qa-dummy-client-secret", create=True),
                ])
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


def discover_service_module():
    """Locate service.py with async run_job if present in the workspace."""
    if not (REPO_ROOT / "service.py").exists():
        return None, "PENDING INTEGRATION: service.py is not yet present on this branch"
    try:
        mod = importlib.import_module("service")
    except Exception as exc:
        return None, f"PENDING INTEGRATION: failed to import service.py ({exc})"
    if not hasattr(mod, "run_job"):
        return None, "PENDING INTEGRATION: service.py does not expose run_job"
    return mod, None


def discover_web_app():
    """Locate FastAPI web app via YT_QA_WEB_APP=module:attr or standard candidate names."""
    override = os.environ.get("YT_QA_WEB_APP", "").strip()
    candidates: list[tuple[str, str]] = []
    if override and ":" in override:
        mod_name, attr_name = override.split(":", 1)
        candidates.append((mod_name.strip(), attr_name.strip()))
    candidates.extend([
        ("web", "app"),
        ("app", "app"),
        ("server", "app"),
        ("web_app", "app"),
        ("web.app", "app"),
        ("gui", "app"),
    ])

    for mod_name, attr_name in candidates:
        parts = mod_name.split(".")
        file_candidate = REPO_ROOT.joinpath(*parts).with_suffix(".py")
        pkg_candidate = REPO_ROOT.joinpath(*parts, "__init__.py")
        if not (file_candidate.exists() or pkg_candidate.exists()):
            continue
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:
            return None, f"PENDING INTEGRATION: failed to import {mod_name} ({exc})"
        app_obj = getattr(mod, attr_name, None)
        if app_obj is not None:
            return app_obj, None

    return (
        None,
        "PENDING INTEGRATION: Web FastAPI app module (web.py / app.py / server.py / web/app.py) "
        "is not yet present on this branch",
    )
