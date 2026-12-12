"""Host-isolated browser routes. Browser credentials never authorize a machine API."""

from __future__ import annotations

import re
import secrets
from collections import deque
from dataclasses import dataclass
from time import monotonic
from typing import Annotated
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, StringConstraints
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import operations
from app.auth import Credentials, Principal
from app.config import Settings
from app.jobs import JobCapacityError, JobManager, JobResumeError
from app.media import PREVIEW_FILENAME, WEB_JOB_ID, annotated_media_path, evidence_media_path, preview_url_path
from app.models import AnalyzeGameRequest, JobStage
from app.pipeline import redact_activity_text
from app.templates import render_game_dashboard, render_home_page, render_login


_SESSION = "__Host-scout-session"
_LOGIN = "__Host-scout-login"
_TTL = 8 * 60 * 60
_LOGIN_WINDOW = 300
_LOGIN_LIMIT = 10
_COOKIE = dict(path="/", secure=True, httponly=True, samesite="strict")
_WEB_PATHS = {"login", "logout", "web", "games", "media"}


class _TitleEdit(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


@dataclass(frozen=True)
class _Session:
    principal: Principal
    csrf: str
    expires: float


def _token() -> str:
    return secrets.token_urlsafe(32)


def _matches(expected: str, supplied: str) -> bool:
    return bool(expected and supplied.isascii() and secrets.compare_digest(expected, supplied))


def _job_id(value: str) -> str:
    if not WEB_JOB_ID.fullmatch(value):
        raise HTTPException(404)
    return value


def _next_page(value: str) -> str:
    return value if re.fullmatch(r"/games/[a-zA-Z0-9_-]{1,128}", value) else "/"


async def _form(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 2048:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("ascii"), max_num_fields=4)
    except ValueError:
        raise HTTPException(400) from None
    return {k: v[0] for k, v in fields.items() if len(v) == 1}


def register_web(app: FastAPI, cfg: Settings, manager: JobManager, auth: Credentials) -> None:
    """Dispatch only explicitly configured web routes; honor both stripped and intact proxy prefixes."""
    url = urlsplit(cfg.web_base_url)
    prefix = url.path.rstrip("/")
    if cfg.web_base_url and (
        url.scheme != "https" or not url.hostname or url.username is not None or
        url.password is not None or url.query or url.fragment or
        not re.fullmatch(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)*", prefix)
    ):
        raise ValueError("WEB_BASE_URL must be an HTTPS URL with a safe path prefix")
    hosts = {url.netloc.lower()}
    if cfg.web_base_url and url.port in (None, 443):
        host = url.netloc.lower().removesuffix(":443")
        hosts.update({host, host + ":443"})
    origins = {"https://" + host for host in hosts}
    public = urlsplit(cfg.public_base_url)
    dedicated = (url.hostname, url.port or 443) != (public.hostname, public.port or (443 if public.scheme == "https" else 80))
    site = FastAPI(openapi_url=None, redirect_slashes=False)
    sessions: dict[str, _Session] = {}
    attempts: deque[tuple[float, str]] = deque()

    @site.get("/login")
    async def login_page(request: Request) -> Response:
        csrf = _token()
        next_page = _next_page(request.query_params.get("next", ""))
        response = HTMLResponse(render_login(prefix, csrf, next_page))
        response.set_cookie(_LOGIN, csrf, max_age=600, **_COOKIE)
        return response

    @site.post("/login")
    async def login(request: Request) -> Response:
        form = await _form(request)
        if not _matches(request.cookies.get(_LOGIN, ""), form.get("csrf", "")):
            raise HTTPException(403)
        now = monotonic()
        peer = request.client.host if request.client else ""
        while attempts and attempts[0][0] <= now - _LOGIN_WINDOW:
            attempts.popleft()
        if len(attempts) >= 500 or sum(ip == peer for _, ip in attempts) >= _LOGIN_LIMIT:
            raise HTTPException(429, headers={"Retry-After": str(_LOGIN_WINDOW)})
        principal = auth.verify(form.get("secret", ""), "web")
        if not principal:
            attempts.append((now, peer))
            raise HTTPException(401, "Credencial no válida")

        for key in [key for key, session in sessions.items() if session.expires <= now]:
            del sessions[key]
        sessions.pop(request.cookies.get(_SESSION, ""), None)
        if len(sessions) >= 4096:
            raise HTTPException(429)
        key = _token()
        sessions[key] = _Session(principal, _token(), now + _TTL)
        response = RedirectResponse(prefix + _next_page(form.get("next", "")), 303)
        response.set_cookie(_SESSION, key, max_age=_TTL, **_COOKIE)
        response.delete_cookie(_LOGIN, **_COOKIE)
        return response

    @site.post("/logout")
    async def logout(request: Request) -> Response:
        form = await _form(request)
        if not _matches(request.state.session.csrf, form.get("csrf", "")):
            raise HTTPException(403)
        sessions.pop(request.cookies.get(_SESSION, ""), None)
        response = RedirectResponse(prefix + "/login", 303)
        response.delete_cookie(_SESSION, **_COOKIE)
        return response

    def page_options(request: Request) -> dict:
        return dict(prefix=prefix, csrf=request.state.session.csrf, nonce=request.state.nonce)

    @site.get("/", response_class=HTMLResponse)
    def home(request: Request) -> str:
        from_job = request.query_params.get("from")
        prefill = manager.get_job(_job_id(from_job)) if from_job else None
        return render_home_page(manager.list_jobs(), cfg.public_base_url, prefill,
                                queue_positions=manager.queue_positions(), **page_options(request))

    @site.get("/games/{job_id}", response_class=HTMLResponse)
    def dashboard(request: Request, job_id: str) -> str:
        job = manager.get_job(_job_id(job_id))
        if not job:
            raise HTTPException(404)
        return render_game_dashboard(job, preview_path=preview_url_path(cfg.data_dir, job),
                                     **page_options(request))

    @site.get("/web/games/{job_id}/activity.txt")
    def download_activity(job_id: str) -> Response:
        job = manager.get_job(_job_id(job_id))
        if not job or job.stage != JobStage.FAILED or not job.activity:
            raise HTTPException(404)
        lines = [
            "Basket Scout - Actividad del análisis",
            f"ID: {job.job_id} | Estado: {job.stage.value} | Avance: {job.progress_pct}%",
            "",
            *(
                f"{entry.timestamp.isoformat()}  "
                f"{redact_activity_text(entry.message, cfg.gemini_api_key, cfg.kimi_api_key)}"
                for entry in job.activity
            ),
        ]
        return Response(
            "\n".join(lines) + "\n", media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="basket-scout-{job.job_id}.txt"'},
        )

    @site.api_route("/media/{job_id}/{filename}", methods=["GET", "HEAD"])
    def media(job_id: str, filename: str, download: bool = False) -> FileResponse:
        path = annotated_media_path(cfg.data_dir, job_id, filename)
        if path is None:
            raise HTTPException(404)
        media_type = "image/jpeg" if filename == PREVIEW_FILENAME else "video/mp4"
        return FileResponse(path, media_type=media_type, filename=filename if download else None)

    @site.api_route("/media/{job_id}/evidence/{filename}", methods=["GET", "HEAD"])
    def evidence(job_id: str, filename: str) -> FileResponse:
        job = manager.get_job(_job_id(job_id))
        path = evidence_media_path(cfg.data_dir, job, filename) if job else None
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, media_type="image/jpeg")

    @site.post("/web/games")
    def submit(req: AnalyzeGameRequest) -> dict:
        return operations.submit_game(manager, req)

    @site.post("/web/games/{job_id}/cancel")
    def cancel(job_id: str) -> dict:
        return operations.cancel_game(manager, _job_id(job_id))

    @site.post("/web/games/{job_id}/resume")
    def resume(job_id: str) -> dict:
        try:
            state = manager.resume(_job_id(job_id))
        except JobResumeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except JobCapacityError as exc:
            raise HTTPException(429, str(exc)) from exc
        if not state:
            raise HTTPException(404)
        return {"job_id": state.job_id, "stage": state.stage.value}

    @site.patch("/web/games/{job_id}/title")
    def rename(job_id: str, edit: _TitleEdit) -> dict:
        state = manager.rename(_job_id(job_id), edit.title)
        if not state:
            raise HTTPException(404)
        return {"job_id": state.job_id, "title": state.title}

    @site.delete("/web/games/{job_id}")
    def delete(job_id: str) -> dict:
        return operations.delete_game(manager, _job_id(job_id))

    class WebBoundary:
        def __init__(self, app: ASGIApp):
            self.next = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                return await self.next(scope, receive, send)
            request = Request(scope)
            path = scope["path"]
            if prefix and (path == prefix or path.startswith(prefix + "/")):
                path = path[len(prefix):] or "/"
            is_web = path == "/" or path.split("/", 2)[1] in _WEB_PATHS
            host = request.headers.getlist("host")
            correct_host = bool(cfg.web_base_url and len(host) == 1 and host[0].lower() in hosts)

            async def reject(status: int) -> None:
                await Response(status_code=status, headers={"Cache-Control": "no-store"})(scope, receive, send)

            if not is_web:
                if dedicated and correct_host:
                    return await reject(404)
                return await self.next(scope, receive, send)
            if not correct_host:
                return await reject(404)
            origin = request.headers.getlist("origin")
            write = request.method not in {"GET", "HEAD", "OPTIONS"}
            if (write or origin) and (len(origin) != 1 or origin[0].lower() not in origins):
                return await reject(403)
            nonce = _token()
            state = {"nonce": nonce}
            if path != "/login":
                key = request.cookies.get(_SESSION, "")
                session = sessions.get(key)
                if not session or session.expires <= monotonic() or not auth.current(session.principal):
                    sessions.pop(key, None)
                    if request.method == "GET" and (path == "/" or path.startswith("/games/")):
                        target = _next_page(path)
                        login_url = prefix + "/login"
                        if target != "/":
                            login_url += "?" + urlencode({"next": target})
                        return await RedirectResponse(login_url, 303, headers={"Cache-Control": "no-store"})(scope, receive, send)
                    return await reject(401)
                if path != "/logout":
                    analyze = path == "/web/games" or re.fullmatch(r"/web/games/[^/]+/resume", path)
                    permission = "analyze" if analyze and write else "manage" if write else "read"
                    if permission not in session.principal.scopes:
                        return await reject(403)
                    if write and not _matches(session.csrf, request.headers.get("x-csrf-token", "")):
                        return await reject(403)
                state["session"] = session

            async def secure_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = MutableHeaders(scope=message)
                    headers["Cache-Control"] = "no-store"
                    headers["Referrer-Policy"] = "same-origin"
                    headers["X-Content-Type-Options"] = "nosniff"
                    headers["Content-Security-Policy"] = (
                        f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; "
                        "style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
                        "img-src 'self' data: https://i.ytimg.com; media-src 'self'; "
                        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                    )
                await send(message)

            sub_scope = dict(scope, path=path, root_path="", state=state)
            await site(sub_scope, receive, secure_send)

    app.add_middleware(WebBoundary)
