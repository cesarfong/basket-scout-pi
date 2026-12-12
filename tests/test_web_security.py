from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import web
from app.auth import Credentials
from app.config import Settings
from app.models import AnalyzeGameRequest, GameSummary, JobActivity, JobStage, JobState


ORIGIN = "https://web.test:8443"
PREFIX = "/scout"


@pytest.fixture
def site(tmp_path):
    registry = Credentials.create(tmp_path / "auth.sqlite3")
    cfg = Settings("", "", "", "127.0.0.1", 8080, "https://machine.test/api-prefix",
                   tmp_path, "ffmpeg", registry.path, ORIGIN + PREFIX,
                   kimi_api_key="custom-vision-credential")
    manager = Mock(settings=cfg)
    manager.list_jobs.return_value = []
    app = FastAPI()

    @app.get("/api/probe")
    def machine_endpoint():
        return "machine"

    web.register_web(app, cfg, manager, registry)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        yield client, registry, manager


def _login(client, secret):
    page = client.get(PREFIX + "/login")
    challenge = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    return client.post(PREFIX + "/login", data={"secret": secret, "csrf": challenge},
                       headers={"Origin": ORIGIN})


def _csrf(client):
    page = client.get(PREFIX + "/")
    return re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]


def test_host_boundary_and_disabled(site):
    client, auth, manager = site
    for path in ("/", "/login", "/games/demo", "/media/demo/clip.mp4", "/web/games"):
        for method in ("GET", "POST", "OPTIONS"):
            for wrong_host in ("machine.test", "web.test", "web.test:4443"):
                r = client.request(method, PREFIX + path, headers={"Host": wrong_host,
                                   "X-Forwarded-Host": "web.test:8443"})
                assert r.status_code == 404
    assert client.get("/api/probe").status_code == 404
    assert client.get("https://machine.test/api/probe").status_code == 200
    disabled = FastAPI()
    web.register_web(disabled, replace(manager.settings, web_base_url=""), manager, auth)
    with TestClient(disabled, base_url="https://machine.test") as no_web:
        assert no_web.get("/login").status_code == 404
    assert client.get(PREFIX + "/media/demo/clip.mp4").status_code == 401
    link = client.get(PREFIX + "/games/demo").headers["location"]
    assert link.startswith(PREFIX + "/login?")
    page = client.get(link)
    assert 'name="next" value="/games/demo"' in page.text
    fields = {"secret": auth.issue("rita", "web", {"read"}), "next": "/games/demo",
              "csrf": re.search(r'name="csrf" value="([^"]+)"', page.text)[1]}
    assert client.post("/login", data=fields, headers={"Origin": ORIGIN}).headers["location"] == PREFIX + "/games/demo"
    assert 'name="next" value="/"' in client.get("/login?next=//elsewhere.test").text
    assert client.get("/login").status_code == 200  # Prefix already stripped by proxy.


def test_login_logout_and_session_rotation(site):
    client, auth, _ = site
    key = auth.issue("rita", "web", {"read"})
    assert client.post("/login", data={"csrf": "", "secret": key}, headers={"Origin": ORIGIN}).status_code == 403
    page = client.get("/login")
    assert page.status_code == 200
    assert page.headers["referrer-policy"] == "same-origin"
    challenge = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    for origin in ("https://web.test", "null", "https://machine.test", None):
        assert client.post("/login", data={"csrf": challenge, "secret": key},
                           headers={"Origin": origin} if origin else {}).status_code == 403
    machine = auth.issue("machine", "bearer", {"read"})
    assert _login(client, machine).status_code == 401
    assert client.get("/", headers={"Authorization": f"Bearer {machine}"}).status_code == 303
    res = _login(client, key)
    assert res.status_code == 303 and res.headers["location"] == PREFIX + "/"
    cookie = next(c for c in res.headers.get_list("set-cookie") if c.startswith(web._SESSION + "="))
    for attr in ("Secure", "HttpOnly", "SameSite=strict", "Path=/", "Max-Age=28800"):
        assert attr in cookie
    assert "domain=" not in cookie.lower() and key not in cookie
    first = client.cookies.get(web._SESSION)
    assert _login(client, key).status_code == 303
    second = client.cookies.get(web._SESSION)
    assert second != first
    assert client.get("/", headers={"Cookie": web._SESSION + "=" + first}).status_code == 303
    csrf = _csrf(client)
    assert client.get("/logout").status_code == 405
    assert client.post("/logout", data={"csrf": csrf}).status_code == 403
    assert client.post("/logout", data={"csrf": "invalid"}, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post("/logout", data={"csrf": csrf}, headers={"Origin": ORIGIN}).status_code == 303
    assert client.get("/", headers={"Cookie": web._SESSION + "=" + second}).status_code == 303


def test_browser_actions_require_origin_token_and_scope(site, monkeypatch):
    client, auth, manager = site
    key = auth.issue("reader", "web", {"read"})
    assert _login(client, key).status_code == 303
    req = {"source": "https://youtu.be/abcdef01234"}
    headers = {"Origin": ORIGIN, "X-CSRF-Token": _csrf(client)}
    for method, path in (("POST", "/web/games"), ("POST", "/web/games/demo/cancel"),
                         ("DELETE", "/web/games/demo")):
        assert client.request(method, path, headers=headers, json=req).status_code == 403
    key = auth.issue("writer", "web", {"read", "analyze", "manage"})
    assert _login(client, key).status_code == 303
    csrf = _csrf(client)
    for headers in ({}, {"Origin": ORIGIN}, {"X-CSRF-Token": csrf},
                    {"Origin": "https://machine.test", "X-CSRF-Token": csrf},
                    {"Origin": ORIGIN, "X-CSRF-Token": "invalid"}):
        assert client.post("/web/games", json=req, headers=headers).status_code == 403
    for method, path, operation in (("POST", "/web/games", "submit_game"),
                                    ("POST", "/web/games/demo/cancel", "cancel_game"),
                                    ("DELETE", "/web/games/demo", "delete_game")):
        helper = Mock(return_value={"ok": True})
        monkeypatch.setattr(web.operations, operation, helper)
        r = client.request(method, PREFIX + path, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf}, json=req)
        assert r.json() == {"ok": True}
        assert helper.call_args.args[0] is manager


