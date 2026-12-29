"""Non-interactive server-side Spotify OAuth management for the Web GUI."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError

OAUTH_BIND_COOKIE = "spotify_oauth_bind"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
DEFAULT_SCOPE = "playlist-modify-public playlist-modify-private playlist-read-private"


class SpotifyAuthError(Exception):
    """Base error for web Spotify OAuth failures."""


class SpotifyAuthRequiredError(SpotifyAuthError):
    """Raised when an operation requires Spotify OAuth instead of interactive CLI login."""


class SpotifyStateError(SpotifyAuthError):
    """Raised when OAuth state or browser binding verification fails."""


class SpotifyConfigError(SpotifyAuthError):
    """Raised when Spotify client credentials are missing."""


class NonInteractiveSpotifyOAuth(SpotifyOAuth):
    """SpotifyOAuth subclass that strictly forbids interactive CLI login or browser opening."""

    def __init__(self, *args, **kwargs):
        kwargs["open_browser"] = False
        super().__init__(*args, **kwargs)

    def _forbid_interactive(self, *args, **kwargs):
        raise SpotifyAuthRequiredError("網頁模式禁止自動 CLI 登入，請改由瀏覽器點擊 /login 授權")

    get_auth_response = _forbid_interactive
    _get_auth_response_interactive = _forbid_interactive
    _get_auth_response_local_server = _forbid_interactive
    _open_auth_url = _forbid_interactive
    _get_user_input = _forbid_interactive


@dataclass
class _PendingState:
    bind_hash: str
    expires_at: float


class OAuthStateStore:
    """In-memory single-use OAuth state store bound to a browser cookie."""

    def __init__(
        self,
        ttl_seconds: float = 600.0,
        max_entries: int = 128,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock or time.monotonic
        self._states: dict[str, _PendingState] = {}

    @staticmethod
    def _hash_bind(bind_token: str) -> str:
        return hashlib.sha256(bind_token.encode("utf-8")).hexdigest()

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._states.items() if v.expires_at <= now]
        for key in expired:
            self._states.pop(key, None)
        while len(self._states) >= self._max_entries:
            oldest = next(iter(self._states))
            self._states.pop(oldest, None)

    def issue(self) -> tuple[str, str]:
        """Issue a new (state, browser_bind_token) pair."""
        now = self._clock()
        self._prune(now)
        state = secrets.token_urlsafe(32)
        bind_token = secrets.token_urlsafe(32)
        self._states[state] = _PendingState(
            bind_hash=self._hash_bind(bind_token),
            expires_at=now + self._ttl_seconds,
        )
        return state, bind_token

    def consume(self, state: str | None, bind_token: str | None) -> None:
        """Validate and consume a one-time state bound to the browser cookie."""
        if not state or not isinstance(state, str):
            raise SpotifyStateError("缺少 OAuth state 參數")
        now = self._clock()
        entry = self._states.pop(state, None)
        self._prune(now)
        if entry is None:
            raise SpotifyStateError("OAuth state 無效或已使用")
        if entry.expires_at <= now:
            raise SpotifyStateError("OAuth state 已過期，請重新登入")
        if not bind_token or not isinstance(bind_token, str):
            raise SpotifyStateError("缺少瀏覽器驗證 Cookie，請從本機瀏覽器重新發起登入")
        expected = entry.bind_hash
        actual = self._hash_bind(bind_token)
        if not hmac.compare_digest(expected, actual):
            raise SpotifyStateError("OAuth state 與瀏覽器不符，已拒絕授權")

    def invalidate(self, state: str | None) -> None:
        if state:
            self._states.pop(state, None)

    def clear(self) -> None:
        self._states.clear()


class SpotifyAuthManager:
    """Manages server-side Spotify OAuth flow and non-interactive token validation."""

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uri: str | None = None,
        scope: str | None = None,
        token_cache_path: Path | str | None = None,
        state_ttl_seconds: float = 600.0,
        clock: Callable[[], float] | None = None,
        oauth_factory: Callable[..., NonInteractiveSpotifyOAuth] | None = None,
        allow_config_fallback: bool = True,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._scope = scope
        self._explicit_cache_path = Path(token_cache_path).expanduser().resolve() if token_cache_path else None
        self._allow_config_fallback = allow_config_fallback
        self._oauth_factory = oauth_factory or NonInteractiveSpotifyOAuth
        self.state_store = OAuthStateStore(ttl_seconds=state_ttl_seconds, clock=clock)

    @property
    def cache_path(self) -> Path:
        """Absolute path to the server-side Spotify token cache file."""
        env_path = os.environ.get("SPOTIFY_TOKEN_CACHE")
        if env_path:
            return Path(env_path).expanduser().resolve()
        if self._explicit_cache_path is not None:
            return self._explicit_cache_path
        return (Path.cwd() / ".cache").resolve()

    def _resolve_setting(self, explicit: str | None, env_name: str, config_attr: str, default: str = "") -> str:
        if explicit is not None:
            return explicit
        if env_name in os.environ:
            return os.environ[env_name]
        if self._allow_config_fallback:
            try:
                import config as project_config

                val = getattr(project_config, config_attr, default)
                return str(val) if val is not None else default
            except Exception:
                return default
        return default

    def _credentials(self) -> tuple[str, str, str, str]:
        client_id = self._resolve_setting(self._client_id, "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_ID", "")
        client_secret = self._resolve_setting(
            self._client_secret, "SPOTIFY_CLIENT_SECRET", "SPOTIFY_CLIENT_SECRET", ""
        )
        redirect_uri = self._resolve_setting(
            self._redirect_uri, "SPOTIFY_REDIRECT_URI", "SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT_URI
        )
        scope = self._resolve_setting(self._scope, "SPOTIFY_SCOPE_WRITE", "SPOTIFY_SCOPE_WRITE", DEFAULT_SCOPE)
        return client_id, client_secret, redirect_uri, scope

    def is_configured(self) -> bool:
        client_id, client_secret, redirect_uri, _ = self._credentials()
        return bool(client_id and client_secret and redirect_uri)

    def is_acrcloud_configured(self) -> bool:
        return bool(
            os.environ.get("ACRCLOUD_HOST")
            and os.environ.get("ACRCLOUD_ACCESS_KEY")
            and os.environ.get("ACRCLOUD_ACCESS_SECRET")
        )

    def known_secrets(self) -> tuple[str, ...]:
        """Return currently configured secret values for log redaction (never expose externally)."""
        values = []
        if self._client_secret:
            values.append(self._client_secret)
        for key in (
            "SPOTIFY_CLIENT_SECRET",
            "ACRCLOUD_ACCESS_KEY",
            "ACRCLOUD_ACCESS_SECRET",
        ):
            val = os.environ.get(key)
            if val:
                values.append(val)
        return tuple(values)

    def _build_oauth(self, state: str | None = None) -> NonInteractiveSpotifyOAuth:
        client_id, client_secret, redirect_uri, scope = self._credentials()
        if not (client_id and client_secret and redirect_uri):
            raise SpotifyConfigError("尚未設定 Spotify OAuth 用戶端金鑰")
        cache_path = self.cache_path
        cache_handler = CacheFileHandler(cache_path=str(cache_path))
        return self._oauth_factory(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scope=scope,
            state=state,
            open_browser=False,
            cache_handler=cache_handler,
        )

    def _secure_cache_permissions(self) -> None:
        cache_path = self.cache_path
        if cache_path.exists():
            try:
                os.chmod(cache_path, 0o600)
            except OSError:
                pass

    def get_valid_token(self) -> dict | None:
        """Return a valid (refreshed if needed) server-side token dict, or None. Never triggers CLI login."""
        cache_path = self.cache_path
        if not cache_path.exists():
            return None
        if not self.is_configured():
            return None
        try:
            oauth = self._build_oauth()
            cached = oauth.cache_handler.get_cached_token()
            if not cached:
                return None
            validated = oauth.validate_token(cached)
            if validated:
                self._secure_cache_permissions()
            return validated
        except (SpotifyOauthError, SpotifyAuthError, KeyError, ValueError, OSError):
            return None
        except Exception:
            return None

    def is_authenticated(self) -> bool:
        return self.get_valid_token() is not None

    def get_spotify_client(self) -> spotipy.Spotify | None:
        """Return an authorized non-interactive Spotipy client if token is valid, else None."""
        token = self.get_valid_token()
        if not token:
            return None
        oauth = self._build_oauth()
        return spotipy.Spotify(auth_manager=oauth)

    def start_login(self) -> tuple[str, str]:
        """Generate one-time state + browser binding token and return (authorize_url, bind_token)."""
        state, bind_token = self.state_store.issue()
        try:
            oauth = self._build_oauth(state=state)
            auth_url = oauth.get_authorize_url(state=state)
        except Exception:
            self.state_store.invalidate(state)
            raise
        return auth_url, bind_token

    def complete_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None,
        bind_token: str | None,
    ) -> None:
        """Verify state + browser cookie and exchange authorization code for server-side token."""
        # Always verify and consume one-time state + browser cookie first
        self.state_store.consume(state, bind_token)

        if error:
            raise SpotifyAuthError(f"Spotify 授權未完成：{error}")
        if not code or not code.strip():
            raise SpotifyAuthError("缺少 Spotify 授權碼 (code)")

        oauth = self._build_oauth(state=state)
        cache_path = self.cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            token = oauth.get_access_token(code=code.strip(), as_dict=False, check_cache=False)
        except SpotifyOauthError as exc:
            raise SpotifyAuthError("Spotify 授權碼交換失敗，請重新登入") from exc
        except Exception as exc:
            raise SpotifyAuthError("無法連線至 Spotify 授權伺服器") from exc

        if not token:
            raise SpotifyAuthError("未能取得有效的 Spotify Token")
        self._secure_cache_permissions()

    def logout(self) -> bool:
        """Remove server-side token cache file if present."""
        cache_path = self.cache_path
        removed = False
        if cache_path.exists():
            try:
                cache_path.unlink()
                removed = True
            except OSError:
                pass
        self.state_store.clear()
        return removed
