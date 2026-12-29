"""Standalone Playwright mobile & desktop acceptance test script (local, offline, mocked API/SSE).

Usage:
  1. Self-test right now (uses built-in local 127.0.0.1 mock API/SSE server + reference UI):
       python tests/qa_playwright_e2e.py --self-test

  2. Post-merge against the real Web GUI (already running locally on 127.0.0.1):
       python tests/qa_playwright_e2e.py --base-url http://127.0.0.1:8888 --mock-api

  3. Optional custom browser executable (if Playwright bundled Chromium is not installed):
       python tests/qa_playwright_e2e.py --self-test --executable-path /usr/bin/google-chrome

Guarantees:
  - Runs strictly against loopback (127.0.0.1 / localhost); ANY non-loopback request is aborted
    and fails the acceptance run.
  - Uses isolated temporary HOME / XDG_CONFIG_HOME / XDG_CACHE_HOME and scrubs secret env vars.
  - Never touches real .env, .cache, ~/Music downloads, or third-party APIs.
"""

from __future__ import annotations

import argparse
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import music  # noqa: E402
import qa_env  # noqa: E402

VIEWPORTS = {
    "desktop": {"width": 1280, "height": 800, "is_mobile": False, "has_touch": False},
    "mobile": {"width": 390, "height": 844, "is_mobile": True, "has_touch": True},
}

YOUTUBE_ACTIONS = ["download", "scrape_download", "cards", "shazam"]
SINGLE_ACTION_PLATFORMS = {"spotify", "bandcamp", "soundcloud", "instagram"}


def resolve_contract(url: str) -> dict:
    """Contract-compliant URL resolver backed by music.detect_platform."""
    plat = music.detect_platform(url or "")
    if plat == "youtube":
        return {"platform": "youtube", "actions": list(YOUTUBE_ACTIONS)}
    if plat in SINGLE_ACTION_PLATFORMS:
        return {"platform": plat, "actions": ["download"]}
    return {"platform": None, "actions": []}


# ---------------------------------------------------------------------------
# Built-in Local Mock Server (API + SSE + Reference Responsive Single-Page UI)
# ---------------------------------------------------------------------------