def test_browser_resume_and_title_have_separate_permissions(site):
    client, auth, manager = site
    req = AnalyzeGameRequest(source="https://youtu.be/abcdef01234")
    job = JobState(job_id="demo", title=req.title, source=req.source, request=req,
                   stage=JobStage.FAILED, supports_resume=True)
    manager.get_job.return_value = manager.rename.return_value = manager.resume.return_value = job
    assert _login(client, auth.issue("coach", "web", {"read", "analyze"})).status_code == 303
    headers = {"Origin": ORIGIN, "X-CSRF-Token": _csrf(client)}
    url = PREFIX + "/web/games/demo"
    page = client.get(PREFIX + "/games/demo").text
    assert 'data-resume="demo"' in page and "Empezar desde cero" in page
    assert client.post(url + "/resume", headers={"Origin": ORIGIN}).status_code == 403
    assert client.post(url + "/resume", headers=headers).json()["job_id"] == "demo"
    assert client.patch(url + "/title", headers=headers, json={"title": "Final"}).status_code == 403
    assert _login(client, auth.issue("editor", "web", {"read", "manage"})).status_code == 303
    headers["X-CSRF-Token"] = _csrf(client)
    assert client.post(url + "/resume", headers=headers).status_code == 403
    assert client.patch(url + "/title", headers=headers, json={"title": " "}).status_code == 422
    assert client.patch(url + "/title", headers=headers, json={"title": " Final "}).status_code == 200
    manager.rename.assert_called_once_with("demo", "Final")
    manager.resume.assert_called_once_with("demo")


def test_login_attempt_window_and_session_expiry(site, monkeypatch):
    client, auth, _ = site
    now = [1000.0]
    monkeypatch.setattr(web, "monotonic", lambda: now[0])
    key = auth.issue("rita", "web", {"read"})
    for _ in range(web._LOGIN_LIMIT):
        assert _login(client, "incorrect").status_code == 401
    assert _login(client, key).status_code == 429
    now[0] += 301
    assert _login(client, key).status_code == 303
    now[0] += 8 * 60 * 60 - 1
    assert client.get("/").status_code == 200
    now[0] += 1
    assert client.get("/").status_code == 303


def test_media_range_rotation_and_revocation(site):
    client, auth, manager = site
    key = auth.issue("rita", "web", {"read"})
    folder = manager.settings.data_dir / "jobs" / "demo" / "clips_annotated"
    folder.mkdir(parents=True)
    (folder / "clip.mp4").write_bytes(b"0123456789")
    (folder / "private.txt").write_text("private")
    assert _login(client, key).status_code == 303
    clip = PREFIX + "/media/demo/clip.mp4"
    r = client.get(clip, headers={"Range": "bytes=2-4"})
    assert (r.status_code, r.content) == (206, b"234")
    assert r.headers["cache-control"] == "no-store"
    assert "attachment" in client.get(clip + "?download=1").headers["content-disposition"]
    assert client.get("/media/demo/private.txt").status_code == 404
    key = auth.issue("rita", "web", {"read"}, rotate=True)
    assert client.get(clip).status_code == 401
    assert _login(client, key).status_code == 303
    auth.revoke("rita")
    assert client.head(clip).status_code == 401
    assert client.get("/").status_code == 303


