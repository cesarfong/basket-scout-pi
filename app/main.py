"""FastAPI web server + HTML5 MP4 video streaming + mounted MCP endpoint."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import secrets
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from mcp.server.transport_security import TransportSecuritySettings

from app.config import Settings
from app.jobs import JobBusyError, JobManager
from app.mcp_server import create_mcp_server
from app.models import AnalyzeGameRequest
from app.templates import render_game_dashboard, render_home_page


def _mcp_transport_security(public_base_url: str) -> TransportSecuritySettings:
    """Accept MCP requests addressed to localhost or to the host in PUBLIC_BASE_URL."""
    public = urlsplit(public_base_url)
    hosts = ["127.0.0.1", "localhost", "[::1]"]
    origins = ["http://127.0.0.1", "http://localhost", "http://[::1]"]
    if public.hostname and public.hostname not in ("127.0.0.1", "localhost", "::1"):
        hosts.append(public.hostname)
        origins.append(f"{public.scheme}://{public.hostname}")
    return TransportSecuritySettings(
        allowed_hosts=[h for host in hosts for h in (host, f"{host}:*")],
        allowed_origins=[o for origin in origins for o in (origin, f"{origin}:*")],
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application with mounted MCP server."""
    cfg = settings or Settings.from_env()
    manager = JobManager(cfg)
    mcp = create_mcp_server(manager)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=_mcp_transport_security(cfg.public_base_url),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp.session_manager.run():
            yield

    app = FastAPI(
        title="Basket Scout Pi",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.job_manager = manager
    app.state.mcp = mcp
    base_path = urlsplit(cfg.public_base_url).path.rstrip("/")

    if cfg.api_token or base_path:
        @app.middleware("http")
        async def public_mount_middleware(request: Request, call_next):
            path = request.scope["path"]
            if base_path and (path == base_path or path.startswith(base_path + "/")):
                # Some proxies preserve the public prefix, others strip it before forwarding.
                request.scope["root_path"] = base_path
                path = path[len(base_path):] or "/"
            if cfg.api_token and (path.startswith("/mcp") or path.startswith("/api/games")):
                auth = request.headers.get("Authorization", "")
                scheme, _, token = auth.partition(" ")
                if scheme.lower() != "bearer" or not secrets.compare_digest(
                    token.strip(), cfg.api_token
                ):
                    return JSONResponse(
                        {"detail": "Unauthorized"},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            return await call_next(request)

    @app.get("/api/health")
    def health() -> dict:
        return {
            "status": "ok",
            "ffmpeg_bin": cfg.ffmpeg_bin,
            "data_dir": str(cfg.data_dir),
            "gemini_configured": bool(
                cfg.gemini_api_key and cfg.gemini_api_key != "your_gemini_api_key_here"
            ),
        }

    @app.post("/api/games")
    def submit_game(req: AnalyzeGameRequest) -> dict:
        state = manager.submit(req)
        return {
            "job_id": state.job_id,
            "stage": state.stage.value,
            "dashboard_url": f"{cfg.public_base_url}/games/{state.job_id}",
        }

    @app.get("/api/games")
    def list_games() -> list[dict]:
        return [j.model_dump() for j in manager.list_jobs()]

    @app.get("/api/games/{job_id}")
    def get_game(job_id: str) -> dict:
        state = manager.get_job(job_id)
        if not state:
            raise HTTPException(status_code=404, detail="Job not found")
        return state.model_dump()

    @app.post("/api/games/{job_id}/cancel")
    def cancel_game(job_id: str) -> dict:
        state = manager.cancel(job_id)
        if not state:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"job_id": state.job_id, "stage": state.stage.value}

    @app.delete("/api/games/{job_id}")
    def delete_game(job_id: str) -> dict:
        try:
            deleted = manager.delete(job_id)
        except JobBusyError:
            raise HTTPException(
                status_code=409,
                detail="El análisis sigue en curso o deteniéndose. Cancélalo y vuelve a intentar en unos segundos.",
            )
        if not deleted:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"job_id": job_id, "deleted": True}

    @app.get("/", response_class=HTMLResponse)
    def home(from_job: str | None = Query(default=None, alias="from")) -> str:
        source_job = manager.get_job(from_job) if from_job else None
        return render_home_page(
            manager.list_jobs(),
            cfg.public_base_url,
            prefill=source_job,
            base_path=base_path,
        )

    @app.get("/games/{job_id}", response_class=HTMLResponse)
    def game_dashboard(job_id: str) -> str:
        state = manager.get_job(job_id)
        if not state:
            raise HTTPException(status_code=404, detail="Job not found")
        return render_game_dashboard(state, base_path=base_path)

    @app.get("/media/{job_id}/{filename}")
    def serve_media(
        job_id: str,
        filename: str,
        download: bool = Query(default=False),
    ) -> FileResponse:
        safe_name = Path(filename).name
        file_path = cfg.data_dir / "jobs" / job_id / "clips_annotated" / safe_name
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Video clip not found")
        disposition = f'attachment; filename="{safe_name}"' if download else None
        headers = {"Content-Disposition": disposition} if disposition else None
        return FileResponse(path=file_path, media_type="video/mp4", headers=headers)

    # The MCP app serves its endpoint at /mcp itself; mounting it at the root (after the
    # routes above) keeps the advertised {PUBLIC_BASE_URL}/mcp URL free of redirects.
    app.mount("/", mcp_app)
    return app


def run() -> None:
    """CLI entrypoint for both Windows and Linux."""
    cfg = Settings.from_env()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    run()