_REFERENCE_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>yt-spotify-tool Local QA Harness</title>
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, sans-serif; padding: 16px; max-width: 960px; margin-inline: auto; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
    input[type="url"], input[type="text"] { flex: 1 1 220px; min-width: 0; padding: 10px; font-size: 16px; }
    button { padding: 10px 14px; font-size: 14px; cursor: pointer; }
    .progress-wrap { width: 100%; background: #e5e7eb; height: 14px; border-radius: 7px; overflow: hidden; margin: 8px 0; }
    .progress-bar { height: 100%; width: 0%; background: #16a34a; transition: width 0.1s linear; }
    table { width: 100%; border-collapse: collapse; table-layout: fixed; }
    th, td { border: 1px solid #d1d5db; padding: 6px; text-align: left; word-break: break-word; }
    #log-box { background: #111827; color: #f9fafb; padding: 8px; font-size: 12px; max-height: 120px; overflow-y: auto; }
  </style>
</head>
<body>
  <header class="row">
    <h1 style="margin:0;font-size:20px;">yt-spotify-tool</h1>
    <span id="auth-badge" data-testid="auth-status">Checking...</span>
    <a id="login-link" href="/login" data-testid="login-link">Spotify 登入</a>
  </header>

  <section class="row">
    <input id="url-input" data-testid="url-input" type="url" placeholder="貼上音樂網址..." />
    <button id="resolve-btn" data-testid="resolve-btn" type="button">解析</button>
  </section>

  <div id="platform-info" data-testid="platform-info"></div>
  <div id="actions-bar" data-testid="actions-bar" class="row"></div>

  <section id="job-panel" data-testid="job-panel" style="display:none;">
    <div class="row">
      <strong id="job-status" data-testid="job-status">running</strong>
      <span id="progress-meta" data-testid="progress-meta">0% | 命中 0 | ETA --</span>
      <button id="cancel-btn" data-testid="cancel-btn" type="button">取消</button>
      <a id="dl-txt" data-testid="download-txt" href="#" download>下載 TXT</a>
      <a id="dl-csv" data-testid="download-csv" href="#" download>下載 CSV</a>
    </div>
    <div class="progress-wrap"><div id="progress-bar" class="progress-bar"></div></div>
    <pre id="log-box" data-testid="log-box"></pre>
    <table data-testid="songs-table">
      <thead><tr><th>#</th><th>歌名</th><th>歌手</th><th>狀態</th></tr></thead>
      <tbody id="songs-body"></tbody>
    </table>
  </section>

  <script>
    let currentJobId = null;
    let currentES = null;

    async function refreshAuth() {
      const r = await fetch('/api/auth/status');
      const d = await r.json();
      document.getElementById('auth-badge').textContent = d.authenticated ? 'Spotify 已登入' : '未登入';
    }

    async function resolveUrl() {
      const url = document.getElementById('url-input').value.trim();
      const r = await fetch('/api/resolve', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({url})
      });
      const d = await r.json();
      const info = document.getElementById('platform-info');
      const bar = document.getElementById('actions-bar');
      bar.innerHTML = '';
      if (!d.platform) {
        info.textContent = '不支援的網址';
        return;
      }
      info.textContent = '平台: ' + d.platform;
      for (const act of d.actions) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = act;
        btn.dataset.action = act;
        btn.setAttribute('data-testid', 'action-' + act);
        btn.addEventListener('click', () => startJob(url, act));
        bar.appendChild(btn);
      }
    }

    async function startJob(url, action) {
      if (currentES) { currentES.close(); currentES = null; }
      document.getElementById('songs-body').innerHTML = '';
      document.getElementById('log-box').textContent = '';
      document.getElementById('job-panel').style.display = 'block';
      document.getElementById('job-status').textContent = 'running';

      const r = await fetch('/api/jobs', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({url, action, playlist_name: 'QA Mix', spotify: false})
      });
      const d = await r.json();
      currentJobId = d.job_id;
      document.getElementById('dl-txt').href = '/api/jobs/' + currentJobId + '/tracklist?format=txt';
      document.getElementById('dl-csv').href = '/api/jobs/' + currentJobId + '/tracklist?format=csv';

      const es = new EventSource('/api/jobs/' + currentJobId + '/events');
      currentES = es;
      let count = 0;
      es.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'progress') {
          document.getElementById('progress-bar').style.width = msg.pct + '%';
          const eta = msg.eta === null || msg.eta === undefined ? '--' : msg.eta + 's';
          document.getElementById('progress-meta').textContent =
            msg.pct + '% | 命中 ' + msg.hits + ' | ETA ' + eta;
        } else if (msg.type === 'song') {
          count += 1;
          const tr = document.createElement('tr');
          tr.innerHTML = '<td>' + count + '</td><td>' + msg.song + '</td><td>' + msg.artist + '</td><td>' + msg.status + '</td>';
          document.getElementById('songs-body').appendChild(tr);
        } else if (msg.type === 'log') {
          document.getElementById('log-box').textContent += msg.message + '\\n';
        } else if (msg.type === 'done') {
          document.getElementById('job-status').textContent = msg.status || 'completed';
          es.close();
        }
      };
      es.onerror = () => { es.close(); };
    }

    async function cancelJob() {
      if (!currentJobId) return;
      const r = await fetch('/api/jobs/' + currentJobId + '/cancel', {method: 'POST'});
      const d = await r.json();
      if (currentES) { currentES.close(); currentES = null; }
      document.getElementById('job-status').textContent = d.status || 'cancelled';
    }

    document.getElementById('resolve-btn').addEventListener('click', resolveUrl);
    document.getElementById('cancel-btn').addEventListener('click', cancelJob);
    refreshAuth();
  </script>