def test_preview_dashboard_and_protected_media(site):
    from PIL import Image

    client, auth, manager = site
    filename = "preview_clips_annotated.jpg"
    folder = manager.settings.data_dir / "jobs" / "demo" / "clips_annotated"
    folder.mkdir(parents=True)
    Image.new("RGB", (4, 4), "green").save(folder / filename)
    for other in ("other.jpg", "preview_clips_annotated.jpeg", "preview_clips_annotated.png"):
        (folder / other).write_bytes(b"not published")
    req = AnalyzeGameRequest(source="https://youtu.be/abcdef01234")
    job = JobState(job_id="demo", title=req.title, source=req.source, request=req, stage=JobStage.COMPLETED,
                   summary=GameSummary(game_id="demo", title=req.title, source=req.source))
    manager.get_job.return_value = job
    url = f"{PREFIX}/media/demo/{filename}"
    for method in ("GET", "HEAD"):
        assert client.request(method, url).status_code == 401
    assert _login(client, auth.issue("viewer", "web", {"read"})).status_code == 303
    assert f'src="{url}"' not in client.get(PREFIX + "/games/demo").text  # old job
    job.summary.preview_filename = filename
    assert f'src="{url}"' in client.get(PREFIX + "/games/demo").text
    jpeg = (folder / filename).read_bytes()
    for method in ("GET", "HEAD"):
        response = client.request(method, url)
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        assert response.headers["content-length"] == str(len(jpeg))
        assert response.content == (jpeg if method == "GET" else b"")
    for other in ("other.jpg", "preview_clips_annotated.jpeg", "preview_clips_annotated.png",
                  filename.upper(), "..%5C" + filename):
        assert client.get(f"{PREFIX}/media/demo/{other}").status_code == 404
    assert client.head(url, headers={"Host": "machine.test"}).status_code == 404
    job.summary.preview_filename = "other.jpg"
    assert 'alt="Fotogramas de las jugadas anotadas"' not in client.get(PREFIX + "/games/demo").text
    job.summary.preview_filename = filename
    (folder / filename).unlink()
    assert client.get(url).status_code == 404
    assert f'src="{url}"' not in client.get(PREFIX + "/games/demo").text


def test_dynamic_html_and_internal_links(site):
    client, auth, manager = site
    key = auth.issue("rita", "web", {"read"})
    marker = '<b title="A&B">Prueba</b>'
    req = AnalyzeGameRequest(source="https://youtu.be/abcdef01234", title=marker)
    job = JobState(job_id="demo", title=marker, source=req.source, request=req, stage=JobStage.FAILED)
    manager.list_jobs.return_value = [job]
    manager.get_job.return_value = job
    assert _login(client, key).status_code == 303
    for path in ("/?from=demo", "/games/demo"):
        page = client.get(PREFIX + path)
        assert page.status_code == 200
        assert marker not in page.text and "&lt;b" in page.text
        if path.startswith("/?from"):
            assert r"\u003cb" in page.text  # prefilled form data is embedded as JSON
        assert "/api/games" not in page.text and "/web/games" in page.text
        assert f'href="{PREFIX}/"' in page.text
        nonce = re.search(r'<script nonce="([^"]+)"', page.text)[1]
        assert f"'nonce-{nonce}'" in page.headers["content-security-policy"]

    job.summary = GameSummary(game_id=job.job_id, title=marker, source=req.source,
                              scoring_audit_notes=[marker], master_video_filename="Final 1.mp4")
    page = client.get(PREFIX + "/games/demo")
    assert marker not in page.text and r"\u003cb" in page.text and "&lt;b" in page.text
    assert f'href="{PREFIX}/media/demo/Final%201.mp4?download=1"' in page.text


