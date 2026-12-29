"""Security, Host/Origin restriction, Spotify OAuth, and log redaction tests.

All tests run in isolated temporary HOME/CWD with cleared credential env vars,
mocked OAuth exchanges, mocked clocks, and zero real network or token cache access.
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import spotipy
from fastapi.testclient import TestClient
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOauthError

from web.app import WebSettings, app as default_app, create_app
from web.auth import (
    OAUTH_BIND_COOKIE,
    NonInteractiveSpotifyOAuth,
    SpotifyAuthRequiredError,
)
from web.security import redact_log

BASE_URL = "http://127.0.0.1:8888"

SECRET_ENV_KEYS = (
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "SPOTIFY_TOKEN_CACHE",
    "ACRCLOUD_HOST",
    "ACRCLOUD_ACCESS_KEY",
    "ACRCLOUD_ACCESS_SECRET",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in SECRET_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SPOTIFY_TOKEN_CACHE", str(tmp_path / ".cache"))
    return tmp_path


class _MockSpotifyOAuth(NonInteractiveSpotifyOAuth):
    """Offline mock OAuth client that persists tokens into temp CacheFileHandler."""

    fail_exchange: bool = False
    issued_access_token = "BQMockServerSideAccessTokenValue_1234567890abcdef"
    issued_refresh_token = "AQMockServerSideRefreshTokenValue_1234567890abcdef"

    def get_authorize_url(self, state=None):
        st = state or self.state or ""
        return (
            "https://accounts.spotify.com/authorize"
            f"?client_id={self.client_id}&response_type=code&state={st}"
        )

    def get_access_token(self, code=None, as_dict=True, check_cache=True):
        if check_cache:
            cached = self.validate_token(self.cache_handler.get_cached_token())
            if cached is not None:
                return cached if as_dict else cached["access_token"]
        if not code:
            return self.get_auth_response()
        if self.fail_exchange:
            raise SpotifyOauthError("invalid_grant", "bad code")
        token_info = {
            "access_token": self.issued_access_token,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": self.issued_refresh_token,
            "scope": self.scope,
            "expires_at": 9999999999,
        }
        self.cache_handler.save_token_to_cache(token_info)
        return token_info if as_dict else token_info["access_token"]

    def refresh_access_token(self, refresh_token):
        raise SpotifyOauthError("invalid_grant", "mock refresh disabled")


def _make_settings(tmp_path: Path, **overrides) -> WebSettings:
    defaults = dict(
        spotify_client_id="test-client-id",
        spotify_client_secret="test-client-secret-value",
        spotify_redirect_uri="http://127.0.0.1:8888/callback",
        token_cache_path=tmp_path / ".cache",
        allow_config_fallback=False,
        oauth_factory=_MockSpotifyOAuth,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


def test_host_and_origin_restrictions(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app, base_url=BASE_URL) as client:
        # Allowed local Host and Origin
        assert client.get("/api/auth/status").status_code == 200
        assert (
            client.post(
                "/api/resolve",
                json={"url": "https://youtu.be/abc"},
                headers={"Origin": "http://127.0.0.1:8888"},
            ).status_code
            == 200
        )

        # Disallowed Hosts
        for bad_host in ("evil.com", "localhost:8888", "127.0.0.1:9999", "127.0.0.1.evil.com"):
            r = client.get("/api/auth/status", headers={"Host": bad_host})
            assert r.status_code == 403

        # Disallowed Origins (GET and POST)
        for bad_origin in ("https://evil.com", "http://localhost:8888", "https://127.0.0.1:8888", "null"):
            r_get = client.get("/api/auth/status", headers={"Origin": bad_origin})
            assert r_get.status_code == 403
            r_post = client.post(
                "/api/resolve",
                json={"url": "https://youtu.be/abc"},
                headers={"Origin": bad_origin},
            )
            assert r_post.status_code == 403

        # Disallowed Referer on state-changing POST
        r_ref = client.post(
            "/api/resolve",
            json={"url": "https://youtu.be/abc"},
            headers={"Referer": "https://evil.com/attack.html"},
        )
        assert r_ref.status_code == 403


def test_unauthenticated_status_and_cli_login_strictly_forbidden(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))

    # Direct check: NonInteractiveSpotifyOAuth forbids all interactive CLI/browser methods
    oauth = NonInteractiveSpotifyOAuth(
        client_id="test-id",
        client_secret="test-secret",
        redirect_uri="http://127.0.0.1:8888/callback",
        cache_handler=CacheFileHandler(cache_path=str(tmp_path / ".cache")),
    )
    assert oauth.open_browser is False
    with pytest.raises(SpotifyAuthRequiredError):
        oauth.get_auth_response()
    with pytest.raises(SpotifyAuthRequiredError):
        oauth._open_auth_url()

    with TestClient(app, base_url=BASE_URL) as client:
        st = client.get("/api/auth/status")
        assert st.status_code == 200
        data = st.json()
        assert data["authenticated"] is False
        assert data["configured"] is True
        assert data["acrcloud_configured"] is False

        # Requesting spotify=True without auth returns 401 instead of starting CLI login
        job_resp = client.post(
            "/api/jobs",
            json={"url": "https://youtu.be/noauth", "action": "shazam", "spotify": True},
        )
        assert job_resp.status_code == 401


def test_spotify_oauth_browser_bound_one_time_state_and_server_side_token(tmp_path: Path):
    received_sp = []

    async def fake_run_job(url, action, playlist_name, emit, sp=None, fine=False, refresh=False, acrcloud=False):
        received_sp.append(sp)
        return {"songs": [], "playlist_url": None, "status": "completed"}

    async def run():
        app = create_app(_make_settings(tmp_path, service_runner=fake_run_job))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL, follow_redirects=False
        ) as client:
            # Step 1: /login redirects to Spotify with random state and sets HttpOnly cookie
            login_resp = await client.get("/login")
            assert login_resp.status_code == 302
            location = login_resp.headers["location"]
            parsed = urlsplit(location)
            assert parsed.hostname == "accounts.spotify.com"
            state = parse_qs(parsed.query)["state"][0]
            assert len(state) >= 20

            set_cookie = login_resp.headers.get("set-cookie", "")
            assert OAUTH_BIND_COOKIE in set_cookie
            assert "httponly" in set_cookie.lower()
            assert "samesite=lax" in set_cookie.lower()
            # Token is never stored in cookie
            assert _MockSpotifyOAuth.issued_access_token not in set_cookie

            # Step 2: /callback with matching browser cookie succeeds
            cb_resp = await client.get(f"/callback?code=valid-auth-code&state={state}")
            assert cb_resp.status_code == 302
            assert cb_resp.headers["location"] == "/?auth=success"
            # Server-side token must never leak in response headers or body
            assert _MockSpotifyOAuth.issued_access_token not in cb_resp.text
            assert _MockSpotifyOAuth.issued_access_token not in str(cb_resp.headers)

            # Cache file stored server-side inside tmp_path with 0o600 permissions
            cache_file = tmp_path / ".cache"
            assert cache_file.exists()
            mode = stat.S_IMODE(cache_file.stat().st_mode)
            assert mode == 0o600
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            assert saved["access_token"] == _MockSpotifyOAuth.issued_access_token

            # Step 3: /api/auth/status is now authenticated
            status_resp = await client.get("/api/auth/status")
            assert status_resp.status_code == 200
            assert status_resp.json()["authenticated"] is True

            # Step 4: Shazam job with spotify=True passes authorized Spotipy client
            job_resp = await client.post(
                "/api/jobs",
                json={"url": "https://youtu.be/authed", "action": "shazam", "spotify": True},
            )
            assert job_resp.status_code == 200
            await asyncio.sleep(0.05)
            assert len(received_sp) == 1
            assert isinstance(received_sp[0], spotipy.Spotify)

            # Step 5: Replaying the exact same state fails (one-time use!)
            replay_resp = await client.get(f"/callback?code=valid-auth-code&state={state}")
            assert replay_resp.status_code == 400

            # Step 6: Logout clears server-side token
            logout_resp = await client.post("/api/auth/logout")
            assert logout_resp.status_code == 200
            assert logout_resp.json()["authenticated"] is False
            assert not cache_file.exists()
            assert (await client.get("/api/auth/status")).json()["authenticated"] is False

    asyncio.run(run())


def test_spotify_oauth_callback_rejects_missing_cookie_wrong_cookie_expired_and_errors(tmp_path: Path):
    now = [500.0]

    class _FailingOAuth(_MockSpotifyOAuth):
        fail_exchange = True

    app = create_app(
        _make_settings(
            tmp_path,
            oauth_clock=lambda: now[0],
            state_ttl_seconds=60.0,
        )
    )

    with TestClient(app, base_url=BASE_URL) as browser_a, TestClient(app, base_url=BASE_URL) as browser_b:
        # 1. Cross-browser CSRF: browser B has no cookie for browser A's state
        login_a = browser_a.get("/login", follow_redirects=False)
        state_a = parse_qs(urlsplit(login_a.headers["location"]).query)["state"][0]
        r_no_cookie = browser_b.get(f"/callback?code=abc&state={state_a}", follow_redirects=False)
        assert r_no_cookie.status_code == 400

        # 2. Tampered browser cookie
        login_tamper = browser_a.get("/login", follow_redirects=False)
        state_t = parse_qs(urlsplit(login_tamper.headers["location"]).query)["state"][0]
        browser_b.cookies.set(OAUTH_BIND_COOKIE, "wrong-cookie-value")
        r_wrong = browser_b.get(f"/callback?code=abc&state={state_t}", follow_redirects=False)
        assert r_wrong.status_code == 400

        # 3. Expired state (advance mocked clock beyond TTL)
        login_exp = browser_a.get("/login", follow_redirects=False)
        state_exp = parse_qs(urlsplit(login_exp.headers["location"]).query)["state"][0]
        now[0] += 120.0
        r_exp = browser_a.get(f"/callback?code=abc&state={state_exp}", follow_redirects=False)
        assert r_exp.status_code == 400

        # 4. Spotify returned error=access_denied
        login_deny = browser_a.get("/login", follow_redirects=False)
        state_deny = parse_qs(urlsplit(login_deny.headers["location"]).query)["state"][0]
        r_deny = browser_a.get(f"/callback?error=access_denied&state={state_deny}", follow_redirects=False)
        assert r_deny.status_code == 400
        assert "access_denied" in r_deny.text

    # 5. Token exchange error must return 400 and never leak client_secret
    app_fail = create_app(_make_settings(tmp_path, oauth_factory=_FailingOAuth))
    with TestClient(app_fail, base_url=BASE_URL) as client:
        login_r = client.get("/login", follow_redirects=False)
        st = parse_qs(urlsplit(login_r.headers["location"]).query)["state"][0]
        cb_r = client.get(f"/callback?code=bad&state={st}", follow_redirects=False)
        assert cb_r.status_code == 400
        assert "test-client-secret-value" not in cb_r.text


def test_log_redaction_strips_secrets_and_ansi():
    raw = (
        "\x1b[32mINFO\x1b[0m Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "https://user:pass123@api.example.com/v1?access_token=tok_abc&code=oauth_code_1 "
        '{"client_secret": "my_super_secret", "refresh_token": "AQ1234567890abcdefghijklmnopqrstuvwxyz1234"} '
        "extra_secret_xyz"
    )
    sanitized = redact_log(raw, extra_secrets=("extra_secret_xyz",))
    for leaked in (
        "\x1b[32m",
        "eyJhbGciOiJIUzI1NiJ9",
        "user:pass123",
        "tok_abc",
        "oauth_code_1",
        "my_super_secret",
        "AQ1234567890abcdefghijklmnopqrstuvwxyz1234",
        "extra_secret_xyz",
    ):
        assert leaked not in sanitized
    assert "[REDACTED]" in sanitized


def test_default_exported_app_respects_env_cache_and_security(tmp_path: Path):
    """Verify web.app:app works directly in isolated env and blocks evil Host/Origin."""
    with TestClient(default_app, base_url=BASE_URL) as client:
        st = client.get("/api/auth/status")
        assert st.status_code == 200
        assert st.json()["authenticated"] is False

        res = client.post("/api/resolve", json={"url": "https://youtu.be/dQw4w9WgXcQ"})
        assert res.status_code == 200
        assert res.json()["platform"] == "youtube"

        evil = client.get("/api/auth/status", headers={"Host": "evil.example"})
        assert evil.status_code == 403

