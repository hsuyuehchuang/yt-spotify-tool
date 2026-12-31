"""Standalone Playwright Desktop / Tablet / Mobile acceptance test for the real Web GUI.

Tests the REAL `web/static/index.html`, `web/static/app.js`, and `web/static/styles.css`
served by the real `web.app:create_app` FastAPI app (staged read-only into an isolated
temporary directory with a synthetic credential-free `config.py`), with mocked external
APIs, mocked OAuth exchange, and mocked job events.

Usage:
  1. Run directly (launches real staged FastAPI app on loopback 127.0.0.1 with mock backend):
       python tests/qa_playwright_e2e.py

  2. Run against an already-running local loopback server (e.g. post-merge):
       python tests/qa_playwright_e2e.py --base-url http://127.0.0.1:8888

  3. Optional explicit local Chrome/Chromium executable:
       python tests/qa_playwright_e2e.py --executable-path /usr/bin/google-chrome

Guarantees:
  - Strict loopback-only networking (127.0.0.1 / localhost); any external request is aborted
    and fails the acceptance run.
  - Isolated temporary HOME / CWD / XDG dirs / token cache; never touches real .env, .cache,
    downloads, or sibling workspaces.
  - Verifies Desktop (1280x800), Tablet (768x1024), and Mobile (390x844) end-to-end flows:
    auth login/logout, URL resolve, live SSE progress, song results + XSS safety, TXT/CSV
    export + CSV formula escaping, job cancel, history, and zero horizontal overflow.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import shutil
import socket
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import uvicorn

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import qa_env  # noqa: E402

VIEWPORTS = {
    "desktop": {"width": 1280, "height": 800, "is_mobile": False, "has_touch": False},
    "tablet": {"width": 768, "height": 1024, "is_mobile": False, "has_touch": True},
    "mobile": {"width": 390, "height": 844, "is_mobile": True, "has_touch": True},
}

YOUTUBE_FAST_URL = "https://www.youtube.com/watch?v=qaMixFast01"
YOUTUBE_CANCEL_URL = "https://www.youtube.com/watch?v=qaCancelSlow"
SPOTIFY_URL = "https://open.spotify.com/playlist/qaExample123"
SPOOFED_URL = "https://evil.example/?q=youtube.com"


class MockSpotifyOAuth:
    """Offline OAuth stub bound strictly to local loopback /callback (never hits Spotify)."""

    def __init__(self, *, base_url: str, cache_handler, state: str | None = None, **_kwargs):
        self._base_url = base_url.rstrip("/")
        self.cache_handler = cache_handler
        self._state = state

    def get_authorize_url(self, state: str | None = None) -> str:
        eff_state = state or self._state or "qa-state"
        return f"{self._base_url}/callback?code=qa-mock-code&state={eff_state}"

    def get_access_token(self, code: str | None = None, as_dict: bool = False, check_cache: bool = False):
        if not code:
            return None
        token_info = {
            "access_token": "qa-mock-access-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": int(time.time()) + 3600,
            "scope": "playlist-modify-public playlist-modify-private playlist-read-private",
        }
        self.cache_handler.save_token_to_cache(token_info)
        return token_info if as_dict else token_info["access_token"]

    def validate_token(self, token_info: dict | None) -> dict | None:
        if not token_info or not token_info.get("access_token"):
            return None
        if token_info.get("expires_at", 0) <= time.time():
            return None
        return token_info


async def mock_service_runner(
    url: str,
    action: str,
    playlist_name: str | None,
    emit,
    *,
    sp=None,
    fine: bool = False,
    refresh: bool = False,
    acrcloud: bool = False,
) -> dict[str, Any]:
    """Deterministic offline service.run_job stub driving real web/jobs.py SSE events."""
    emit({"type": "log", "message": f"[QA mock] 開始 {action}（fine={fine}, refresh={refresh}, acrcloud={acrcloud}）"})

    if "qaCancelSlow" in url:
        emit({"type": "progress", "pct": 20, "hits": 0, "eta": 180})
        emit({"type": "log", "message": "[QA mock] 模擬長任務等待取消..."})
        await asyncio.Event().wait()  # cancelled cleanly by JobManager.cancel_job
        return {"status": "partial", "songs": [], "playlist_url": None}

    emit({"type": "progress", "pct": 25, "hits": 0, "eta": 45})
    await asyncio.sleep(0.25)

    song_1 = {
        "song": "Afterhours Drive",
        "artist": "Low Heat",
        "pos": 12.0,
        "status": "spotify" if sp is not None else "recognized",
        "uri": "spotify:track:1a2b3c4d5e6f7g8h" if sp is not None else None,
    }
    emit({"type": "song", **song_1})
    emit({"type": "progress", "pct": 60, "hits": 1, "eta": 18})
    emit({"type": "log", "message": "[QA mock] 命中第 1 首：Afterhours Drive"})
    await asyncio.sleep(0.15)

    # Include XSS & CSV formula probe to verify real frontend escaping & CSV protection
    song_2 = {
        "song": "=HYPERLINK(\"http://evil\",\"<img src=x onerror=window.__xss=1>\")",
        "artist": "Safe Artist",
        "pos": 75.5,
        "status": "not_found",
        "uri": None,
    }
    emit({"type": "song", **song_2})
    emit({"type": "progress", "pct": 100, "hits": 2, "eta": 0})
    emit({"type": "log", "message": "[QA mock] 辨識完成，共 2 首"})

    return {
        "status": "completed",
        "songs": [song_1, song_2],
        "playlist_url": "https://open.spotify.com/playlist/qaMockPlaylist123" if sp is not None else None,
    }


async def mock_subprocess_exec(*_args, **_kwargs):
    """Offline mock subprocess for download actions (never spawns yt-dlp)."""
    class _FakeStdout:
        def __init__(self):
            self._chunks = [
                b"[1/2] Track A\nYT_PROGRESS [50, 10]\n",
                b"[2/2] Track B\nYT_PROGRESS [100, null]\n",
            ]

        async def read(self, _n: int = 4096) -> bytes:
            await asyncio.sleep(0.55)
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeProc:
        def __init__(self):
            self.stdout = _FakeStdout()
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self) -> int:
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    return _FakeProc()


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_staged_web_server(staged: dict) -> tuple[uvicorn.Server, threading.Thread, str, Any]:
    """Start the real FastAPI web app on an ephemeral 127.0.0.1 port with mocked backend."""
    port = _pick_free_loopback_port()
    base_url = f"http://127.0.0.1:{port}"
    web_app_mod = staged["web_app"]

    def oauth_factory(**kwargs):
        return MockSpotifyOAuth(base_url=base_url, **kwargs)

    settings = web_app_mod.WebSettings(
        host="127.0.0.1",
        port=port,
        allowed_hosts={f"127.0.0.1:{port}", "127.0.0.1"},
        allowed_origins={base_url},
        spotify_client_id="qa-dummy-client-id",
        spotify_client_secret="qa-dummy-client-secret",
        spotify_redirect_uri=f"{base_url}/callback",
        token_cache_path=staged["token_cache"],
        allow_config_fallback=False,
        heartbeat_interval=5.0,
        oauth_factory=oauth_factory,
        service_runner=mock_service_runner,
        subprocess_exec=mock_subprocess_exec,
    )
    app = web_app_mod.create_app(settings)

    uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(uvi_cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("Timed out waiting for local FastAPI server startup")
        time.sleep(0.05)

    return server, thread, base_url, app


def _detect_browser_executable(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for candidate in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _install_loopback_guard(context, blocked_urls: list[str]) -> None:
    """Abort every non-loopback request so Playwright can never connect externally."""
    def handle_route(route):
        parsed = urlsplit(route.request.url)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            blocked_urls.append(route.request.url)
            route.abort("blockedbyclient")
            return
        route.continue_()

    context.route("**/*", handle_route)


def _assert_no_horizontal_overflow(page, label: str) -> None:
    metrics = page.evaluate(
        "() => ({scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth})"
    )
    if metrics["scrollWidth"] > metrics["innerWidth"] + 1:
        raise AssertionError(
            f"[{label}] Horizontal overflow detected: "
            f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
        )


def _resolve_url_via_ui(page, url: str) -> None:
    url_input = page.locator("#urlInput")
    url_input.fill(url)
    with page.expect_response(lambda r: r.url.endswith("/api/resolve") and r.request.method == "POST"):
        page.locator("#resolveBtn").click()


def _run_viewport_acceptance(browser, base_url: str, viewport_name: str, vp_cfg: dict) -> dict:
    blocked_urls: list[str] = []
    page_errors: list[str] = []
    console_errors: list[str] = []
    sse_seen = {"count": 0}

    context = browser.new_context(
        viewport={"width": vp_cfg["width"], "height": vp_cfg["height"]},
        is_mobile=vp_cfg["is_mobile"],
        has_touch=vp_cfg["has_touch"],
    )
    _install_loopback_guard(context, blocked_urls)
    page = context.new_page()
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

    def _on_response(resp):
        if "/api/jobs/" in resp.url and "/events" in resp.url and resp.status == 200:
            sse_seen["count"] += 1

    page.on("response", _on_response)

    try:
        # 1. Load real web/static/index.html + styles.css + app.js
        resp = page.goto(base_url, wait_until="networkidle", timeout=15000)
        assert resp is not None and resp.status == 200, f"Unexpected status: {resp and resp.status}"
        _assert_no_horizontal_overflow(page, f"{viewport_name}:initial")

        # Verify key controls visible & inside viewport
        url_input = page.locator("#urlInput")
        url_input.wait_for(state="visible", timeout=5000)
        box = url_input.bounding_box()
        assert box is not None and box["width"] > 80 and box["x"] + box["width"] <= vp_cfg["width"] + 1, (
            f"[{viewport_name}] #urlInput clipped: {box}"
        )

        # Wait for initial /api/auth/status rendering
        page.wait_for_function(
            "() => document.getElementById('authBadgeText').textContent.includes('未登入')",
            timeout=5000,
        )
        page.locator("#loginBtn").wait_for(state="visible", timeout=5000)

        # No client settings and no login are distinct blockers for Spotify only.
        page.route("**/api/auth/status", lambda r: r.fulfill(
            json={"configured": False, "authenticated": False, "acrcloud_configured": False}
        ))
        page.reload(wait_until="networkidle")
        _resolve_url_via_ui(page, SPOTIFY_URL + "?si=qa")
        page.locator("#resolveHint").filter(has_text=".env").wait_for(timeout=3000)
        assert page.locator("#startJobBtn").is_hidden()
        assert page.locator("#loginBtn").is_hidden()
        _assert_no_horizontal_overflow(page, f"{viewport_name}:spotify-config")
        _resolve_url_via_ui(page, YOUTUBE_FAST_URL)
        page.locator("#startJobBtn").wait_for(state="visible", timeout=3000)
        page.unroute("**/api/auth/status")
        page.reload(wait_until="networkidle")
        _resolve_url_via_ui(page, SPOTIFY_URL)
        page.locator("#resolveHint").filter(has_text="登入 Spotify").wait_for(timeout=3000)
        assert page.locator("#startJobBtn").is_hidden()

        # 2. Local OAuth login flow (/login -> cookie -> /callback -> /?auth=success)
        page.locator("#loginBtn").click()
        page.wait_for_function(
            "() => document.getElementById('authBadgeText').textContent.includes('已授權')",
            timeout=8000,
        )
        page.locator("#logoutBtn").wait_for(state="visible", timeout=5000)
        assert page.locator("#optSpotify").is_checked(), f"[{viewport_name}] #optSpotify should be checked after login"

        # 3. Resolve flow: YouTube (4 actions), Spotify (1 action), Spoofed (error + hidden)
        _resolve_url_via_ui(page, YOUTUBE_FAST_URL)
        page.wait_for_function(
            "() => document.getElementById('platformBadge').textContent.trim() === 'YouTube'",
            timeout=5000,
        )
        action_cards = page.locator("#actionGrid .action-card")
        assert action_cards.count() == 4, f"[{viewport_name}] Expected 4 YouTube actions, got {action_cards.count()}"
        page.route("**/api/folders/pick", lambda r: r.fulfill(json={"id":"picked","path":"/tmp/測試 音樂"}))
        page.locator("#pickFolder").click()
        page.locator("#resetFolder").wait_for(state="visible", timeout=3000)
        assert page.locator("#folderPath").inner_text() == "/tmp/測試 音樂"
        _assert_no_horizontal_overflow(page, f"{viewport_name}:folder")
        page.locator("#resetFolder").click()
        assert "~/Music" in page.locator("#folderPath").inner_text()
        url_input.fill(SPOTIFY_URL)
        assert page.locator("#actionSection").is_hidden(), "URL edit retained old actions"

        _resolve_url_via_ui(page, SPOTIFY_URL)
        page.wait_for_function(
            "() => document.getElementById('platformBadge').textContent.trim() === 'Spotify'",
            timeout=5000,
        )
        assert action_cards.count() == 1, f"[{viewport_name}] Expected 1 Spotify action, got {action_cards.count()}"

        _resolve_url_via_ui(page, SPOOFED_URL)
        page.wait_for_function(
            "() => document.getElementById('resolveHint').textContent.includes('無法辨識')",
            timeout=5000,
        )
        assert page.locator("#actionSection").is_hidden(), f"[{viewport_name}] #actionSection should hide on invalid URL"

        # 4. Start Shazam job + live SSE progress + rendered song results & XSS check
        _resolve_url_via_ui(page, YOUTUBE_FAST_URL)
        shazam_card = page.locator("#actionGrid .action-card", has_text="聲紋辨識")
        shazam_card.wait_for(state="visible", timeout=5000)
        shazam_card.click()
        page.locator("#serviceOptions").wait_for(state="visible", timeout=5000)
        page.locator("#playlistNameInput").fill("QA Acceptance Mix")
        page.locator("#optFine").check()

        with page.expect_response(lambda r: r.url.endswith("/api/jobs") and r.request.method == "POST"):
            page.locator("#startJobBtn").click()

        page.locator("#jobSection").wait_for(state="visible", timeout=5000)
        page.wait_for_function(
            "() => document.getElementById('jobStatusBadge').textContent.trim() === '已完成'",
            timeout=10000,
        )
        assert page.locator("#metricPct").inner_text().strip() == "100%"
        assert page.locator("#metricHits").inner_text().strip() == "2"
        assert page.locator("#songsCountBadge").inner_text().strip() == "2 首"
        assert page.locator("#songsBody tr").count() == 2
        songs_text = page.locator("#songsBody").inner_text()
        assert "Afterhours Drive" in songs_text and "Low Heat" in songs_text
        assert "Safe Artist" in songs_text

        # Verify XSS payload was rendered purely as text (zero injected <img> / window.__xss)
        xss_state = page.evaluate(
            "() => ({imgs: document.querySelectorAll('#songsBody img').length, xssFlag: Boolean(window.__xss)})"
        )
        assert xss_state == {"imgs": 0, "xssFlag": False}, f"[{viewport_name}] XSS guard failed: {xss_state}"

        # Verify Spotify playlist banner & logs
        page.locator("#playlistBanner").wait_for(state="visible", timeout=5000)
        assert page.locator("#playlistLink").get_attribute("href") == "https://open.spotify.com/playlist/qaMockPlaylist123"
        assert page.locator("#logConsole").is_hidden()
        page.locator("#toggleLogsBtn").click()
        assert page.locator("#logConsole").is_visible()
        assert page.locator("#logConsole .log-line").count() >= 2
        assert sse_seen["count"] >= 1, f"[{viewport_name}] Expected live SSE connection to /events"
        _assert_no_horizontal_overflow(page, f"{viewport_name}:results")

        # 5. Export verification (TXT & CSV + CSV formula sanitization)
        txt_href = page.locator("#exportTxtBtn").get_attribute("href")
        csv_href = page.locator("#exportCsvBtn").get_attribute("href")
        assert txt_href and "format=txt" in txt_href
        assert csv_href and "format=csv" in csv_href

        txt_resp = context.request.get(base_url.rstrip("/") + txt_href)
        csv_resp = context.request.get(base_url.rstrip("/") + csv_href)
        assert txt_resp.status == 200
        assert "attachment;" in (txt_resp.headers.get("content-disposition") or "")
        assert "Afterhours Drive - Low Heat" in txt_resp.text()
        assert csv_resp.status == 200
        csv_body = csv_resp.text()
        assert csv_body.startswith("pos,song,artist,status,uri,spotify_url")
        assert "'=HYPERLINK" in csv_body, f"[{viewport_name}] CSV formula injection protection missing"

        # 6. Cancel flow on slow running job
        _resolve_url_via_ui(page, YOUTUBE_CANCEL_URL)
        page.locator("#actionGrid .action-card", has_text="聲紋辨識").click()
        with page.expect_response(lambda r: r.url.endswith("/api/jobs") and r.request.method == "POST"):
            page.locator("#startJobBtn").click()

        page.wait_for_function(
            "() => document.getElementById('jobStatusBadge').textContent.trim() === '執行中'"
            " && document.getElementById('metricPct').textContent.trim() === '20%'"
            " && document.getElementById('metricEta').textContent.trim() === '03:00'",
            timeout=8000,
        )
        cancel_btn = page.locator("#cancelJobBtn")
        cancel_btn.wait_for(state="visible", timeout=5000)
        with page.expect_response(lambda r: "/cancel" in r.url and r.request.method == "POST"):
            cancel_btn.click()

        page.wait_for_function(
            "() => document.getElementById('jobStatusBadge').textContent.trim() === '已取消'",
            timeout=8000,
        )
        assert cancel_btn.is_hidden(), f"[{viewport_name}] #cancelJobBtn should hide after cancellation"
        _assert_no_horizontal_overflow(page, f"{viewport_name}:cancelled")

        # Verify a partial transfer and its final state, without fetching media.
        _resolve_url_via_ui(page, SPOTIFY_URL)
        page.locator("#startJobBtn").click()
        page.wait_for_function("() => document.querySelector('#metricPct').textContent === '25%'", timeout=5000)
        assert page.locator("#metricHits").inner_text() == "1 / 2"
        assert "Track A" in page.locator("#transferStatus").inner_text()
        assert page.locator("#progressBarWrap").get_attribute("aria-valuenow") == "25"
        page.wait_for_function("() => document.querySelector('#metricPct').textContent === '100%'", timeout=5000)
        assert "YT_PROGRESS" not in page.locator("#logConsole").text_content()
        _assert_no_horizontal_overflow(page, f"{viewport_name}:download")

        # 7. History list & Logout
        page.locator("#historySection").wait_for(state="visible", timeout=5000)
        assert page.locator("#historyList .history-item").count() >= 2
        with page.expect_response(lambda r: r.url.endswith("/api/auth/logout") and r.request.method == "POST"):
            page.locator("#logoutBtn").click()
        page.wait_for_function(
            "() => document.getElementById('authBadgeText').textContent.includes('未登入')",
            timeout=5000,
        )

        assert page.locator("#startJobBtn").is_hidden(), "Spotify action remained available after logout"
        assert not blocked_urls, f"[{viewport_name}] Blocked external network attempts: {blocked_urls}"
        assert not page_errors, f"[{viewport_name}] Unhandled page errors: {page_errors}"
        assert not console_errors, f"[{viewport_name}] Browser console errors: {console_errors}"
        return {
            "viewport": viewport_name,
            "width": vp_cfg["width"],
            "height": vp_cfg["height"],
            "status": "passed",
            "sse_connections": sse_seen["count"],
            "blocked_external_requests": 0,
        }
    finally:
        context.close()


def run_acceptance(*, base_url: str | None = None, executable_path: str | None = None) -> dict:
    """Run full Desktop, Tablet, and Mobile acceptance suite against real web/static UI."""
    from playwright.sync_api import sync_playwright

    if base_url:
        parsed = urlsplit(base_url)
        if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"Refusing non-loopback target URL: {base_url}")

    with qa_env.staged_integrated_env() as staged:
        server = None
        server_thread = None
        app = None
        try:
            if base_url:
                target_url = base_url.rstrip("/")
                mode = "external-loopback"
            else:
                server, server_thread, target_url, app = _start_staged_web_server(staged)
                mode = f"staged({staged['core_origin']}+{staged['web_origin']})"

            exe = _detect_browser_executable(executable_path)
            launch_kwargs: dict[str, Any] = {"headless": True}
            if exe:
                launch_kwargs["executable_path"] = exe

            results = []
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(**launch_kwargs)
                except Exception:
                    if "executable_path" in launch_kwargs and not executable_path:
                        browser = pw.chromium.launch(headless=True)
                    else:
                        raise
                try:
                    for vp_name, vp_cfg in VIEWPORTS.items():
                        # Reset auth cache between viewports so each viewport verifies full login/logout
                        if app is not None:
                            app.state.auth_manager.logout()
                        res = _run_viewport_acceptance(browser, target_url, vp_name, vp_cfg)
                        results.append(res)
                finally:
                    browser.close()

            return {
                "mode": mode,
                "core_source": staged["core_origin"],
                "web_source": staged["web_origin"],
                "results": results,
            }
        finally:
            if server is not None:
                server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=5.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline Playwright Desktop / Tablet / Mobile acceptance runner for real web/static UI"
    )
    parser.add_argument(
        "--base-url",
        help="Optional local loopback URL of an already-running Web GUI (e.g. http://127.0.0.1:8888)",
    )
    parser.add_argument(
        "--executable-path",
        help="Optional path to local Chrome/Chromium binary",
    )
    args = parser.parse_args(argv)

    summary = run_acceptance(base_url=args.base_url, executable_path=args.executable_path)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