</body>
</html>
"""


class MockWebState:
    """In-memory mock job & OAuth state for local loopback server."""

    def __init__(self):
        self.lock = threading.Lock()
        self.authenticated = False
        self.counter = 0
        self.jobs: dict[str, dict] = {}

    def create_job(self, payload: dict) -> dict:
        with self.lock:
            self.counter += 1
            job_id = f"job-{self.counter}"
            slow = "slow" in (payload.get("url") or "")
            songs = [
                {
                    "song": "Afterhours Drive",
                    "artist": "Low Heat",
                    "pos": 12.0,
                    "status": "spotify" if payload.get("spotify") else "recognized",
                    "uri": "spotify:track:qa1" if payload.get("spotify") else None,
                },
                {
                    "song": "In The Sun",
                    "artist": "Low Heat",
                    "pos": 48.5,
                    "status": "not_found",
                    "uri": None,
                },
            ]
            job = {
                "job_id": job_id,
                "url": payload.get("url", ""),
                "action": payload.get("action", "shazam"),
                "playlist_name": payload.get("playlist_name"),
                "fine": bool(payload.get("fine", False)),
                "refresh": bool(payload.get("refresh", False)),
                "acrcloud": bool(payload.get("acrcloud", False)),
                "spotify": bool(payload.get("spotify", False)),
                "status": "running" if slow else "completed",
                "slow": slow,
                "cancelled": False,
                "songs": [] if slow else songs,
                "playlist_url": "https://open.spotify.com/playlist/qa_mock" if payload.get("spotify") else None,
            }
            self.jobs[job_id] = job
            return job

    def cancel_job(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            job["cancelled"] = True
            job["status"] = "cancelled"
            return job


def start_mock_server() -> tuple[ThreadingHTTPServer, MockWebState, str]:
    """Start an ephemeral loopback-only mock HTTP/SSE server."""
    state = MockWebState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return  # quiet during tests

        def _send_json(self, code: int, data: dict):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                body = _REFERENCE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/auth/status":
                self._send_json(200, {"authenticated": state.authenticated})
                return

            if path == "/login":
                self.send_response(302)
                self.send_header("Location", "/callback?code=qa-mock-code")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path == "/callback":
                if qs.get("code"):
                    state.authenticated = True
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    job = state.jobs.get(parts[2])
                    if not job:
                        self._send_json(404, {"detail": "job not found"})
                        return
                    self._send_json(200, {
                        "job_id": job["job_id"],
                        "status": job["status"],
                        "songs": job["songs"],
                        "playlist_url": job["playlist_url"],
                    })
                    return

                if len(parts) == 4 and parts[3] == "events":
                    job = state.jobs.get(parts[2])
                    if not job:
                        self._send_json(404, {"detail": "job not found"})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def emit(obj: dict):
                        frame = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()

                    try:
                        emit({"type": "log", "message": f"Starting {job['action']} job"})
                        if job["slow"]:
                            emit({"type": "progress", "pct": 15, "hits": 0, "eta": 120})
                            for _ in range(30):
                                if job["cancelled"]:
                                    emit({"type": "log", "message": "Job cancelled"})
                                    emit({"type": "done", "status": "cancelled"})
                                    return
                                time.sleep(0.05)
                            emit({"type": "done", "status": "completed"})
                            return

                        emit({"type": "progress", "pct": 50, "hits": 1, "eta": 12})
                        emit({"type": "song", **job["songs"][0]})
                        emit({"type": "progress", "pct": 100, "hits": 2, "eta": 0})
                        emit({"type": "song", **job["songs"][1]})
                        emit({"type": "log", "message": "Completed"})
                        emit({"type": "done", "status": "completed"})
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    return

                if len(parts) == 4 and parts[3] == "tracklist":
                    job = state.jobs.get(parts[2])
                    if not job:
                        self._send_json(404, {"detail": "job not found"})
                        return
                    fmt = (qs.get("format") or ["txt"])[0].lower()
                    if fmt == "csv":
                        buf = StringIO()
                        writer = csv.writer(buf)
                        writer.writerow(["song", "artist", "pos", "status", "uri"])
                        for s in job["songs"]:
                            writer.writerow([s["song"], s["artist"], s["pos"], s["status"], s["uri"] or ""])
                        body = buf.getvalue().encode("utf-8")
                        ctype = "text/csv; charset=utf-8"
                    else:
                        lines = [
                            f"{s['pos']}s  {s['song']} - {s['artist']} [{s['status']}]"
                            for s in job["songs"]
                        ]
                        body = ("\n".join(lines) + "\n").encode("utf-8")
                        ctype = "text/plain; charset=utf-8"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

            self._send_json(404, {"detail": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == "/api/resolve":
                body = self._read_json()
                self._send_json(200, resolve_contract(body.get("url", "")))
                return

            if path == "/api/jobs":
                body = self._read_json()
                job = state.create_job(body)
                self._send_json(200, {"job_id": job["job_id"]})
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    job = state.cancel_job(parts[2])
                    if not job:
                        self._send_json(404, {"detail": "job not found"})
                        return
                    self._send_json(200, {"status": job["status"]})
                    return

            self._send_json(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# Playwright Browser Detection & Acceptance Runner
# ---------------------------------------------------------------------------

def _detect_browser_executable(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for candidate in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _install_route_guards(context, *, mock_api: bool, blocked_urls: list[str]):
    """Abort every non-loopback request; optionally mock /api/* and /login /callback."""
    mock_state = MockWebState()

    def handle_route(route):
        req = route.request
        parsed = urlsplit(req.url)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            blocked_urls.append(req.url)
            route.abort("blockedbyclient")
            return

        if not mock_api:
            route.continue_()
            return

        path = parsed.path
        if path == "/api/auth/status":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"authenticated": mock_state.authenticated}),
            )
            return
        if path == "/api/resolve" and req.method == "POST":
            payload = json.loads(req.post_data or "{}")
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(resolve_contract(payload.get("url", ""))),
            )
            return
        if path == "/api/jobs" and req.method == "POST":
            payload = json.loads(req.post_data or "{}")
            job = mock_state.create_job(payload)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"job_id": job["job_id"]}),
            )
            return
        if path.startswith("/api/jobs/") and path.endswith("/events"):
            job_id = path.strip("/").split("/")[2]
            job = mock_state.jobs.get(job_id) or mock_state.create_job({"url": "", "action": "shazam"})
            events = [
                {"type": "log", "message": "Mock SSE connected"},
                {"type": "progress", "pct": 50, "hits": 1, "eta": 10},
                {"type": "song", "song": "Afterhours Drive", "artist": "Low Heat", "pos": 12.0, "status": "recognized", "uri": None},
                {"type": "progress", "pct": 100, "hits": 1, "eta": 0},
                {"type": "done", "status": "completed"},
            ]
            body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
            route.fulfill(status=200, content_type="text/event-stream; charset=utf-8", body=body)
            return
        if path.startswith("/api/jobs/") and path.endswith("/cancel") and req.method == "POST":
            job_id = path.strip("/").split("/")[2]
            mock_state.cancel_job(job_id)
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "cancelled"}))
            return
        if path.startswith("/api/jobs/") and path.endswith("/tracklist"):
            fmt = (parse_qs(parsed.query).get("format") or ["txt"])[0]
            if fmt == "csv":
                route.fulfill(
                    status=200,
                    content_type="text/csv; charset=utf-8",
                    body="song,artist,pos,status,uri\nAfterhours Drive,Low Heat,12.0,recognized,\n",
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="text/plain; charset=utf-8",
                    body="12.0s  Afterhours Drive - Low Heat [recognized]\n",
                )
            return
        if path == "/login":
            mock_state.authenticated = True
            route.fulfill(status=302, headers={"Location": "/"})
            return
        if path == "/callback":
            mock_state.authenticated = True
            route.fulfill(status=302, headers={"Location": "/"})
            return

        route.continue_()

    context.route("**/*", handle_route)


