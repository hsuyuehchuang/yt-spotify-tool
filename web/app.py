"""FastAPI web application for yt-spotify-tool (web.app:app)."""

from __future__ import annotations

import asyncio
import html
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .auth import (
    OAUTH_BIND_COOKIE,
    SpotifyAuthError,
    SpotifyAuthManager,
    SpotifyConfigError,
    SpotifyStateError,
)
from .folders import FolderChoices, pick_folder
from .jobs import JobManager, SERVICE_ACTIONS, ServiceRunner, SubprocessFactory
from .security import (
    LocalSecurityMiddleware,
    ValidationError,
    resolve_platform_and_actions,
    validate_action,
    validate_playlist_name,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass
class WebSettings:
    host: str = "127.0.0.1"
    port: int = 8888
    allowed_hosts: set[str] | None = None
    allowed_origins: set[str] | None = None
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    spotify_redirect_uri: str | None = None
    spotify_scope: str | None = None
    token_cache_path: Path | str | None = None
    allow_config_fallback: bool = True
    state_ttl_seconds: float = 600.0
    max_jobs: int = 100
    job_ttl_seconds: float = 3600.0
    heartbeat_interval: float = 15.0
    clock: Callable[[], float] | None = None
    oauth_clock: Callable[[], float] | None = None
    oauth_factory: Callable[..., Any] | None = None
    service_runner: ServiceRunner | None = None
    subprocess_exec: SubprocessFactory | None = None


class ResolveRequest(BaseModel):
    url: str


class CreateJobRequest(BaseModel):
    url: str
    action: str
    playlist_name: str | None = None
    fine: bool = False
    refresh: bool = False
    acrcloud: bool = False
    spotify: bool | None = None
    folder_id: str | None = None


def _render_oauth_error_html(title: str, message: str) -> str:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    return (
        "<!doctype html>"
        '<html lang="zh-Hant"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{safe_title} - YT Music Tools</title>"
        '<link rel="stylesheet" href="/static/styles.css">'
        "</head><body class=\"auth-error-body\">"
        '<main class="auth-error-card">'
        f"<h1>{safe_title}</h1>"
        f"<p>{safe_msg}</p>"
        '<a class="btn btn-primary" href="/">返回首頁</a>'
        "</main></body></html>"
    )


def _parse_last_event_id(header_val: str | None, query_val: str | None) -> int | None:
    raw = query_val if query_val is not None else header_val
    if raw is None or not str(raw).strip():
        return None
    try:
        parsed = int(str(raw).strip())
    except ValueError:
        return None
    return max(0, parsed)


def create_app(settings: WebSettings | None = None) -> FastAPI:
    cfg = settings or WebSettings()

    allowed_hosts = cfg.allowed_hosts or {f"{cfg.host}:{cfg.port}", cfg.host}
    allowed_origins = cfg.allowed_origins or {f"http://{cfg.host}:{cfg.port}"}

    auth_manager = SpotifyAuthManager(
        client_id=cfg.spotify_client_id,
        client_secret=cfg.spotify_client_secret,
        redirect_uri=cfg.spotify_redirect_uri,
        scope=cfg.spotify_scope,
        token_cache_path=cfg.token_cache_path,
        state_ttl_seconds=cfg.state_ttl_seconds,
        clock=cfg.oauth_clock or cfg.clock,
        oauth_factory=cfg.oauth_factory,
        allow_config_fallback=cfg.allow_config_fallback,
    )
    job_manager = JobManager(
        auth_manager=auth_manager,
        max_jobs=cfg.max_jobs,
        job_ttl_seconds=cfg.job_ttl_seconds,
        heartbeat_interval=cfg.heartbeat_interval,
        clock=cfg.clock,
        service_runner=cfg.service_runner,
        subprocess_exec=cfg.subprocess_exec,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await job_manager.shutdown()

    application = FastAPI(
        title="YT Music Tools Web GUI",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.auth_manager = auth_manager
    application.state.job_manager = job_manager

    application.add_middleware(
        LocalSecurityMiddleware,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

    if STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/", response_class=FileResponse)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    folders = FolderChoices()
    picker_lock = asyncio.Lock()

    @application.post("/api/folders/pick")
    async def select_folder(request: Request):
        if request.headers.get("x-yt-folder") != "pick":
            raise HTTPException(403, "請從本機網頁選擇資料夾。")
        if picker_lock.locked():
            raise HTTPException(409, "已有選擇視窗開啟。")
        async with picker_lock:
            path = await asyncio.to_thread(pick_folder)
            return folders.register(path) if path else None

    @application.post("/api/resolve")
    async def resolve_url(body: ResolveRequest) -> dict[str, Any]:
        try:
            url, platform, actions = resolve_platform_and_actions(body.url)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "url": url,
            "platform": platform,
            "actions": actions,
        }

    @application.get("/api/auth/status")
    async def auth_status() -> dict[str, Any]:
        return {
            "authenticated": await asyncio.to_thread(auth_manager.is_authenticated),
            "configured": auth_manager.is_configured(),
            "acrcloud_configured": auth_manager.is_acrcloud_configured(),
        }

    @application.post("/api/auth/logout")
    async def auth_logout() -> dict[str, Any]:
        auth_manager.logout()
        return {"authenticated": False}

    @application.get("/login")
    async def spotify_login() -> Response:
        try:
            auth_url, bind_token = auth_manager.start_login()
        except SpotifyConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        resp = RedirectResponse(url=auth_url, status_code=302)
        resp.set_cookie(
            key=OAUTH_BIND_COOKIE,
            value=bind_token,
            max_age=int(cfg.state_ttl_seconds),
            path="/",
            httponly=True,
            samesite="lax",
        )
        return resp

    @application.get("/callback")
    async def spotify_callback(
        request: Request,
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> Response:
        bind_token = request.cookies.get(OAUTH_BIND_COOKIE)
        try:
            await asyncio.to_thread(
                auth_manager.complete_callback,
                code=code,
                state=state,
                error=error,
                bind_token=bind_token,
            )
        except SpotifyStateError as exc:
            resp = HTMLResponse(
                content=_render_oauth_error_html("Spotify 授權驗證失敗", str(exc)),
                status_code=400,
            )
            resp.delete_cookie(key=OAUTH_BIND_COOKIE, path="/")
            return resp
        except SpotifyConfigError as exc:
            resp = HTMLResponse(
                content=_render_oauth_error_html("Spotify 尚未設定", str(exc)),
                status_code=503,
            )
            resp.delete_cookie(key=OAUTH_BIND_COOKIE, path="/")
            return resp
        except SpotifyAuthError as exc:
            resp = HTMLResponse(
                content=_render_oauth_error_html("Spotify 登入失敗", str(exc)),
                status_code=400,
            )
            resp.delete_cookie(key=OAUTH_BIND_COOKIE, path="/")
            return resp

        resp = RedirectResponse(url="/?auth=success", status_code=302)
        resp.delete_cookie(key=OAUTH_BIND_COOKIE, path="/")
        return resp

    @application.get("/api/jobs")
    async def list_jobs() -> dict[str, Any]:
        return {"jobs": job_manager.list_jobs()}

    @application.post("/api/jobs")
    async def create_job(body: CreateJobRequest) -> dict[str, Any]:
        try:
            url, platform, _ = resolve_platform_and_actions(body.url)
            action = validate_action(platform, body.action)
            playlist_name = validate_playlist_name(body.playlist_name)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        assert platform is not None

        sp_client = None
        use_spotify = False
        if action in SERVICE_ACTIONS:
            if body.spotify is True:
                sp_client = await asyncio.to_thread(auth_manager.get_spotify_client)
                if sp_client is None:
                    raise HTTPException(
                        status_code=401,
                        detail="尚未登入 Spotify，請先點擊「登入 Spotify」完成授權，或關閉寫入 Spotify 選項。",
                    )
                use_spotify = True
            elif body.spotify is False:
                sp_client = None
                use_spotify = False
            else:
                # Default: attach authorized client if available; otherwise recognize-only (never CLI login)
                sp_client = await asyncio.to_thread(auth_manager.get_spotify_client)
                use_spotify = sp_client is not None

        output_dir = None
        if body.folder_id is not None:
            if action in SERVICE_ACTIONS:
                raise HTTPException(400, "只有下載工作可以指定資料夾。")
            output_dir = folders.lookup(body.folder_id)
        job = await job_manager.create_job(
            output_dir=output_dir,
            url=url,
            platform=platform,
            action=action,
            playlist_name=playlist_name,
            fine=body.fine if action == "shazam" else False,
            refresh=body.refresh if action == "shazam" else False,
            acrcloud=body.acrcloud if action == "shazam" else False,
            spotify=use_spotify,
            sp=sp_client,
        )
        return {
            "job_id": job.job_id,
            "status": job.status,
            "platform": job.platform,
            "action": job.action,
        }

    @application.get("/api/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        job = job_manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到指定的工作")
        return job.to_dict()

    @application.get("/api/jobs/{job_id}/events")
    async def job_events(
        job_id: str,
        request: Request,
        last_event_id: str | None = Query(default=None),
    ) -> StreamingResponse:
        job = job_manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到指定的工作")
        parsed_last_id = _parse_last_event_id(request.headers.get("last-event-id"), last_event_id)
        return StreamingResponse(
            job_manager.subscribe(
                job,
                last_event_id=parsed_last_id,
                is_disconnected=request.is_disconnected,
            ),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @application.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        job = await job_manager.cancel_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到指定的工作")
        return {
            "job_id": job.job_id,
            "status": job.status,
            "cancelled": job.status == "cancelled",
        }

    @application.get("/api/jobs/{job_id}/tracklist")
    async def export_tracklist(
        job_id: str,
        format: str = Query(default="txt"),
    ) -> PlainTextResponse:
        job = job_manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到指定的工作")

        fmt = format.strip().lower()
        safe_id = "".join(ch for ch in job.job_id if ch.isalnum() or ch in {"-", "_"}) or "job"
        if fmt == "txt":
            content = job_manager.format_tracklist_txt(job)
            return PlainTextResponse(
                content=content,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="tracklist_{safe_id}.txt"',
                },
            )
        if fmt == "csv":
            content = job_manager.format_tracklist_csv(job)
            return PlainTextResponse(
                content=content,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="tracklist_{safe_id}.csv"',
                },
            )
        raise HTTPException(status_code=400, detail="format 僅支援 txt 或 csv")

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("web.app:app", host="127.0.0.1", port=8888, reload=False)