def test_activity_panel_and_failed_job_download(site):
    client, auth, manager = site
    key = auth.issue("rita", "web", {"read"})
    req = AnalyzeGameRequest(source="https://youtu.be/abcdef01234", title="Título privado")
    now = datetime.now(timezone.utc)
    job = JobState(
        job_id="demo", title=req.title, source=req.source, request=req, stage=JobStage.AUDITING,
        activity=[JobActivity(timestamp=now, message="Storyboards listos"),
                  JobActivity(timestamp=now, message="Consultando <modelo> · Intento 2/3"),
                  JobActivity(timestamp=now, message=(
                      "Renderizado clip: https://example.test/?token=private custom-vision-credential"
                  ))],
    )
    manager.get_job.return_value = job
    page_url = PREFIX + "/games/demo"
    export_url = PREFIX + "/web/games/demo/activity.txt"
    assert client.get(export_url).status_code == 401
    assert _login(client, key).status_code == 303

    page = client.get(page_url).text
    assert "Actividad del análisis" in page and "Se actualiza solo cada 4 s" in page
    assert page.index("Consultando &lt;modelo&gt;") < page.index("Storyboards listos")
    assert "Descargar registro" not in page
    assert client.get(export_url).status_code == 404

    job.stage = JobStage.FAILED
    job.error = "respuesta privada del proveedor"
    assert f'href="{export_url}"' in client.get(page_url).text
    result = client.get(export_url)
    assert result.status_code == 200 and result.headers["content-type"].startswith("text/plain")
    assert result.headers["content-disposition"] == 'attachment; filename="basket-scout-demo.txt"'
    assert result.text.index("Storyboards listos") < result.text.index("Consultando <modelo>")
    assert "Renderizado clip:" in result.text
    assert "example.test" not in result.text and "custom-vision-credential" not in result.text
    assert now.isoformat() in result.text
    assert all(value not in result.text for value in (job.error, req.title, req.source))

    job.activity.clear()
    assert "Todavía no hay actividad registrada" in client.get(page_url).text
    assert client.get(export_url).status_code == 404


def test_reviewed_baskets_table_is_rendered_and_escaped(site):
    from app.models import CandidateAudit

    client, auth, manager = site
    key = auth.issue("rita", "web", {"read"})
    req = AnalyzeGameRequest(source="https://youtu.be/abcdef01234")
    job = JobState(job_id="demo", title="t", source=req.source, request=req, stage=JobStage.COMPLETED)
    marker = '<b title="A&B">'
    job.summary = GameSummary(game_id="demo", title="t", source=req.source, candidate_audit=[
        CandidateAudit(period="P1", yt_sec=70, yt_timestamp="01:10", origin="MARCADOR",
                       verified=True, basket_points=2, scorer_number=marker),
    ])
    manager.get_job.return_value = job
    assert _login(client, key).status_code == 303
    page = client.get(PREFIX + "/games/demo")
    assert 'id="auditBox"' in page.text and 'id="auditRows"' in page.text
    assert marker not in page.text and r"<b" in page.text


def test_candidate_evidence_is_protected_and_limited_to_referenced_jpegs(site):
    from app.models import CandidateAudit

    client, auth, manager = site
    filename = "P1_70_F25-36.jpg"
    folder = manager.settings.data_dir / "jobs" / "demo" / "scoring_plays"
    folder.mkdir(parents=True)
    jpeg = b"\xff\xd8\xff\xd9"
    (folder / filename).write_bytes(jpeg)
    (folder / "unreferenced.jpg").write_bytes(b"private")
    req = AnalyzeGameRequest(source="game.mp4")
    row = CandidateAudit(period="P1", yt_sec=70, yt_timestamp="01:10", origin="MARCADOR",
                         evidence_filenames=[filename])
    job = JobState(job_id="demo", title="t", source=req.source, request=req,
                   summary=GameSummary(game_id="demo", title="t", source=req.source,
                                       candidate_audit=[row]))
    manager.get_job.return_value = job
    url = f"{PREFIX}/media/demo/evidence/{filename}"
    for method in ("GET", "HEAD"):
        assert client.request(method, url).status_code == 401
    assert _login(client, auth.issue("viewer", "web", {"read"})).status_code == 303
    page = client.get(PREFIX + "/games/demo").text
    assert "<th>Evidencia</th>" in page and filename in page
    for method in ("GET", "HEAD"):
        response = client.request(method, url)
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert response.content == (jpeg if method == "GET" else b"")
    assert client.get(url, headers={"Host": "machine.test"}).status_code == 404
    for bad in ("unreferenced.jpg", "..%5C" + filename, filename.upper()):
        assert client.get(f"{PREFIX}/media/demo/evidence/{bad}").status_code == 404
    row.evidence_filenames.extend(["..\\scoring_plays\\" + filename, "..\\private.jpg", "secret.txt"])
    for bad in row.evidence_filenames[1:]:
        assert client.get(f"{PREFIX}/media/demo/evidence/{bad.replace(chr(92), '%5C')}").status_code == 404
    row.evidence_filenames.clear()
    assert client.get(url).status_code == 404
    row.evidence_filenames.append(filename)
    (folder / filename).unlink()
    assert client.get(url).status_code == 404