def _check_no_horizontal_overflow(page, viewport_name: str):
    metrics = page.evaluate(
        "() => ({scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth})"
    )
    if metrics["scrollWidth"] > metrics["innerWidth"] + 1:
        raise AssertionError(
            f"[{viewport_name}] Horizontal overflow detected: "
            f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
        )


def _run_viewport_suite(browser, base_url: str, viewport_name: str, vp_cfg: dict,
                        *, mock_api: bool, self_test: bool) -> dict:
    blocked_urls: list[str] = []
    page_errors: list[str] = []
    console_errors: list[str] = []

    context = browser.new_context(
        viewport={"width": vp_cfg["width"], "height": vp_cfg["height"]},
        is_mobile=vp_cfg["is_mobile"],
        has_touch=vp_cfg["has_touch"],
    )
    _install_route_guards(context, mock_api=mock_api, blocked_urls=blocked_urls)
    page = context.new_page()
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

    try:
        # 1. Load homepage & verify layout + no horizontal overflow
        resp = page.goto(base_url, wait_until="networkidle", timeout=15000)
        assert resp is not None and resp.status == 200, f"Unexpected HTTP status: {resp and resp.status}"
        _check_no_horizontal_overflow(page, viewport_name)

        url_input = page.locator('[data-testid="url-input"], input[type="url"], input[type="text"]').first
        url_input.wait_for(state="visible", timeout=5000)
        box = url_input.bounding_box()
        assert box is not None and box["width"] > 80 and box["x"] + box["width"] <= vp_cfg["width"] + 1, (
            f"[{viewport_name}] URL input clipped or invisible: {box}"
        )

        # 2. Verify auth status + resolve flow
        resolve_btn = page.locator('[data-testid="resolve-btn"], button:has-text("解析"), button:has-text("Resolve")').first
        resolve_btn.wait_for(state="visible", timeout=5000)

        # 2a. YouTube URL -> 4 actions
        url_input.fill("https://www.youtube.com/watch?v=qaDemo123")
        resolve_btn.click()
        if self_test:
            page.locator('[data-testid="action-shazam"]').wait_for(state="visible", timeout=5000)
            for act in YOUTUBE_ACTIONS:
                assert page.locator(f'[data-testid="action-{act}"]').is_visible(), f"Missing action {act}"

            # 2b. Spotify URL -> download only
            url_input.fill("https://open.spotify.com/playlist/qaExample")
            resolve_btn.click()
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"platform-info\"]').textContent.includes('spotify')",
                timeout=5000,
            )
            page.locator('[data-testid="action-download"]').wait_for(state="visible", timeout=5000)
            assert page.locator('[data-testid="action-shazam"]').count() == 0

            # 2c. Unsupported URL -> graceful message, 0 action buttons
            url_input.fill("https://unsupported.example/track")
            resolve_btn.click()
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"platform-info\"]').textContent.includes('不支援')",
                timeout=5000,
            )
            assert page.locator('[data-testid="actions-bar"] button').count() == 0

            # 3. Start Shazam job + verify SSE progress, song table, logs, and completion
            url_input.fill("https://www.youtube.com/watch?v=qaMixFast")
            resolve_btn.click()
            page.locator('[data-testid="action-shazam"]').wait_for(state="visible", timeout=5000)
            page.locator('[data-testid="action-shazam"]').click()
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"job-status\"]').textContent.trim() === 'completed'",
                timeout=8000,
            )
            assert "100%" in page.locator('[data-testid="progress-meta"]').inner_text()
            assert "Afterhours Drive" in page.locator('[data-testid="songs-table"]').inner_text()
            assert "In The Sun" in page.locator('[data-testid="songs-table"]').inner_text()
            assert "Completed" in page.locator('[data-testid="log-box"]').inner_text()
            _check_no_horizontal_overflow(page, f"{viewport_name}:results")

            # 4. Verify tracklist txt & csv endpoints through browser context
            txt_href = page.locator('[data-testid="download-txt"]').get_attribute("href")
            csv_href = page.locator('[data-testid="download-csv"]').get_attribute("href")
            txt_resp = context.request.get(base_url.rstrip("/") + txt_href)
            csv_resp = context.request.get(base_url.rstrip("/") + csv_href)
            assert txt_resp.status == 200 and "Afterhours Drive" in txt_resp.text()
            assert csv_resp.status == 200 and "song,artist" in csv_resp.text() and "Afterhours Drive" in csv_resp.text()

            # 5. Start slow job + click Cancel
            url_input.fill("https://www.youtube.com/watch?v=slowJobTest")
            with page.expect_response(lambda r: r.url.endswith("/api/resolve") and r.status == 200):
                resolve_btn.click()
            page.locator('[data-testid="action-shazam"]').click()
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"progress-meta\"]').textContent.includes('15%')",
                timeout=5000,
            )
            page.locator('[data-testid="cancel-btn"]').click()
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"job-status\"]').textContent.trim() === 'cancelled'",
                timeout=5000,
            )

            # 6. Verify OAuth /login -> /callback -> authenticated=true (all local)
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"auth-status\"]').textContent.includes('未登入')",
                timeout=5000,
            )
            page.locator('[data-testid="login-link"]').click()
            page.wait_for_load_state("networkidle")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"auth-status\"]').textContent.includes('已登入')",
                timeout=5000,
            )
        else:
            # Generic post-merge smoke assertions for real Web GUI
            page.wait_for_timeout(300)
            _check_no_horizontal_overflow(page, f"{viewport_name}:post-resolve")

        assert not blocked_urls, f"[{viewport_name}] Attempted external network requests: {blocked_urls}"
        assert not page_errors, f"[{viewport_name}] Unhandled JS page errors: {page_errors}"
        assert not console_errors, f"[{viewport_name}] Browser console errors: {console_errors}"
        return {
            "viewport": viewport_name,
            "width": vp_cfg["width"],
            "height": vp_cfg["height"],
            "status": "passed",
            "blocked_external_requests": 0,
        }
    finally:
        context.close()


