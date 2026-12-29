"""Security utilities: Host/Origin checks, URL/action validation, XSS & log redaction."""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import music

# Allowed actions per platform (interface contract)
PLATFORM_ACTIONS: dict[str, list[str]] = {
    "youtube": ["download", "scrape_download", "cards", "shazam"],
    "spotify": ["download"],
    "bandcamp": ["download"],
    "soundcloud": ["download"],
    "instagram": ["download"],
}

ALL_ACTIONS: frozenset[str] = frozenset(
    action for actions in PLATFORM_ACTIONS.values() for action in actions
)

_PLATFORM_HOST_SUFFIXES: dict[str, tuple[str, ...]] = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "spotify": ("spotify.com", "spotify.link", "spoti.fi"),
    "bandcamp": ("bandcamp.com",),
    "soundcloud": ("soundcloud.com", "snd.sc"),
    "instagram": ("instagram.com", "instagr.am"),
}

_SAFE_SPOTIFY_HOSTS = frozenset({"open.spotify.com", "play.spotify.com"})
_SPOTIFY_URI_RE = re.compile(r"^spotify:(track|album|playlist|artist):([A-Za-z0-9]{1,64})$")
_CONTROL_OR_WS_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Patterns for redacting sensitive tokens / credentials in logs
_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization header / Bearer / Basic tokens
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 [REDACTED]"),
    # URL embedded user:pass@host
    (re.compile(r"(https?://)([^/\s:@]+:[^/\s@]+)(@)"), r"\1[REDACTED]\3"),
    # Query parameters containing secrets or OAuth codes/tokens
    (
        re.compile(
            r"(?i)([?&](?:access_token|refresh_token|client_secret|client_id|code|token|secret|api_key|apikey|password|auth)=)([^&#\s]+)"
        ),
        r"\1[REDACTED]",
    ),
    # JSON or key=value / key: value credential fields
    (
        re.compile(
            r"""(?i)(["']?(?:access_token|refresh_token|client_secret|acrcloud_access_secret|acrcloud_access_key|spotify_client_secret|authorization|cookie|set-cookie|api_key|secret_key|password|token)["']?\s*[:=]\s*["']?)([^\s"',;}\]]+)"""
        ),
        r"\1[REDACTED]",
    ),
    # Spotify access/refresh token prefixes (BQ..., AQ...)
    (re.compile(r"\b(?:BQ|AQ)[A-Za-z0-9_\-]{30,}\b"), "[REDACTED_TOKEN]"),
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

MAX_URL_LENGTH = 2048
MAX_PLAYLIST_NAME_LENGTH = 200


class ValidationError(ValueError):
    """Raised when user-supplied URL, action, or parameters fail validation."""


def _host_matches_suffixes(hostname: str, suffixes: tuple[str, ...]) -> bool:
    host = hostname.lower().rstrip(".")
    for suffix in suffixes:
        if host == suffix or host.endswith(f".{suffix}"):
            return True
    return False


def validate_url(raw_url: str) -> str:
    """Validate an incoming media URL strictly (http/https only, no injection/control chars)."""
    if not isinstance(raw_url, str):
        raise ValidationError("網址格式無效")
    url = raw_url.strip()
    if not url:
        raise ValidationError("請輸入網址")
    if len(url) > MAX_URL_LENGTH:
        raise ValidationError("網址長度超過上限")
    if url.startswith("-"):
        raise ValidationError("網址格式無效")
    if _CONTROL_OR_WS_RE.search(url):
        raise ValidationError("網址不可包含空白或控制字元")

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValidationError("無法解析網址") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValidationError("僅支援 http 或 https 網址")
    if not parsed.hostname:
        raise ValidationError("網址缺少有效主機名稱")
    if parsed.username or parsed.password:
        raise ValidationError("網址不可包含帳密資訊")

    return url


def resolve_platform_and_actions(raw_url: str) -> tuple[str, str | None, list[str]]:
    """Validate URL, detect platform via music.detect_platform, and return allowed actions."""
    url = validate_url(raw_url)
    detected = music.detect_platform(url)
    if detected is None:
        return url, None, []

    platform = str(detected).strip().lower()
    if platform not in PLATFORM_ACTIONS:
        return url, None, []

    # Guard against substring spoofing (e.g., https://evil.com/?q=youtube.com)
    hostname = urlsplit(url).hostname or ""
    suffixes = _PLATFORM_HOST_SUFFIXES.get(platform)
    if suffixes and not _host_matches_suffixes(hostname, suffixes):
        return url, None, []

    if platform == "spotify" and not re.search(r"/playlist/[A-Za-z0-9]+/?$", urlsplit(url).path):
        raise ValidationError("請貼上 Spotify 播放清單網址，目前不支援單曲或專輯網址。")
    return url, platform, list(PLATFORM_ACTIONS[platform])


