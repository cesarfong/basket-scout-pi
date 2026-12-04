"""FastAPI web server + HTML5 MP4 video streaming + mounted MCP endpoint."""

from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import uvicorn
from fastapi import Depends, FastAPI, HTTPException
from mcp.server.transport_security import TransportSecuritySettings

from app import operations
from app.auth import BearerAuth, Credentials, require_scope
from app.config import Settings
from app.jobs import JobManager
from app.mcp_server import create_mcp_server
from app.models import AnalyzeGameRequest
from app.version import read_build_info
from app.web import register_web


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
    auth = Credentials(cfg.credentials_file)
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
        openapi_url=None,
    )
    app.state.settings = cfg
    app.state.job_manager = manager
    app.state.mcp = mcp

    build_info = read_build_info()
    api = FastAPI(openapi_url=None)

    def permission(name: str):
        def check() -> None:
            try:
                require_scope(name)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from exc
        return Depends(check)

    @api.get("/health", dependencies=[permission("read")])
    def health() -> dict:
        return {"status": "ok", **build_info}

    @api.post("/games", dependencies=[permission("analyze")])
    def submit_game(req: AnalyzeGameRequest) -> dict:
        return operations.submit_game(manager, req)

    @api.get("/games", dependencies=[permission("read")])
    def list_games() -> list[dict]:
        return [j.model_dump() for j in manager.list_jobs()]

    @api.get("/games/{job_id}", dependencies=[permission("read")])
    def get_game(job_id: str) -> dict:
        state = manager.get_job(job_id)
        if not state:
            raise HTTPException(status_code=404, detail="Job not found")
        return state.model_dump()

    @api.post("/games/{job_id}/cancel", dependencies=[permission("manage")])
    def cancel_game(job_id: str) -> dict:
        return operations.cancel_game(manager, job_id)

    @api.delete("/games/{job_id}", dependencies=[permission("manage")])
    def delete_game(job_id: str) -> dict:
        return operations.delete_game(manager, job_id)

    app.mount("/api", BearerAuth(api, auth))
    register_web(app, cfg, manager, auth)

    # The MCP app serves its endpoint at /mcp itself; mounting it at the root (after the
    # routes above) keeps the advertised {PUBLIC_BASE_URL}/mcp URL free of redirects.
    app.mount("/", BearerAuth(mcp_app, auth))
    return app


def run() -> None:
    """CLI entrypoint for both Windows and Linux."""
    cfg = Settings.from_env()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    run()