def run_acceptance(*, base_url: str | None = None, self_test: bool = False,
                   mock_api: bool = True, executable_path: str | None = None) -> list[dict]:
    from playwright.sync_api import sync_playwright

    if not self_test and not base_url:
        raise ValueError("Specify --self-test or --base-url http://127.0.0.1:<port>")

    if base_url:
        parsed = urlsplit(base_url)
        if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"Refusing non-loopback target URL: {base_url}")

    server = None
    mock_state = None
    with qa_env.isolated_workspace():
        try:
            if self_test:
                server, mock_state, target_url = start_mock_server()
                effective_mock_api = False  # local mock server already serves mock API/SSE
            else:
                target_url = base_url
                effective_mock_api = mock_api

            exe = _detect_browser_executable(executable_path)
            launch_kwargs = {"headless": True}
            if exe:
                launch_kwargs["executable_path"] = exe

            results = []
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(**launch_kwargs)
                except Exception:
                    # Fallback to default Playwright Chromium if auto-detected path failed
                    if "executable_path" in launch_kwargs and not executable_path:
                        browser = pw.chromium.launch(headless=True)
                    else:
                        raise
                try:
                    for vp_name, vp_cfg in VIEWPORTS.items():
                        if mock_state is not None:
                            mock_state.authenticated = False
                        res = _run_viewport_suite(
                            browser,
                            target_url,
                            vp_name,
                            vp_cfg,
                            mock_api=effective_mock_api,
                            self_test=self_test,
                        )
                        results.append(res)
                finally:
                    browser.close()
            return results
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline Playwright mobile & desktop acceptance runner")
    parser.add_argument("--self-test", action="store_true", help="Run against built-in local mock API/SSE server")
    parser.add_argument("--base-url", help="Local loopback base URL of merged Web GUI (e.g. http://127.0.0.1:8888)")
    parser.add_argument("--mock-api", action="store_true", default=True, help="Intercept /api/* with mock routes (default: True)")
    parser.add_argument("--no-mock-api", dest="mock_api", action="store_false", help="Use local server's own mocked API")
    parser.add_argument("--executable-path", help="Optional path to local Chrome/Chromium binary")
    args = parser.parse_args(argv)

    if not args.self_test and not args.base_url:
        app_obj, reason = qa_env.discover_web_app()
        if app_obj is None:
            print(f"[SKIP] {reason}")
            print("Run with --self-test now, or pass --base-url http://127.0.0.1:8888 after merging web-gui.")
            return 0

    results = run_acceptance(
        base_url=args.base_url,
        self_test=args.self_test,
        mock_api=args.mock_api,
        executable_path=args.executable_path,
    )
    print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