def validate_action(platform: str | None, action: str) -> str:
    """Ensure the requested action is valid and allowed for the detected platform."""
    if not platform or platform not in PLATFORM_ACTIONS:
        raise ValidationError("不支援此網址所屬平台（僅支援 YouTube / Spotify / Bandcamp / SoundCloud / Instagram）")
    if not isinstance(action, str):
        raise ValidationError("無效的動作參數")
    clean_action = action.strip().lower()
    allowed = PLATFORM_ACTIONS[platform]
    if clean_action not in allowed:
        raise ValidationError(f"平台 {platform} 不支援動作 {clean_action}")
    return clean_action


def validate_playlist_name(name: str | None) -> str | None:
    """Validate optional Spotify playlist name."""
    if name is None:
        return None
    if not isinstance(name, str):
        raise ValidationError("播放清單名稱必須為文字")
    cleaned = name.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PLAYLIST_NAME_LENGTH:
        raise ValidationError(f"播放清單名稱不可超過 {MAX_PLAYLIST_NAME_LENGTH} 字元")
    if _CONTROL_CHARS_RE.search(cleaned):
        raise ValidationError("播放清單名稱不可包含控制字元")
    return cleaned


def sanitize_spotify_url(raw_url: str | None) -> str | None:
    """Allow only safe HTTPS Spotify links; reject javascript:/data:/arbitrary URLs."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url or len(url) > MAX_URL_LENGTH or _CONTROL_OR_WS_RE.search(url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (parsed.scheme or "").lower() != "https":
        return None
    host = (parsed.hostname or "").lower()
    if host not in _SAFE_SPOTIFY_HOSTS:
        return None
    if parsed.username or parsed.password:
        return None
    return url


def sanitize_spotify_uri(raw_uri: str | None) -> tuple[str | None, str | None]:
    """Validate a Spotify URI or URL and return (safe_uri, safe_https_url)."""
    if not raw_uri or not isinstance(raw_uri, str):
        return None, None
    value = raw_uri.strip()
    match = _SPOTIFY_URI_RE.match(value)
    if match:
        kind, item_id = match.groups()
        return value, f"https://open.spotify.com/{kind}/{item_id}"
    safe_url = sanitize_spotify_url(value)
    if safe_url:
        return safe_url, safe_url
    return None, None


def strip_ansi(text: str) -> str:
    """Remove terminal ANSI escape sequences."""
    return _ANSI_ESCAPE_RE.sub("", text)


def redact_log(message: str, extra_secrets: Iterable[str] = ()) -> str:
    """Strip ANSI codes and redact sensitive tokens/credentials from log text."""
    text = strip_ansi(str(message))
    # Replace control chars except tab
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    for pattern, replacement in _REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def sanitize_csv_cell(value: object) -> str:
    """Prevent CSV formula injection in spreadsheet applications."""
    text = "" if value is None else str(value)
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _extract_origin(url: str) -> str | None:
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{scheme}://{parsed.netloc.lower()}"


class LocalSecurityMiddleware(BaseHTTPMiddleware):
    """Restrict access strictly to local 127.0.0.1:8888 Host/Origin and add security headers."""

    def __init__(
        self,
        app,
        allowed_hosts: set[str] | None = None,
        allowed_origins: set[str] | None = None,
    ) -> None:
        super().__init__(app)
        self.allowed_hosts = {h.lower() for h in (allowed_hosts or {"127.0.0.1:8888", "127.0.0.1"})}
        self.allowed_origins = {o.lower() for o in (allowed_origins or {"http://127.0.0.1:8888"})}

    def _is_testclient(self, request: Request) -> bool:
        return bool(request.client and request.client.host == "testclient")

    def _host_allowed(self, host: str, is_testclient: bool) -> bool:
        clean = host.strip().lower()
        if clean in self.allowed_hosts:
            return True
        if is_testclient and clean == "testserver":
            return True
        return False

    def _origin_allowed(self, origin: str, is_testclient: bool) -> bool:
        clean = origin.strip().lower()
        if clean in self.allowed_origins:
            return True
        if is_testclient and clean == "http://testserver":
            return True
        return False

    async def dispatch(self, request: Request, call_next) -> Response:
        is_testclient = self._is_testclient(request)

        host = request.headers.get("host", "")
        if not host or not self._host_allowed(host, is_testclient):
            return self._apply_headers(
                JSONResponse({"detail": "不允許的 Host 標頭"}, status_code=403),
                is_html=False,
            )

        origin = request.headers.get("origin")
        if origin is not None:
            if not self._origin_allowed(origin, is_testclient):
                return self._apply_headers(
                    JSONResponse({"detail": "不允許的 Origin 來源"}, status_code=403),
                    is_html=False,
                )

        # For state-changing requests without Origin, also check Referer if present
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            referer = request.headers.get("referer")
            if referer is not None:
                ref_origin = _extract_origin(referer)
                if not ref_origin or not self._origin_allowed(ref_origin, is_testclient):
                    return self._apply_headers(
                        JSONResponse({"detail": "不允許的 Referer 來源"}, status_code=403),
                        is_html=False,
                    )

        response = await call_next(request)
        content_type = response.headers.get("content-type", "")
        is_html = "text/html" in content_type.lower()
        return self._apply_headers(response, is_html=is_html)

    @staticmethod
    def _apply_headers(response: Response, *, is_html: bool) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if is_html:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'",
            )
        return response
